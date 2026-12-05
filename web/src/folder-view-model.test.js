import test from 'node:test';
import assert from 'node:assert/strict';
import { cardState, filterCounts, filterOptions, folderSummary, matchesFilter, mediaOf, resultLabels } from './folder-view-model.js';

const items = [
  { id: 'i1', media: 'image', signals: ['Gemini visible watermark', 'C2PA'] },
  { id: 'i2', media: 'image', signals: [] },
  { id: 'i3', media: 'video', signals: [] },
];
const jobs = [
  { id: 'j1', kind: 'clean', status: 'processing', progress: 42 },
  { id: 'j2', kind: 'video', status: 'processing', progress: 63, stage: 'checking' },
  { id: 'j3', local: true, name: 'reel.MOV', status: 'uploading', progress: 0.5 },
  { id: 'j4', local: true, name: 'anh.png', status: 'queued', progress: 0 },
  { id: 'j5', kind: 'clean', status: 'error', error: 'Ảnh hỏng' },
];

test('a job is counted as the media it will become', () => {
  assert.equal(mediaOf(jobs[0]), 'image');
  assert.equal(mediaOf(jobs[1]), 'video');
  assert.equal(mediaOf({ kind: 'extract' }), 'audio');
  assert.equal(mediaOf(jobs[2]), 'video');
  assert.equal(mediaOf(jobs[3]), 'image');
  assert.equal(mediaOf({ name: 'nhac.mp3' }), 'audio');
  assert.equal(mediaOf({ media: 'video', name: 'x.png' }), 'video');
});

test('filter counts add up to every card shown, and match the filter', () => {
  const counts = filterCounts(items, jobs);
  assert.deepEqual(counts, { all: 8, image: 5, video: 3, audio: 0 });
  assert.equal(counts.image + counts.video + counts.audio, counts.all);
  const shown = [...items, ...jobs];
  for (const f of ['image', 'video']) assert.equal(shown.filter(e => matchesFilter(e, f)).length, counts[f]);
  assert.equal(shown.filter(e => matchesFilter(e, 'all')).length, counts.all);
});

test('filter options show music only in a folder that has some', () => {
  assert.deepEqual(filterOptions({ all: 3, image: 2, video: 1, audio: 0 }).map(o => o.label), ['Tất cả', 'Ảnh (2)', 'Reels (1)']);
  assert.deepEqual(filterOptions({ all: 2, image: 0, video: 0, audio: 2 }).map(o => o.value), ['all', 'image', 'video', 'audio']);
});

test('the summary line says what is happening in the folder', () => {
  assert.equal(folderSummary(10, []), '10 tệp');
  assert.equal(folderSummary(10, jobs), '10 tệp · 1 ảnh đang gỡ watermark · 1 video đang xử lý nhạc · 2 tệp đang chờ · 1 tệp lỗi');
  assert.equal(folderSummary(3, [{ kind: 'clean', status: 'processing' }, { kind: 'clean', status: 'processing' }]), '3 tệp · 2 ảnh đang gỡ watermark');
  assert.equal(folderSummary(1, [{ kind: 'clean', status: 'done' }]), '1 tệp');
});

test('a card in progress shows its real percent, or its step when there is none', () => {
  assert.deepEqual(cardState(jobs[0]), { tone: 'busy', percent: 42, label: 'Đang gỡ watermark', badge: '42%' });
  assert.equal(cardState(jobs[2]).badge, '50%'); // a local upload reports a fraction
  assert.deepEqual(cardState({ status: 'processing', kind: 'video', stage: 'encoding' }), { tone: 'busy', percent: undefined, label: 'Đang xuất video', badge: 'Đang xuất video' });
  assert.deepEqual(cardState({ status: 'queued', position: 2, progress: 0 }), { tone: 'wait', percent: undefined, label: 'Đang chờ · vị trí 2', badge: 'Đang chờ · vị trí 2' });
  assert.equal(cardState(jobs[4]).tone, 'error');
  assert.equal(cardState(jobs[4]).badge, 'Ảnh hỏng');
  assert.equal(cardState({ status: 'done', progress: 100 }).badge, 'Xong');
});

test('result labels come from the app: removed signals, and music for a video', () => {
  assert.deepEqual(resultLabels(items[0]).map(l => l.text), ['Đã gỡ watermark Gemini', 'Đã gỡ C2PA']);
  assert.deepEqual(resultLabels(items[1]), []);
  assert.deepEqual(resultLabels(items[2]).map(l => l.text), ['Đã lồng nhạc']);
  assert.deepEqual(resultLabels({ media: 'audio' }), []);
});
