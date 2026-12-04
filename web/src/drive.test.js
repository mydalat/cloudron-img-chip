import test from 'node:test';
import assert from 'node:assert/strict';
import { choiceState, cleanLink, initialChoice, mediaLabel, submitLabel, rowNote } from './drive.js';

const listing = {
  kind: 'folder', max_files: 2, items: [
    { id: 'a', name: 'anh.png', media: 'image', size: 10, supported: true },
    { id: 'b', name: 'clip.mp4', media: 'video', size: 30, supported: true },
    { id: 'c', name: 'ghi chú', media: 'native', size: null, supported: false, reason: 'x' },
    { id: 'd', name: 'b.png', media: 'image', size: 5, supported: true },
  ],
};

test('a mixed folder starts with every supported file chosen, unsupported never', () => {
  const chosen = initialChoice(listing);
  assert.deepEqual([...chosen], ['a', 'b', 'd']);
  const state = choiceState(listing, chosen);
  assert.equal(state.count, 3);
  assert.equal(state.videos, 1);
  assert.equal(state.bytes, 45);
  assert.equal(state.tooMany, true);
  assert.equal(submitLabel(state), 'Tải 3 tệp');
});

test('an unsupported id forced into the choice is not counted', () => {
  const state = choiceState(listing, new Set(['c', 'a']));
  assert.deepEqual(state.ids, ['a']);
  assert.equal(state.videos, 0);
  assert.equal(state.tooMany, false);
});

test('nothing chosen', () => {
  assert.equal(submitLabel(choiceState(listing, new Set())), 'Chưa chọn tệp');
});

test('labels and pasted links', () => {
  assert.equal(mediaLabel({ media: 'native' }), 'Google Docs');
  assert.equal(mediaLabel({ media: 'weird' }), 'Tệp khác');
  assert.equal(cleanLink('  Link: https://drive.google.com/drive/folders/abc?usp=sharing  '), 'https://drive.google.com/drive/folders/abc?usp=sharing');
  assert.equal(cleanLink(' abc '), 'abc');
});

test('a mixed folder opened in an ordinary folder keeps its tracks: they are chosen and go to the music folder', () => {
  const listing = { kind: 'folder', max_files: 200, items: [
    { id: 'i', media: 'image', size: 10, supported: true, reason: null, to_music: false },
    { id: 'v', media: 'video', size: 20, supported: true, reason: null, to_music: false },
    { id: 'a', media: 'audio', size: 30, supported: true, reason: null, to_music: true },
    { id: 'd', media: 'native', size: null, supported: false, reason: 'Tệp Google Docs không tải được.', to_music: false },
  ] };
  const state = choiceState(listing, initialChoice(listing));
  assert.deepEqual([state.count, state.videos, state.ids], [3, 1, ['i', 'v', 'a']]);
  assert.equal(rowNote(listing.items[2]), 'vào thư mục nhạc');
  assert.equal(rowNote(listing.items[0]), '');
  assert.equal(rowNote(listing.items[3]), 'Tệp Google Docs không tải được.');
});

test('a file Drive could not type may be a video, so the music step is offered', () => {
  const listing = { kind: 'folder', items: [
    { id: 'v', media: 'video', size: 1, supported: true }, { id: 'f', media: 'file', size: 1, supported: true },
    { id: 'i', media: 'image', size: 1, supported: true }] };
  assert.equal(choiceState(listing, initialChoice(listing)).videos, 2);
});
