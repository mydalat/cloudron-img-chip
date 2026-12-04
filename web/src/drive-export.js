// Pure helpers of «Lên Drive» (drive-export-form.jsx): where the chosen files go and what the main button says.
// Without a chosen folder each file goes to the default folder of its type: images to one, videos and music to the other.

const KIND_LABEL = { image: 'Ảnh', video: 'Video', audio: 'Nhạc' };

// How many files of each type are chosen.
export function exportKinds(items) {
  const kinds = { image: 0, video: 0, audio: 0 };
  for (const it of items || []) kinds[it.media === 'video' ? 'video' : it.media === 'audio' ? 'audio' : 'image']++;
  return kinds;
}

// The same for whole app folders, from the counts the server lists with each folder; null when one lacks them.
export function folderKinds(folders) {
  const kinds = { image: 0, video: 0, audio: 0 };
  for (const f of folders || []) {
    if (!f.kinds) return null;
    for (const k of Object.keys(kinds)) kinds[k] += f.kinds[k] || 0;
  }
  return kinds;
}

// The default folder a type goes to: music follows videos.
export const defaultFor = kind => (kind === 'image' ? 'image' : 'video');

// What the dialog offers. place: null (the default folders) or the folder open in the browser ({ name }).
// defaults: undefined while loading, else { image, video }, each null (not set), { name } or { error }.
// → { ready, label, lines: [{ text, error }], note }
export function exportPlan({ count, kinds, place, defaults, max = Infinity, busy = false }) {
  const tooMany = count > max;
  const note = tooMany ? 'Mỗi lượt đưa lên Drive tối đa ' + max + ' tệp, hãy chọn bớt.' : '';
  if (busy) return { ready: false, label: 'Đang gửi…', lines: [], note };
  if (place) return { ready: !tooMany && count > 0, label: 'Đưa ' + count + ' tệp vào «' + place.name + '»', lines: [], note };
  const known = defaults && (defaults.image || defaults.video);
  if (defaults === undefined) return { ready: false, label: 'Đang đọc thư mục mặc định…', lines: [], note };
  if (!known) return { ready: false, label: 'Chọn thư mục để đưa lên', lines: [], note: note || 'Mở một Shared Drive rồi chọn thư mục đích.' };
  // The types in this choice, grouped by the default folder they go to ("Video, nhạc → …").
  const types = kinds ? Object.keys(KIND_LABEL).filter(k => kinds[k] > 0) : ['image', 'video'];
  const groups = ['image', 'video'].map(target => ({ target, types: types.filter(k => defaultFor(k) === target) }))
    .filter(g => g.types.length);
  const lines = [];
  const missing = [];
  for (const g of groups) {
    const names = g.types.map((k, i) => (i ? KIND_LABEL[k].toLowerCase() : KIND_LABEL[k])).join(', ');
    const found = defaults[g.target];
    if (!found) {
      lines.push({ text: names + ': chưa có thư mục mặc định', error: true });
      missing.push(names.toLowerCase());
    } else if (found.error) {
      lines.push({ text: names + ': ' + found.error, error: true });
      missing.push(names.toLowerCase());
    } else lines.push({ text: names + ' → ' + found.name, error: false });
  }
  // Whole folders (types unknown): any usable default may do; the server names a missing one.
  const blocked = kinds ? missing.length > 0 : missing.length === groups.length;
  return {
    ready: !blocked && !tooMany && count > 0,
    label: 'Đưa ' + count + ' tệp vào thư mục mặc định',
    lines,
    note: note || (blocked ? 'Chưa đưa được ' + missing.join(' và ') + ' vào thư mục mặc định; hãy chọn thư mục bên dưới.' : ''),
  };
}

// The request body: a chosen place sends everything there; none lets the server use the defaults.
export function exportBody({ place, items = [], folderIds = [] }) {
  const body = { items, folder_ids: folderIds };
  if (place) Object.assign(body, { target_id: place.folder || place.drive, drive_id: place.drive });
  return body;
}

// Files the server found already on Drive (same name, same content), announced together.
export function existsText(names) {
  if (!names.length) return '';
  return names.length === 1 ? '«' + names[0] + '» đã có trên Drive, không gửi lại' : names.length + ' tệp đã có trên Drive, không gửi lại';
}
