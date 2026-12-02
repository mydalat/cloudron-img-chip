import { test } from 'node:test';
import assert from 'node:assert/strict';
import { confirmText, idleSelection, resultText, selectionReducer, settleText, stillThere } from './folder-delete.js';

test('the confirmation names one folder and counts the images', () => {
  assert.deepEqual(confirmText([{ name: 'Banner', item_count: 12 }]), {
    title: 'Xoá thư mục «Banner»?',
    text: 'Xoá thư mục «Banner» và 12 ảnh bên trong. Ảnh bị xoá khỏi kho, không khôi phục được.',
  });
  assert.equal(confirmText([{ name: 'Trống', item_count: 0 }]).text, 'Thư mục «Trống» đang trống. Xoá rồi thì không khôi phục được.');
});

test('the confirmation counts several folders and all their images', () => {
  const t = confirmText([{ name: 'A', item_count: 100 }, { name: 'B', item_count: 28 }, { name: 'C', item_count: 0 }]);
  assert.deepEqual(t, { title: 'Xoá 3 thư mục?', text: 'Xoá 3 thư mục và 128 ảnh bên trong. Ảnh bị xoá khỏi kho, không khôi phục được.' });
});

test('the result says what was deleted, what was busy and what failed', () => {
  const name = id => ({ f1: 'Banner' })[id];
  assert.deepEqual(resultText({ deleted: ['f1'], skipped: [], failed: [] }, name), { text: 'Đã xoá thư mục «Banner»', face: 'wink' });
  assert.deepEqual(resultText({ deleted: ['f1', 'f2'], skipped: [{ id: 'f3', reason: 'folder_busy' }, { id: 'f4', reason: 'not_found' }],
    failed: [{ id: 'f5', reason: 's3_error' }] }, name), {
    text: 'Đã xoá 2 thư mục; 1 thư mục đang có ảnh tải lên hoặc đang xử lý, thử lại sau; 1 thư mục chưa xoá hết ảnh, thử lại sau',
    face: 'dizzy',
  });
  assert.equal(resultText({ deleted: [], skipped: [{ id: 'f4', reason: 'not_found' }], failed: [] }, name).text, 'Thư mục đã được xoá trước đó');
});

test('each reason gets its own words; only images S3 refused say "not all images deleted"', () => {
  const r = resultText({ deleted: [], skipped: [{ id: 'a', reason: 'folder_deleting' }],
    failed: [{ id: 'b', reason: 's3_unavailable' }, { id: 'c', reason: 'timeout' }] }, () => '');
  assert.equal(r.text, '1 thư mục đang được xoá ở nơi khác; 1 thư mục chưa xoá được vì kho ảnh không phản hồi, thử lại sau; 1 thư mục còn ảnh chưa xoá, bấm xoá lại để tiếp tục');
  assert.equal(r.face, 'dizzy');
  assert.equal(resultText({ deleted: [], skipped: [{ id: 'a', reason: 'folder_deleting' }], failed: [] }, () => '').face, 'wink');
});

test('while folders are being deleted the choice is frozen, and selection ends only with the answer', () => {
  let s = selectionReducer(idleSelection, { type: 'start' });
  s = selectionReducer(s, { type: 'toggle', id: 'a' });
  s = selectionReducer(s, { type: 'toggle', id: 'b' });
  s = selectionReducer(s, { type: 'delete', ids: ['a', 'b'] });
  assert.deepEqual(s.deleting, ['a', 'b']);
  for (const action of [{ type: 'all', ids: ['c', 'd', 'e', 'f'] }, { type: 'toggle', id: 'c' }, { type: 'exit' },
    { type: 'keep', ids: new Set(['a', 'c']) }, { type: 'done', ids: ['x'] }]) {
    assert.equal(selectionReducer(s, action), s, action.type);
  }
  assert.deepEqual([...s.sel], ['a', 'b']);
  assert.equal(selectionReducer(s, { type: 'done', ids: ['a', 'b'] }), idleSelection);
});

const result = (over = {}) => ({ deleted: ['a', 'b'], skipped: [], failed: [], ...over });

test('folders vanishing before the answer end the delete at once, and the late answer adds nothing', () => {
  let s = selectionReducer({ ...idleSelection, selecting: true, sel: new Set(['a', 'b']) }, { type: 'delete', ids: ['a', 'b'] });
  // The bar counts only the folders still in the list.
  assert.equal(stillThere(s.deleting, new Set(['a', 'c'])), 1);
  s = selectionReducer(s, { type: 'keep', ids: new Set(['a', 'c']) });
  assert.deepEqual(s.deleting, ['a', 'b']);
  s = selectionReducer(s, { type: 'keep', ids: new Set(['c']) });
  assert.equal(s, idleSelection);
  // A new choice made before the answer stays when the answer comes.
  const next = selectionReducer(selectionReducer(s, { type: 'start' }), { type: 'toggle', id: 'c' });
  assert.equal(selectionReducer(next, { type: 'done', ids: ['a', 'b'] }), next);
  assert.equal(selectionReducer(s, { type: 'done', ids: ['a', 'b'] }), idleSelection);
  // Announced already: no second notice, except for folders left as they were.
  assert.equal(settleText(result(), true, () => ''), null);
  assert.equal(settleText(result({ skipped: [{ id: 'c', reason: 'not_found' }] }), true, () => ''), null);
  assert.deepEqual(settleText(result({ deleted: ['a'], skipped: [{ id: 'b', reason: 'folder_deleting' }] }), true, () => ''),
    { text: '1 thư mục đang được xoá ở nơi khác', face: 'wink' });
  assert.equal(settleText(result({ failed: [{ id: 'b', reason: 'timeout' }] }), true, () => '').text, '1 thư mục còn ảnh chưa xoá, bấm xoá lại để tiếp tục');
});

test('an answer before the folders vanish says everything and ends the delete as before', () => {
  let s = selectionReducer({ ...idleSelection, selecting: true, sel: new Set(['a', 'b']) }, { type: 'delete', ids: ['a', 'b'] });
  s = selectionReducer(s, { type: 'done', ids: ['a', 'b'] });
  assert.equal(s, idleSelection);
  assert.deepEqual(settleText(result({ skipped: [{ id: 'c', reason: 'folder_busy' }] }), false, () => ''),
    { text: 'Đã xoá 2 thư mục; 1 thư mục đang có ảnh tải lên hoặc đang xử lý, thử lại sau', face: 'dizzy' });
  // The events that follow change nothing.
  assert.equal(selectionReducer(s, { type: 'keep', ids: new Set() }), idleSelection);
});

test('outside a delete, folders gone elsewhere leave the choice', () => {
  const s = selectionReducer({ ...idleSelection, selecting: true, sel: new Set(['a', 'b']) }, { type: 'keep', ids: new Set(['b']) });
  assert.deepEqual([...s.sel], ['b']);
});
