// Pure helpers of the Shared Drive picker (shared-drive-picker.jsx); the server re-reads every chosen file.

// The list request for one place: a folder of a drive (folder '' = the drive's root) or a name search across the drive.
export function listPath({ drive, folder = '', query = '', page = '', into = '' }) {
  const params = new URLSearchParams({ drive });
  const q = String(query || '').trim().replace(/\s+/g, ' ');
  if (q) params.set('q', q);
  else if (folder && folder !== drive) params.set('folder', folder);
  if (page) params.set('page', page);
  if (into) params.set('into', into);
  return 'drive/list?' + params.toString();
}

// The choice survives moving between folders, so it is a Map of id → item rather than a set of the visible rows.
export function toggle(chosen, item) {
  const next = new Map(chosen);
  if (next.has(item.id)) next.delete(item.id);
  else if (item.supported && item.media !== 'folder') next.set(item.id, item);
  return next;
}

// «Chọn tất cả trong thư mục»: every importable file shown in this place, on or off; other folders' picks stay.
export function setAll(chosen, items, on) {
  const next = new Map(chosen);
  for (const it of importable(items)) {
    if (on) next.set(it.id, it);
    else next.delete(it.id);
  }
  return next;
}

export function importable(items) {
  return (items || []).filter(it => it.supported && it.media !== 'folder');
}

export function placeState(chosen, items) {
  const files = importable(items);
  const picked = files.filter(it => chosen.has(it.id)).length;
  return { files: files.length, picked, all: files.length > 0 && picked === files.length, some: picked > 0 && picked < files.length };
}

export function sharedChoice(chosen, max = Infinity) {
  const items = [...chosen.values()];
  return {
    count: items.length,
    // 'file': no usable type; it may be a video, so the music step is offered (the server checks the content later).
    videos: items.filter(it => it.media === 'video' || it.media === 'file').length,
    tooMany: items.length > max,
    ids: items.map(it => it.id),
  };
}

export function importLabel(choice) {
  return choice.count ? 'Nhập ' + choice.count + ' tệp' : 'Chưa chọn tệp';
}

// «Chọn tất cả» covers the whole place, not only the pages scrolled to: fetch the rest first. Stops once more files
// than one import may hold are known (the cap message shows then); fetchPage(token) → { items, next }.
export async function collectAll(fetchPage, items, next, limit = Infinity) {
  while (next && importable(items).length <= limit) {
    const page = await fetchPage(next);
    items = appendPage(items, page.items);
    next = page.next;
  }
  return { items, next };
}

// Rows arrive page by page; a page fetched twice (a fast double scroll) must not repeat rows.
export function appendPage(items, page) {
  const seen = new Set(items.map(it => it.id));
  return [...items, ...page.filter(it => !seen.has(it.id))];
}
