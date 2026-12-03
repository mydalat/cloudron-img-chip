// "Dọn": the folders old enough to clear, chosen by age range, then deleted through the usual bulk delete.

const DAY = 24 * 60 * 60 * 1000;
const DAYS = { all: 0, '5d': 5, '7d': 7 };

export const CLEANUP_RANGES = [
  { value: 'all', label: 'Tất cả' },
  // Visible labels stay short so each fits on one line in a 375 px modal; screen readers hear the full range.
  { value: '5d', label: 'Hơn 5 ngày', ariaLabel: 'Cũ hơn 5 ngày' },
  { value: '7d', label: 'Hơn 1 tuần', ariaLabel: 'Cũ hơn 1 tuần' },
];

// A folder's age runs from its newest image, or from its creation when it has none. "Older than N days" means that time
// is before now - N × 24 h. Folders being deleted (deleting: a Set of ids) are never offered.
export function cleanupIds(folders, range, now, deleting = new Set()) {
  if (!(range in DAYS)) throw new Error('unknown range: ' + range);
  const limit = now - DAYS[range] * DAY;
  return folders
    .filter(f => !deleting.has(f.id))
    .filter(f => range === 'all' || Date.parse(f.latest_at || f.created_at) < limit)
    .map(f => f.id);
}

// The cleanup modal's main button: short enough for one line at 375 px, with the full action read aloud.
export function cleanupChooseLabel(count) {
  if (!count) return { label: 'Chọn thư mục', aria: 'Không có thư mục nào để chọn' };
  return { label: `Chọn ${count} thư mục`, aria: `Chọn ${count} thư mục này để xoá` };
}

export function cleanupText(folders) {
  if (!folders.length) return 'Không có thư mục nào';
  const images = folders.reduce((n, f) => n + (f.item_count || 0), 0);
  return `${folders.length} thư mục, ${images} ảnh`;
}
