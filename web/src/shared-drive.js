// Pure helpers of the Shared Drive picker (shared-drive-picker.jsx); the server re-reads every chosen file.

// The list request for one place: a folder of a drive (folder '' = the drive's root) or a name search across the drive.
export function listPath({ drive, folder = '', query = '', page = '', into = '', foldersOnly = false }) {
  const params = new URLSearchParams({ drive });
  const q = String(query || '').trim().replace(/\s+/g, ' ');
  if (q) params.set('q', q);
  else if (folder && folder !== drive) params.set('folder', folder);
  if (page) params.set('page', page);
  if (into) params.set('into', into);
  if (foldersOnly) params.set('folders_only', '1');
  return 'drive/list?' + params.toString();
}

// The choice is one set of files across the whole dialog (a Map of id → item, so it survives moving between folders).
// Each file remembers the place it was chosen in, a folder or a search (placeKey): «Bỏ chọn tất cả» in a place drops
// every file chosen there, the pages not loaded again included. full: the places whose every file was chosen through
// «Chọn tất cả» (all pages fetched first), so their box stays ticked when only the first page is shown again.
export function placeKey({ drive, folder = '', query = '' }) {
  const q = String(query || '').trim().replace(/\s+/g, ' ').toLowerCase();
  return q ? drive + '?q=' + q : drive + '/' + (folder && folder !== drive ? folder : '');
}

export function emptySelection() {
  return { chosen: new Map(), full: new Set() };
}

export function importable(items) {
  return (items || []).filter(it => it.supported && it.media !== 'folder');
}

export function toggle(sel, item, place) {
  const chosen = new Map(sel.chosen);
  const full = new Set(sel.full);
  const had = chosen.get(item.id);
  if (had) {
    chosen.delete(item.id);
    full.delete(place);
    full.delete(had.place);
  } else if (item.supported && item.media !== 'folder') chosen.set(item.id, { ...item, place });
  return { chosen, full };
}

// «Chọn tất cả» on: every importable file of items now belongs to this place (complete: they are all it holds). Off: every
// file chosen in this place, and those shown here that were chosen elsewhere; files of other places stay.
export function setAll(sel, items, on, place, complete = false) {
  const chosen = new Map(sel.chosen);
  const full = new Set(sel.full);
  if (on) {
    for (const it of importable(items)) chosen.set(it.id, { ...it, place });
    if (complete) full.add(place);
  } else {
    for (const [id, it] of chosen) if (it.place === place) chosen.delete(id);
    for (const it of items || []) chosen.delete(it.id);
    full.delete(place);
  }
  return { chosen, full };
}

// The box of a place: ticked when every file shown is chosen and nothing more is left to load (or the whole place was
// chosen); half when some of its files are chosen, shown or not.
export function placeState(sel, items, place, more = false) {
  const files = importable(items);
  const shown = files.filter(it => sel.chosen.has(it.id)).length;
  let here = 0;
  for (const it of sel.chosen.values()) if (it.place === place) here++;
  const all = files.length > 0 && shown === files.length && (!more || sel.full.has(place));
  return { files: files.length, all, some: !all && (shown > 0 || here > 0) };
}

// Import only once a pending «Chọn tất cả» has landed: never send fewer files than the dialog shows as chosen.
export function canImport(choice, { busy = false, selecting = false } = {}) {
  return !busy && !selecting && choice.count > 0 && !choice.tooMany;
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
