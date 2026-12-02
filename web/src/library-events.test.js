import { test } from 'node:test';
import assert from 'node:assert/strict';
import { applyDeleted, applyFolderDeleted, applyRenamed, withLatestName, withoutFolders } from './library-events.js';

const item = (id, name, folder_id = 'f1') => ({ id, name, folder_id });
const base = { folderId: 'f1', items: [item('a', 'a.png'), item('b', 'b.png')], jobs: [], folders: [] };

test('a rename in the open folder changes the name in place and keeps the order', () => {
  const next = applyRenamed(base, { folder_id: 'f1', items: [item('b', 'mới.png')] });
  assert.deepEqual(next.items.map(it => [it.id, it.name]), [['a', 'a.png'], ['b', 'mới.png']]);
});

test('a rename already applied, or in another folder, returns the same snapshot', () => {
  const once = applyRenamed(base, { folder_id: 'f1', items: [item('b', 'mới.png')] });
  assert.equal(applyRenamed(once, { folder_id: 'f1', items: [item('b', 'mới.png')] }), once);
  assert.equal(applyRenamed(base, { folder_id: 'f2', items: [item('b', 'x.png', 'f2')] }), base);
  assert.equal(applyRenamed(base, { folder_id: 'f1', items: [item('z', 'z.png')] }), base);
});

test('a delete removes the images and any finished job still holding their card', () => {
  const data = { ...base, jobs: [{ id: 'j1', item_id: 'b', status: 'done' }, { id: 'j2', item_id: null, status: 'queued' }] };
  const next = applyDeleted(data, { folder_id: 'f1', ids: ['b'] });
  assert.deepEqual(next.items.map(it => it.id), ['a']);
  assert.deepEqual(next.jobs.map(j => j.id), ['j2']);
});

test('a delete already applied, or in another folder, returns the same snapshot', () => {
  const once = applyDeleted(base, { folder_id: 'f1', ids: ['a'] });
  assert.equal(applyDeleted(once, { folder_id: 'f1', ids: ['a'] }), once);
  assert.equal(applyDeleted(base, { folder_id: 'f2', ids: ['a'] }), base);
});

test('an image inserted after its rename event takes the new name; others are left as they are', () => {
  const names = new Map([['b', 'mới.png']]);
  const late = item('b', 'b.png');
  assert.deepEqual(withLatestName(late, names), item('b', 'mới.png'));
  const other = item('a', 'a.png');
  assert.equal(withLatestName(other, names), other);
  const same = item('b', 'mới.png');
  assert.equal(withLatestName(same, names), same);
});

test('a deleted folder leaves the folder list with its failed jobs; applied twice nothing changes', () => {
  const data = { ...base, folders: [{ id: 'f1' }, { id: 'f2' }], jobs: [{ id: 'j1', folder_id: 'f2', status: 'error' }, { id: 'j2', folder_id: 'f1', status: 'error' }] };
  const next = applyFolderDeleted(data, { id: 'f2' });
  assert.deepEqual(next.folders.map(f => f.id), ['f1']);
  assert.deepEqual(next.jobs.map(j => j.id), ['j2']);
  assert.equal(applyFolderDeleted(next, { id: 'f2' }), next);
});

test('a folder list read before a deletion does not bring the deleted folder back', () => {
  const late = [{ id: 'f1' }, { id: 'f2' }];
  assert.deepEqual(withoutFolders(late, new Set(['f2'])).map(f => f.id), ['f1']);
  assert.equal(withoutFolders(late, new Set()), late);
  assert.equal(withoutFolders(late, new Set(['f9'])), late);
});
