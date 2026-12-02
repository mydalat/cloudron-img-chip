// The latest name of an image renamed while its card was not shown yet (its thumbnail still decoding): applied when the
// card is inserted, so a rename that arrived in between is not undone.
export function withLatestName(item, names) {
  return names.has(item.id) && names.get(item.id) !== item.name ? { ...item, name: names.get(item.id) } : item;
}

// Folders deleted while this page is open: a list read before the deletion (still in flight) must not bring one back.
export function withoutFolders(folders, gone) {
  return gone.size && folders.some(f => gone.has(f.id)) ? folders.filter(f => !gone.has(f.id)) : folders;
}

// A folder deleted (it was empty): its card leaves the folder screen, and its failed jobs leave the queue with it.
export function applyFolderDeleted(data, { id }) {
  if (!data.folders.some(f => f.id === id) && !data.jobs.some(j => j.folder_id === id)) return data;
  return { ...data, folders: data.folders.filter(f => f.id !== id), jobs: data.jobs.filter(j => j.folder_id !== id) };
}

// Changes made in another tab (or by another person), applied to the open folder's snapshot.
// Both are idempotent: the tab that made the change receives its own event and nothing changes twice.

export function applyRenamed(data, { folder_id, items }) {
  if (data.folderId !== folder_id) return data;
  const byId = new Map(items.map(it => [it.id, it]));
  if (!data.items.some(it => byId.has(it.id) && byId.get(it.id).name !== it.name)) return data;
  return { ...data, items: data.items.map(it => byId.get(it.id) || it) };
}

export function applyDeleted(data, { folder_id, ids }) {
  if (data.folderId !== folder_id) return data;
  const gone = new Set(ids);
  // A finished job still waiting for its thumbnail holds the card of an image that may be the one deleted.
  if (!data.items.some(it => gone.has(it.id)) && !data.jobs.some(j => gone.has(j.item_id))) return data;
  return { ...data, items: data.items.filter(it => !gone.has(it.id)), jobs: data.jobs.filter(j => !gone.has(j.item_id)) };
}
