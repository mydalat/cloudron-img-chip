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

/** Remove a sent file (folder and name) from the remembered lists. */
export const forget = (entries, folderId, name) => {
  const i = entries.findIndex(e => e.folder_id === folderId && e.name === name);
  return i < 0 ? entries : [...entries.slice(0, i), ...entries.slice(i + 1)];
};
