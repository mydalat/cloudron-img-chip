// Images chosen but not sent when the page was closed, and how to tell, on the next visit, which ones really did not
// reach the server.
//
// Each file is recorded with its state: "waiting" (never started) or "sending" (its upload had started). A waiting file
// was certainly not sent. A sending file may have arrived: it is matched against the server (a job of the same folder,
// name and size, or an image of the same folder and name, created after its upload started). Processed images do not
// keep the original size, so images match by name (the extension may change, HEIC becomes PNG). When the server
// cannot be asked, sending files are listed apart as "may have been sent".

// Client and server clocks can differ: a server time this much earlier than the browser's start still counts as "after".
export const CLOCK_MARGIN_MS = 2 * 60 * 1000;

const stem = name => name.replace(/\.[^.]+$/, '').toLowerCase();
const after = (serverTime, since) => Date.parse(serverTime) >= Date.parse(since) - CLOCK_MARGIN_MS;

export function record(localJobs, folders, now = new Date().toISOString()) {
  return localJobs
    .filter(j => j.status === 'queued' || j.status === 'uploading')
    .map(j => ({
      folder_id: j.folder_id, folder_name: folders.find(f => f.id === j.folder_id)?.name || '',
      name: j.name, size: j.size, state: j.status === 'uploading' ? 'sending' : 'waiting',
      since: j.started_at || now,
    }));
}

/** Did this file reach the server? Matches unfinished or failed jobs by name and size, finished images by name. */
export function arrived(entry, jobs, items) {
  return jobs.some(j => j.folder_id === entry.folder_id && j.name === entry.name && j.size === entry.size && after(j.created_at, entry.since))
    || items.some(it => it.folder_id === entry.folder_id && stem(it.name) === stem(entry.name) && after(it.created_at, entry.since));
}

/**
 * Sort recorded files into { unsent, maybe }. `server` is { jobs, items } (all items of the folders involved) or null
 * when the server could not be asked; `folderIds` lists the folders that still exist.
 */
export function reconcile(entries, server, folderIds) {
  const unsent = [];
  const maybe = [];
  for (const e of entries) {
    if (e.state === 'waiting') unsent.push(e);
    else if (e.state === 'maybe' || !server || !folderIds.includes(e.folder_id)) maybe.push({ ...e, state: 'maybe' });
    else if (!arrived(e, server.jobs, server.items)) unsent.push({ ...e, state: 'waiting' });
  }
  return { unsent, maybe };
}

/** Files picked again from the notice: skip those already in the folder since the visit that was left. */
export function withoutDuplicates(files, folderId, since, jobs, items) {
  const send = [];
  const skipped = [];
  for (const file of files) {
    const entry = { folder_id: folderId, name: file.name, size: file.size, since };
    (arrived(entry, jobs, items) ? skipped : send).push(file);
  }
  return { send, skipped };
}

/** Group entries by folder for display. */
export function byFolder(entries) {
  const groups = new Map();
  for (const e of entries) {
    const g = groups.get(e.folder_id) ?? { folder_id: e.folder_id, folder_name: e.folder_name, names: [], since: e.since };
    g.names.push(e.name);
    if (e.since < g.since) g.since = e.since;
    groups.set(e.folder_id, g);
  }
  return [...groups.values()];
}

// Storage is shared by every tab. Each tab writes its own record ("img.sending.<tab>") and keeps a heartbeat on it; a tab
// takes over only its own record (from before a reload) and records of tabs that stopped beating (closed). Notes
// carried to the next visit ("img.unsent") belong to one tab at a time in the same way. Records older than a week are
// dropped.
export const BEAT_MS = 10 * 1000;
export const STALE_MS = 3 * BEAT_MS;
export const KEEP_MS = 7 * 24 * 3600 * 1000;
const SENDING_PREFIX = 'img.sending.';
const NOTES_KEY = 'img.unsent';

const readJSON = (storage, key) => { try { return JSON.parse(storage.getItem(key) || 'null'); } catch { return null; } };
const fresh = (entries, now) => entries.filter(e => !e.since || now - Date.parse(e.since) < KEEP_MS);
// Entries of an earlier version: folder groups of names, none of them sent; or a bare list.
const asEntries = value => (Array.isArray(value) ? value : value?.entries || []).flatMap(e => e.names
  ? e.names.map(name => ({ folder_id: e.folder_id, folder_name: e.folder_name, name, size: null, state: 'waiting', since: null }))
  : [e]);

/** Write this tab's record of files still waiting or sending, with a heartbeat. */
export function saveSending(storage, tab, entries, now = Date.now()) {
  try {
    if (entries.length) storage.setItem(SENDING_PREFIX + tab, JSON.stringify({ beat: now, entries }));
    else storage.removeItem(SENDING_PREFIX + tab);
  } catch { /* storage full or disabled */ }
}

/** Keep this tab's records alive. */
export function beat(storage, tab, now = Date.now()) {
  for (const key of [SENDING_PREFIX + tab, NOTES_KEY]) {
    const value = readJSON(storage, key);
    if (value && (key !== NOTES_KEY || value.owner === tab)) {
      try { storage.setItem(key, JSON.stringify({ ...value, beat: now })); } catch { /* ignore */ }
    }
  }
}

/** Save the notes this tab shows (empty removes them). */
export function saveNotes(storage, tab, entries, now = Date.now()) {
  try {
    if (entries.length) storage.setItem(NOTES_KEY, JSON.stringify({ owner: tab, beat: now, entries }));
    else storage.removeItem(NOTES_KEY);
  } catch { /* ignore */ }
}

/**
 * On start: collect this tab's own record (from before a reload), records of closed tabs and notes whose owner is
 * gone, take them over as this tab's notes, and return them. Records of live tabs are left alone.
 */
export function takeOver(storage, tab, now = Date.now()) {
  const keys = Array.from({ length: storage.length }, (_, i) => storage.key(i));
  const gone = value => !value?.beat || now - value.beat > STALE_MS;
  let taken = [];
  for (const key of keys) {
    if (key === 'img.sending' || (key?.startsWith(SENDING_PREFIX) && (key === SENDING_PREFIX + tab || gone(readJSON(storage, key))))) {
      taken = taken.concat(asEntries(readJSON(storage, key)));
      try { storage.removeItem(key); } catch { /* ignore */ }
    }
  }
  const notes = readJSON(storage, NOTES_KEY);
  const owned = notes && (Array.isArray(notes) || notes.owner === tab || gone(notes));
  const entries = fresh([...(owned ? asEntries(notes) : []), ...taken], now);
  if (owned || taken.length) saveNotes(storage, tab, entries, now);
  return entries;
}

/** Remove a sent file (folder and name) from the remembered lists. */
export const forget = (entries, folderId, name) => {
  const i = entries.findIndex(e => e.folder_id === folderId && e.name === name);
  return i < 0 ? entries : [...entries.slice(0, i), ...entries.slice(i + 1)];
};
