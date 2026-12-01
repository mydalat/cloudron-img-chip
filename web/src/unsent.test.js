import assert from 'node:assert/strict';
import { test } from 'node:test';
import { beat, tidy, tidyList, byFolder, forget, idsToCheck, KEEP_MS, newUploadId, reconcile, record, saveNotes, saveSending, STALE_MS, takeOver, withoutDuplicates } from './unsent.js';

function memoryStorage() {
  const m = new Map();
  return { get length() { return m.size; }, key: i => [...m.keys()][i] ?? null, getItem: k => m.get(k) ?? null,
    setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k) };
}
const T0 = '2026-12-01T10:00:00.000Z';
const entry = (name, state, extra = {}) => ({ id: 'u-' + name, folder_id: 'f_1', folder_name: 'A', name, size: 100, state, since: T0, ...extra });

test('upload ids are UUIDs the server accepts', () => {
  const id = newUploadId();
  assert.match(id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
  assert.notEqual(id, newUploadId());
});

test('only files that had started are "sending"; each keeps its upload id', () => {
  const local = [
    { client_upload_id: 'u1', folder_id: 'f_1', name: 'a.png', size: 1, status: 'uploading', started_at: T0 },
    { client_upload_id: 'u2', folder_id: 'f_1', name: 'b.png', size: 2, status: 'queued' },
    { client_upload_id: 'u3', folder_id: 'f_1', name: 'c.png', size: 3, status: 'error' },
  ];
  assert.deepEqual(record(local, [{ id: 'f_1', name: 'A' }], 'now').map(e => [e.id, e.state]), [['u1', 'sending'], ['u2', 'waiting']]);
});

test('the reported case: 3 sending that arrived and 7 waiting give 7 unsent, none doubtful', () => {
  const sending = ['s1', 's2', 's3'].map(n => entry(n, 'sending'));
  const waiting = Array.from({ length: 7 }, (_, i) => entry(`w${i}`, 'waiting'));
  const all = [...sending, ...waiting];
  assert.deepEqual(idsToCheck(all), ['u-s1', 'u-s2', 'u-s3']);
  const { unsent, maybe, arrived } = reconcile(all, new Set(['u-s1', 'u-s2', 'u-s3']), ['f_1'], new Set(idsToCheck(all)));
  assert.deepEqual([unsent.map(e => e.name), maybe], [waiting.map(e => e.name), []]);
  // Picking all ten files again sends the seven and skips the three that arrived.
  const files = [...sending, ...waiting].map(e => ({ name: e.name, size: e.size }));
  const { send, skipped } = withoutDuplicates(files, [...unsent, ...arrived], new Set());
  assert.deepEqual([send.length, skipped.map(f => f.name)], [7, ['s1', 's2', 's3']]);
});

test('a list left with only arrived files is emptied', () => {
  assert.deepEqual(tidyList([entry('a', 'arrived')]), []);
  assert.equal(tidyList([entry('a', 'arrived'), entry('b', 'maybe')]).length, 2);
});

test('once nothing is left to show, arrived files are dropped as well', () => {
  assert.deepEqual(tidy({ unsent: [], maybe: [], arrived: [entry('a', 'arrived')] }), []);
  assert.equal(tidy({ unsent: [entry('b', 'waiting')], maybe: [], arrived: [entry('a', 'arrived')] }).length, 2);
});

test('a sending file the server does not know is unsent; no answer or a gone folder makes it "maybe"', () => {
  const asked = new Set(['u-a']);
  assert.deepEqual(reconcile([entry('a', 'sending')], new Set(), ['f_1'], asked).unsent.map(e => [e.name, e.state]), [['a', 'waiting']]);
  assert.deepEqual(reconcile([entry('a', 'sending')], null, ['f_1'], asked).maybe.map(e => e.name), ['a']);
  assert.deepEqual(reconcile([entry('a', 'sending')], new Set(), [], asked).maybe.map(e => e.name), ['a']);
});

test('"maybe" files are checked again on the next visit', () => {
  const m = entry('m', 'maybe');
  assert.deepEqual(idsToCheck([m]), ['u-m']);
  assert.deepEqual(reconcile([m], new Set(['u-m']), ['f_1'], new Set(['u-m'])).arrived.map(e => e.name), ['m']);
});

test('a file recorded without an id (earlier version) cannot be checked and stays "maybe" when it was sending', () => {
  assert.deepEqual(reconcile([entry('x', 'sending', { id: undefined })], new Set(), ['f_1'], new Set()).maybe.map(e => e.name), ['x']);
});

test('picking files again skips those whose recorded upload the server has, by id', () => {
  const entries = [entry('a.png', 'maybe'), entry('b.png', 'waiting')];
  const files = [{ name: 'a.png', size: 100 }, { name: 'b.png', size: 100 }, { name: 'new.png', size: 5 }];
  const { send, skipped } = withoutDuplicates(files, entries, new Set(['u-a.png']));
  assert.deepEqual([send.map(f => f.name), skipped.map(f => f.name)], [['b.png', 'new.png'], ['a.png']]);
});

test('grouping by folder and forgetting a sent file', () => {
  const list = [entry('a', 'waiting'), entry('b', 'waiting', { folder_id: 'f_2', folder_name: 'B' })];
  assert.deepEqual(byFolder(list).map(g => [g.folder_name, g.names]), [['A', ['a']], ['B', ['b']]]);
  assert.deepEqual(forget(list, 'f_1', 'a').map(e => e.name), ['b']);
});

const NOW = Date.parse('2026-12-01T12:00:00.000Z');
const rec = name => entry(name, 'waiting', { since: new Date(NOW - 1000).toISOString() });

test('with Web Locks: records of an open tab are left alone, those of a closed tab are taken once', () => {
  const s = memoryStorage();
  saveSending(s, 'tab1', [rec('a')], NOW);
  saveNotes(s, 'tab1', [rec('n')], NOW);
  assert.deepEqual(takeOver(s, 'tab2', new Set(['tab1']), NOW), []);
  assert.ok(s.getItem('img.sending.tab1') && s.getItem('img.unsent.tab1'));
  assert.deepEqual(takeOver(s, 'tab2', new Set(), NOW).map(e => e.name).sort(), ['a', 'n']);
  assert.equal(s.getItem('img.sending.tab1'), null);
  assert.deepEqual(takeOver(s, 'tab3', new Set(['tab2']), NOW), []); // tab2 owns them now and is open
});

test('notes of two tabs live under separate keys; saving one never removes the other', () => {
  const s = memoryStorage();
  saveNotes(s, 'tab1', [rec('one')], NOW);
  saveNotes(s, 'tab2', [rec('two')], NOW);
  saveNotes(s, 'tab2', [], NOW);
  assert.ok(s.getItem('img.unsent.tab1'));
});

test('a periodic check while the tab lives keeps its own travelling files out of the notes', () => {
  const s = memoryStorage();
  saveSending(s, 'tab1', [rec('flying')], NOW);
  saveNotes(s, 'tab1', [rec('note')], NOW);
  saveSending(s, 'gone', [rec('orphan')], NOW);
  const notes = takeOver(s, 'tab1', new Set(['tab1']), NOW, { ownSending: false });
  assert.deepEqual(notes.map(e => e.name).sort(), ['note', 'orphan']);
  assert.ok(s.getItem('img.sending.tab1'));
});

test('an older image of the same name and size in the folder is not taken for the file that was sending', () => {
  // The case Codex found: the same file sent again, then a reload; only its own upload id counts as arrived.
  const again = entry('same.png', 'sending', { id: 'u-new' });
  const { unsent } = reconcile([again], new Set(['u-old']), ['f_1'], new Set(['u-new']));
  assert.deepEqual(unsent.map(e => e.name), ['same.png']);
});

test('the same tab after a reload gets its own records back', () => {
  const s = memoryStorage();
  saveSending(s, 'tab1', [rec('a')], NOW);
  assert.deepEqual(takeOver(s, 'tab1', new Set(), NOW + 500).map(e => e.name), ['a']);
});

test('without Web Locks, a heartbeat decides', () => {
  const s = memoryStorage();
  saveSending(s, 'tab1', [rec('a')], NOW);
  beat(s, 'tab1', NOW + STALE_MS);
  assert.deepEqual(takeOver(s, 'tab2', null, NOW + STALE_MS + 1000), []);
  assert.deepEqual(takeOver(s, 'tab2', null, NOW + 2 * STALE_MS + 1).map(e => e.name), ['a']);
});

test('records older than a week are dropped; records of earlier versions are read', () => {
  const s = memoryStorage();
  saveSending(s, 'old', [{ ...rec('old'), since: new Date(NOW - KEEP_MS - 1).toISOString() }, rec('new')], NOW);
  s.setItem('img.sending', JSON.stringify([{ folder_id: 'f_1', folder_name: 'A', names: ['x.png'] }]));
  assert.deepEqual(takeOver(s, 'tab2', new Set(), NOW).map(e => e.name).sort(), ['new', 'x.png']);
});

test('only the ids that were asked are judged: an earlier "maybe" is not declared unsent by a later partial answer', () => {
  // The reviewer's repro: x is "maybe" from a visit when the server was unreachable; later only y is asked.
  const notes = [entry('x', 'maybe'), entry('y', 'sending')];
  const out = tidy(reconcile(notes, new Set(['u-y']), ['f_1'], new Set(['u-y'])));
  assert.deepEqual(out.map(e => [e.name, e.state]), [['x', 'maybe'], ['y', 'arrived']]);
});

test('an answer for one id leaves another "sending" file that was added meanwhile undecided', () => {
  const notes = [entry('a', 'sending'), entry('b', 'sending')];
  const out = reconcile(notes, new Set(['u-a']), ['f_1'], new Set(['u-a']));
  assert.deepEqual([out.arrived.map(e => e.name), out.maybe.map(e => e.name), out.unsent], [['a'], ['b'], []]);
});
