// Pure helpers of the Google Drive dialog (drive-form.jsx); the server re-checks every choice.

export function initialChoice(listing) {
  return new Set((listing?.items || []).filter(it => it.supported).map(it => it.id));
}

export function choiceState(listing, chosen) {
  const supported = (listing?.items || []).filter(it => it.supported);
  const picked = supported.filter(it => chosen.has(it.id));
  const max = listing?.max_files || Infinity;
  return {
    supported: supported.length,
    count: picked.length,
    bytes: picked.reduce((sum, it) => sum + (it.size || 0), 0),
    // 'file': Drive gave no usable type or extension; it may be a video, so the music step is offered (the server
    // checks the content after download and drops the music choice for anything that is not a video).
    videos: picked.filter(it => it.media === 'video' || it.media === 'file').length,
    tooMany: picked.length > max,
    ids: picked.map(it => it.id),
  };
}

export function sizeLabel(n) {
  if (n == null) return '';
  if (n < 1024 * 1024) return Math.max(1, Math.round(n / 1024)) + ' KB';
  return (n / 1024 / 1024).toFixed(1) + ' MB';
}

export function submitLabel(state) {
  return state.count ? 'Tải ' + state.count + ' tệp' : 'Chưa chọn tệp';
}

export function mediaLabel(item) {
  return ({ image: 'Ảnh', video: 'Video', audio: 'Nhạc', folder: 'Thư mục', native: 'Google Docs', file: 'Tệp' })[item.media] || 'Tệp khác';
}

// Extra words after the type and size: why a row cannot be imported, or where a track goes when it is not the open folder.
export function rowNote(item) {
  if (item.reason) return item.reason;
  return item.to_music ? 'vào thư mục nhạc' : '';
}

// The dialog's link field accepts what people paste: surrounding spaces or a leading "Link: " are not part of the URL.
export function cleanLink(text) {
  const match = String(text || '').match(/https?:\/\/\S+/);
  return match ? match[0] : String(text || '').trim();
}
