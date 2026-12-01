// Images chosen but not sent when the page was closed, and how to tell, on the next visit, which ones really did not
// reach the server.
//
// Each file has a browser-side upload id (client_upload_id), sent with the file and kept by the server on its job.
// A file recorded as "waiting" never started, so it was not sent. A "sending" file arrived exactly when the server
// knows a job with its id (in any status). When the server cannot be asked, sending files are "maybe sent" and are
// checked again on the next visit.

export function newUploadId() {
  const b = crypto.getRandomValues(new Uint8Array(16)); // works on plain-http pages too, unlike crypto.randomUUID
  b[6] = (b[6] & 0x0f) | 0x40;
  b[8] = (b[8] & 0x3f) | 0x80;
  const h = [...b].map(x => x.toString(16).padStart(2, '0')).join('');
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}

export function record(localJobs, folders, now = new Date().toISOString()) {
  return localJobs
    .filter(j => j.status === 'queued' || j.status === 'uploading')
    .map(j => ({
      id: j.client_upload_id, folder_id: j.folder_id, folder_name: folders.find(f => f.id === j.folder_id)?.name || '',
      name: j.name, size: j.size, state: j.status === 'uploading' ? 'sending' : 'waiting', since: j.started_at || now,
    }));
}

/** Ids worth asking the server about: files that may have arrived (never "waiting" ones, which were never sent). */
export const idsToCheck = entries => entries.filter(e => e.id && (e.state === 'sending' || e.state === 'maybe')).map(e => e.id);

/**
 * Sort recorded files into { unsent, maybe, arrived }. Only the files whose id was `asked` are judged by the answer:
 * `found` is the set of those ids the server knows, or null when it could not be asked. Files not asked keep their
 * state (a "sending" one becomes "maybe" until it is asked). `folderIds` lists the folders that still exist. Arrived
 * files are not shown, but are kept so that picking the whole selection again skips them.
 */
export function reconcile(entries, found, folderIds, asked = new Set()) {
  const unsent = [];
  const maybe = [];
  const arrived = [];
  for (const e of entries) {
    if (e.state === 'waiting') unsent.push(e);
    else if (e.state === 'arrived') arrived.push(e);
    else if (!e.id || !asked.has(e.id) || !found || !folderIds.includes(e.folder_id)) maybe.push({ ...e, state: 'maybe' });
    else if (found.has(e.id)) arrived.push({ ...e, state: 'arrived' });
    else unsent.push({ ...e, state: 'waiting' });
  }
  return { unsent, maybe, arrived };
}

/** Ids per request: a long query string can be refused by a proxy (nginx reads 8 KB of request line by default). */
export const IDS_PER_REQUEST = 100;

/** A list with nothing left to show (only arrived files) is emptied. */
export const tidyList = list => (list.some(e => e.state !== 'arrived') ? list : []);

/** What is left to show; once nothing is, arrived files are dropped too. */
export const tidy = ({ unsent, maybe, arrived }) => (unsent.length || maybe.length ? [...unsent, ...maybe, ...arrived] : []);

/** Files picked again for a folder: skip the ones whose recorded upload the server already has (matched by name and size). */
export function withoutDuplicates(files, entries, found) {
  const pool = [...entries];
  const send = [];
  const skipped = [];
  for (const file of files) {
    const i = pool.findIndex(e => e.name === file.name && (e.size == null || e.size === file.size));
    const entry = i >= 0 ? pool.splice(i, 1)[0] : null;
    (entry && (entry.state === 'arrived' || (entry.id && found.has(entry.id))) ? skipped : send).push(file);
  }
  return { send, skipped };
}

/** Group entries by folder for display. */
export function byFolder(entries) {
  const groups = new Map();
  for (const e of entries) {
    const g = groups.get(e.folder_id) ?? { folder_id: e.folder_id, folder_name: e.folder_name, names: [], entries: [] };
    g.names.push(e.name);
    g.entries.push(e);
    groups.set(e.folder_id, g);
  }
  return [...groups.values()];
}

/** Remove a sent file (folder and name) from the remembered lists. */
export const forget = (entries, folderId, name) => {
  const i = entries.findIndex(e => e.folder_id === folderId && e.name === name);
  return i < 0 ? entries : [...entries.slice(0, i), ...entries.slice(i + 1)];
};

// Storage is shared by every tab. Each tab writes its own records: files still travelling ("img.sending.<tab>") and
// the notes it shows ("img.unsent.<tab>"). On start a tab takes over its own records (from before a reload) and the
// records of closed tabs. A tab is known to be open while it holds its Web Lock (see tab.js); without Web Locks a
// heartbeat stands in. Records older than a week are dropped.
export const BEAT_MS = 10 * 1000;
export const STALE_MS = 3 * BEAT_MS;
export const KEEP_MS = 7 * 24 * 3600 * 1000;
const SENDING = 'img.sending.';
const NOTES = 'img.unsent.';

const readJSON = (storage, key) => { try { return JSON.parse(storage.getItem(key) || 'null'); } catch { return null; } };
const write = (storage, key, value) => { try { storage.setItem(key, JSON.stringify(value)); } catch { /* storage full or disabled */ } };
const drop = (storage, key) => { try { storage.removeItem(key); } catch { /* ignore */ } };
const fresh = (entries, now) => entries.filter(e => !e.since || now - Date.parse(e.since) < KEEP_MS);
// Records of earlier versions: folder groups of names (none sent), bare lists, or { entries }.
const asEntries = value => (Array.isArray(value) ? value : value?.entries || []).flatMap(e => e.names
  ? e.names.map(name => ({ folder_id: e.folder_id, folder_name: e.folder_name, name, size: null, state: 'waiting', since: null }))
  : [e]);

export function saveSending(storage, tab, entries, now = Date.now()) {
  if (entries.length) write(storage, SENDING + tab, { beat: now, entries });
  else drop(storage, SENDING + tab);
}

export function saveNotes(storage, tab, entries, now = Date.now()) {
  if (entries.length) write(storage, NOTES + tab, { beat: now, entries });
  else drop(storage, NOTES + tab);
}

/** Heartbeat for browsers without Web Locks. */
export function beat(storage, tab, now = Date.now()) {
  for (const key of [SENDING + tab, NOTES + tab]) {
    const value = readJSON(storage, key);
    if (value) write(storage, key, { ...value, beat: now });
  }
}

/**
 * Take over this tab's own records and those of closed tabs; return them as this tab's notes. `liveTabs` is the set of
 * open tabs (from Web Locks), or null to judge by heartbeat.
 */
export function takeOver(storage, tab, liveTabs = null, now = Date.now(), { ownSending = true } = {}) {
  const keys = Array.from({ length: storage.length }, (_, i) => storage.key(i));
  const ownerOf = key => key.slice(key.indexOf('.', 4) + 1);
  const closed = key => {
    const owner = ownerOf(key);
    if (owner === tab) return ownSending || !key.startsWith(SENDING); // while this tab lives, its travelling files stay its own
    if (liveTabs) return !liveTabs.has(owner);
    const value = readJSON(storage, key);
    return !value?.beat || now - value.beat > STALE_MS;
  };
  let taken = [];
  for (const key of keys) {
    const legacy = key === 'img.sending' || key === 'img.unsent';
    if (legacy || ((key?.startsWith(SENDING) || key?.startsWith(NOTES)) && closed(key))) {
      taken = taken.concat(asEntries(readJSON(storage, key)));
      drop(storage, key);
    }
  }
  const entries = fresh(taken, now);
  saveNotes(storage, tab, entries, now);
  return entries;
}
