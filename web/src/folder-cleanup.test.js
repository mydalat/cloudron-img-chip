import { test } from 'node:test';
import assert from 'node:assert/strict';
import { cleanupIds, cleanupText } from './folder-cleanup.js';
import { downloadName } from './download-name.js';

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
  assert.equal(cleanupText(folders.filter(f => ['old', 'past7'].includes(f.id))), '2 thư mục, 14 ảnh');
  assert.equal(cleanupText([]), 'Không có thư mục nào');
});

test('downloaded names get _new like the server gives them', () => {
  for (const [name, expected] of [
    ['chip.png', 'chip_new.png'], ['chip', 'chip_new'], ['.png', '.png_new'], ['ảnh balo da.v2.jpg', 'ảnh balo da.v2_new.jpg'],
    ['bản.thảo-rất-dài-quá-mức', 'bản.thảo-rất-dài-quá-mức_new'], ['a.', 'a._new'],
  ]) assert.equal(downloadName(name), expected);
});
