import assert from 'node:assert/strict';
import { test } from 'node:test';
import { arrived, beat, byFolder, forget, KEEP_MS, reconcile, record, saveNotes, saveSending, STALE_MS, takeOver, withoutDuplicates } from './unsent.js';

function memoryStorage() {
  const m = new Map();
  return { get length() { return m.size; }, key: i => [...m.keys()][i] ?? null, getItem: k => m.get(k) ?? null,
    setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k) };
}

const T0 = '2026-12-01T10:00:00.000Z';
const later = '2026-12-01T10:00:30.000Z';
const earlier = '2026-12-01T09:00:00.000Z';
const entry = (name, state, extra = {}) => ({ folder_id: 'f_1', folder_name: 'A', name, size: 100, state, since: T0, ...extra });
const job = (name, extra = {}) => ({ id: 'j_' + name, folder_id: 'f_1', name, size: 100, status: 'processing', created_at: later, ...extra });
const item = (name, extra = {}) => ({ id: 'i_' + name, folder_id: 'f_1', name, size: 77, created_at: later, ...extra });

test('only files that had started are "sending"; waiting ones keep their state', () => {
  const local = [
    { folder_id: 'f_1', name: 'a.png', size: 1, status: 'uploading', started_at: T0 },
    { folder_id: 'f_1', name: 'b.png', size: 2, status: 'queued' },
    { folder_id: 'f_1', name: 'c.png', size: 3, status: 'error' },
  ];
  const r = record(local, [{ id: 'f_1', name: 'A' }], later);
  assert.deepEqual(r.map(e => [e.name, e.state, e.since]), [['a.png', 'sending', T0], ['b.png', 'waiting', later]]);
});

test('the reported case: 3 sending that arrived and 7 waiting give 7 unsent, none doubtful', () => {
  const sending = ['s1.png', 's2.png', 's3.png'].map(n => entry(n, 'sending'));
  const waiting = Array.from({ length: 7 }, (_, i) => entry(`w${i}.png`, 'waiting'));
  const server = { jobs: [job('s3.png')], items: [item('s1.png'), item('s2.png')] };
  const { unsent, maybe } = reconcile([...sending, ...waiting], server, ['f_1']);
  assert.deepEqual(unsent.map(e => e.name), waiting.map(e => e.name));
  assert.deepEqual(maybe, []);
});

test('a sending file the server never received is unsent', () => {
  const { unsent } = reconcile([entry('lost.png', 'sending')], { jobs: [], items: [] }, ['f_1']);
  assert.deepEqual(unsent.map(e => [e.name, e.state]), [['lost.png', 'waiting']]);
});

test('without an answer from the server, sending files are only "maybe sent"', () => {
  const { unsent, maybe } = reconcile([entry('a.png', 'sending'), entry('b.png', 'waiting')], null, ['f_1']);
  assert.deepEqual([unsent.map(e => e.name), maybe.map(e => e.name)], [['b.png'], ['a.png']]);
});

test('a sending file of a folder that is gone is "maybe sent"', () => {
  assert.deepEqual(reconcile([entry('a.png', 'sending')], { jobs: [], items: [] }, []).maybe.map(e => e.name), ['a.png']);
});

test('matching: same folder, name (extension may change for images), and created after the upload started', () => {
  const e = entry('photo.heic', 'sending');
  assert.equal(arrived(e, [], [item('photo.png')]), true);
  assert.equal(arrived(e, [], [item('photo.png', { folder_id: 'f_2' })]), false);
  assert.equal(arrived(e, [], [item('photo.png', { created_at: earlier })]), false);
  assert.equal(arrived(e, [job('photo.heic', { size: 101 })], []), false);
  assert.equal(arrived(e, [job('photo.heic')], []), true);
});

test('a small clock difference between browser and server still matches', () => {
  assert.equal(arrived(entry('a.png', 'sending'), [], [item('a.png', { created_at: '2026-12-01T09:59:00.000Z' })]), true);
});

test('picking files again skips those already in the folder since the visit that was left', () => {
  const files = [{ name: 's1.png', size: 100 }, { name: 'w0.png', size: 100 }];
  const { send, skipped } = withoutDuplicates(files, 'f_1', T0, [], [item('s1.png')]);
  assert.deepEqual([send.map(f => f.name), skipped.map(f => f.name)], [['w0.png'], ['s1.png']]);
});

test('grouping by folder and forgetting a sent file', () => {
  const list = [entry('a.png', 'waiting'), entry('b.png', 'waiting', { folder_id: 'f_2', folder_name: 'B' })];
  assert.deepEqual(byFolder(list).map(g => [g.folder_name, g.names]), [['A', ['a.png']], ['B', ['b.png']]]);
  assert.deepEqual(forget(list, 'f_1', 'a.png').map(e => e.name), ['b.png']);
});

const NOW = Date.parse('2026-12-01T12:00:00.000Z');
const rec = (name) => ({ folder_id: 'f_1', folder_name: 'A', name, size: 1, state: 'waiting', since: new Date(NOW - 1000).toISOString() });

test('a second tab does not take the record of a tab that is still open', () => {
  const s = memoryStorage();
  saveSending(s, 'tab1', [rec('a.png')], NOW);
  assert.deepEqual(takeOver(s, 'tab2', NOW + 1000), []);
  assert.ok(s.getItem('img.sending.tab1'));
});

test('a closed tab (no heartbeat) is taken over, once', () => {
  const s = memoryStorage();
  saveSending(s, 'tab1', [rec('a.png')], NOW);
  const later = NOW + STALE_MS + 1;
  assert.deepEqual(takeOver(s, 'tab2', later).map(e => e.name), ['a.png']);
  assert.equal(s.getItem('img.sending.tab1'), null);
  assert.deepEqual(takeOver(s, 'tab3', later), []); // tab2 owns the notes and is alive
});

test('the same tab after a reload gets its own record back at once', () => {
  const s = memoryStorage();
  saveSending(s, 'tab1', [rec('a.png')], NOW);
  assert.deepEqual(takeOver(s, 'tab1', NOW + 500).map(e => e.name), ['a.png']);
});

test('heartbeats keep notes with their owner; cleared notes are removed', () => {
  const s = memoryStorage();
  saveNotes(s, 'tab1', [rec('a.png')], NOW);
  beat(s, 'tab1', NOW + STALE_MS);
  assert.deepEqual(takeOver(s, 'tab2', NOW + STALE_MS + 1000), []);
  saveNotes(s, 'tab1', [], NOW);
  assert.equal(s.getItem('img.unsent'), null);
});

test('records older than a week are dropped', () => {
  const s = memoryStorage();
  saveSending(s, 'old', [{ ...rec('old.png'), since: new Date(NOW - KEEP_MS - 1).toISOString() }, rec('new.png')], NOW - STALE_MS - 1);
  assert.deepEqual(takeOver(s, 'tab2', NOW).map(e => e.name), ['new.png']);
});

test('records of an earlier version are read', () => {
  const s = memoryStorage();
  s.setItem('img.sending', JSON.stringify([{ folder_id: 'f_1', folder_name: 'A', names: ['x.png'] }]));
  assert.deepEqual(takeOver(s, 'tab1', NOW).map(e => [e.name, e.state]), [['x.png', 'waiting']]);
});
