import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { CLEANUP_RANGES, cleanupChooseLabel, cleanupIds, cleanupText } from './folder-cleanup.js';
import { downloadName, zipErrorMessage } from './download-name.js';

const now = Date.parse('2026-12-10T12:00:00.000Z');
const daysAgo = (d, extraMs = 0) => new Date(now - d * 864e5 - extraMs).toISOString();
const folders = [
  { id: 'new', created_at: daysAgo(30), latest_at: daysAgo(1), item_count: 4 },
  { id: 'six', created_at: daysAgo(6), latest_at: null, item_count: 0 },
  { id: 'old', created_at: daysAgo(40), latest_at: daysAgo(8), item_count: 12 },
  { id: 'edge7', created_at: daysAgo(7), latest_at: null, item_count: 0 },
  { id: 'past7', created_at: daysAgo(7, 1), latest_at: null, item_count: 2 },
];

test('every folder for "all", in list order', () => {
  assert.deepEqual(cleanupIds(folders, 'all', now), ['new', 'six', 'old', 'edge7', 'past7']);
});

test('age runs from the newest image, else from creation, and must be strictly older', () => {
  assert.deepEqual(cleanupIds(folders, '5d', now), ['six', 'old', 'edge7', 'past7']);
  assert.deepEqual(cleanupIds(folders, '7d', now), ['old', 'past7']);
});

test('folders being deleted are left out', () => {
  assert.deepEqual(cleanupIds(folders, 'all', now, new Set(['old', 'six'])), ['new', 'edge7', 'past7']);
  assert.deepEqual(cleanupIds(folders, '7d', now, new Set(['old'])), ['past7']);
});

test('an unknown range is refused', () => {
  assert.throws(() => cleanupIds(folders, '3d', now));
});

test('the preview counts folders and images', () => {
  assert.equal(cleanupText(folders.filter(f => ['old', 'past7'].includes(f.id))), '2 thư mục, 14 tệp');
  assert.equal(cleanupText([]), 'Không có thư mục nào');
});

test('downloadName gives the server\'s names (shared cases)', () => {
  for (const [name, expected] of JSON.parse(readFileSync(new URL('../../tests/download-name-cases.json', import.meta.url), 'utf8'))) {
    assert.equal(downloadName(name), expected, name);
  }
});

test('a ZIP error page shows the server message, anything else a plain one', () => {
  assert.equal(zipErrorMessage('{"error":"not_found","message":"Không tìm thấy."}'), 'Không tìm thấy.');
  for (const text of ['', '<html>502</html>', '{"error":"busy"}', '{"message":""}', 'null']) {
    assert.equal(zipErrorMessage(text), 'Không tải được tệp ZIP, thử lại.');
  }
});

test('cleanup button names the count in a short label and the full action for screen readers', () => {
  assert.deepEqual(cleanupChooseLabel(3), { label: 'Chọn 3 thư mục', aria: 'Chọn 3 thư mục này để xoá' });
  assert.deepEqual(cleanupChooseLabel(128), { label: 'Chọn 128 thư mục', aria: 'Chọn 128 thư mục này để xoá' });
  assert.equal(cleanupChooseLabel(0).label, 'Chọn thư mục');
});

test('range labels are short on screen and full for screen readers', () => {
  assert.deepEqual(CLEANUP_RANGES.map(r => [r.label, r.ariaLabel]), [
    ['Tất cả', undefined], ['Hơn 5 ngày', 'Cũ hơn 5 ngày'], ['Hơn 1 tuần', 'Cũ hơn 1 tuần'],
  ]);
});
