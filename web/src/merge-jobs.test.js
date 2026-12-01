import assert from 'node:assert/strict';
import { test } from 'node:test';
import { mergeJobs, sortKeyOf } from './merge-jobs.js';

const local = (id, name, extra = {}) => ({ id, local: true, folder_id: 'f_1', name, size: 10, status: 'uploading', created_at: `2026-12-01T10:00:00.00${id}Z`, ...extra });
const server = (id, name, extra = {}) => ({ id, folder_id: 'f_1', name, size: 10, status: 'queued', seq: 1, created_at: '2026-12-01T10:00:05.000Z', ...extra });

test('a server job announced before its upload returns replaces the local card, never both', () => {
  const merged = mergeJobs([local('1', 'a.png'), local('2', 'b.png')], [server('j_a', 'a.png')]);
  assert.deepEqual(merged.map(j => j.id), ['2', 'j_a']);
  assert.equal(merged.find(j => j.id === 'j_a').sort_key, '2026-12-01T10:00:00.001Z');
});

test('the claimed card keeps its place in the order', () => {
  const merged = mergeJobs([local('1', 'a.png'), local('2', 'b.png')], [server('j_a', 'a.png')]);
  const order = [...merged].sort((x, y) => sortKeyOf(y, new Map()).localeCompare(sortKeyOf(x, new Map()))).map(j => j.name);
  assert.deepEqual(order, ['b.png', 'a.png']);
});

test('two identical files claim one card each', () => {
  const merged = mergeJobs([local('1', 'same.png'), local('2', 'same.png')], [server('j_1', 'same.png'), server('j_2', 'same.png')]);
  assert.deepEqual(merged.map(j => j.id), ['j_1', 'j_2']);
});

test('only an uploading card of the same folder, name and size is claimed', () => {
  const locals = [local('1', 'a.png', { status: 'queued' }), local('2', 'a.png', { folder_id: 'f_2' }), local('3', 'a.png', { size: 11 })];
  assert.equal(mergeJobs(locals, [server('j_a', 'a.png')]).length, 4);
});

test('a job that finished before its upload returned keeps hiding its local card', () => {
  const done = server('j_a', 'a.png', { status: 'done', item_id: 'i_a' });
  const merged = mergeJobs([local('1', 'a.png'), local('2', 'b.png')], [], new Map(), [done]);
  assert.deepEqual(merged.map(j => j.id), ['2']);
});

test('claims report the local time of every claimed card, shown or settled', () => {
  const done = server('j_b', 'b.png', { status: 'done', item_id: 'i_b' });
  const merged = mergeJobs([local('1', 'a.png'), local('2', 'b.png')], [server('j_a', 'a.png')], new Map(), [done]);
  assert.deepEqual([...merged.claims], [['j_b', '2026-12-01T10:00:00.002Z'], ['j_a', '2026-12-01T10:00:00.001Z']]);
});

test('a job already recorded in placed still hides its local card', () => {
  const placed = new Map([['j_a', '2026-12-01T10:00:00.001Z']]);
  const merged = mergeJobs([local('1', 'a.png')], [server('j_a', 'a.png')], placed);
  assert.deepEqual(merged.map(j => j.id), ['j_a']);
});

test('a finished job whose upload returned does not take the card of a new upload of the same file', () => {
  const done = server('j_old', 'a.png', { status: 'done', item_id: 'i_old' });
  const merged = mergeJobs([local('9', 'a.png')], [], new Map([['j_old', 'x']]), [done], new Set(['j_old']));
  assert.deepEqual(merged.map(j => j.id), ['9']);
});

test('a running job whose upload returned does not take the card of a new upload of the same file', () => {
  const merged = mergeJobs([local('9', 'a.png')], [server('j_old', 'a.png')], new Map(), [], new Set(['j_old']));
  assert.deepEqual(merged.map(j => j.id), ['9', 'j_old']);
});

test('with upload ids, a job claims exactly the card of its own upload', () => {
  const locals = [local('1', 'same.png', { client_upload_id: 'u1' }), local('2', 'same.png', { client_upload_id: 'u2' })];
  const merged = mergeJobs(locals, [server('j_2', 'same.png', { client_upload_id: 'u2' })]);
  assert.deepEqual(merged.map(j => j.id), ['1', 'j_2']);
  assert.equal(merged[1].sort_key, '2026-12-01T10:00:00.002Z');
});

test('after the upload returned, the recorded local time is the sort key', () => {
  const placed = new Map([['j_a', '2026-12-01T10:00:00.001Z']]);
  const merged = mergeJobs([], [server('j_a', 'a.png')], placed);
  assert.equal(sortKeyOf(merged[0], placed), '2026-12-01T10:00:00.001Z');
});
