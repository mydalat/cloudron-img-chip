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
