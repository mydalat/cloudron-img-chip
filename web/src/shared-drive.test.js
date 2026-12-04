import { test } from 'node:test';
import assert from 'node:assert/strict';
import { appendPage, collectAll, importLabel, listPath, placeState, setAll, sharedChoice, toggle } from './shared-drive.js';

const img = (id, extra = {}) => ({ id, name: id + '.png', media: 'image', supported: true, ...extra });

test('listPath asks for a folder, the root or a search', () => {
  assert.equal(listPath({ drive: 'D1' }), 'drive/list?drive=D1');
  assert.equal(listPath({ drive: 'D1', folder: 'D1' }), 'drive/list?drive=D1');
  assert.equal(listPath({ drive: 'D1', folder: 'F1', page: 'p 2', into: 'f_x' }), 'drive/list?drive=D1&folder=F1&page=p+2&into=f_x');
  assert.equal(listPath({ drive: 'D1', folder: 'F1', query: '  balo   da ' }), 'drive/list?drive=D1&q=balo+da');
});

test('the choice keeps files from other folders and ignores folders and unsupported rows', () => {
  let chosen = toggle(new Map(), img('a'));
  chosen = toggle(chosen, { id: 'f', media: 'folder', supported: true });
  chosen = toggle(chosen, img('x', { supported: false }));
  assert.deepEqual([...chosen.keys()], ['a']);
  const here = [img('b'), img('c'), { id: 'g', media: 'folder', supported: true }];
  chosen = setAll(chosen, here, true);
  assert.deepEqual([...chosen.keys()].sort(), ['a', 'b', 'c']);
  assert.deepEqual(placeState(chosen, here), { files: 2, picked: 2, all: true, some: false });
  chosen = setAll(chosen, here, false);
  assert.deepEqual([...chosen.keys()], ['a']);
  assert.equal(toggle(chosen, img('a')).size, 0);
});

test('sharedChoice counts videos and the cap', () => {
  const chosen = new Map([img('a'), img('v', { media: 'video' }), img('u', { media: 'file' }), img('m', { media: 'audio' })].map(it => [it.id, it]));
  assert.deepEqual(sharedChoice(chosen, 3), { count: 4, videos: 2, tooMany: true, ids: ['a', 'v', 'u', 'm'] });
  assert.equal(importLabel(sharedChoice(chosen)), 'Nhập 4 tệp');
  assert.equal(importLabel(sharedChoice(new Map())), 'Chưa chọn tệp');
});

test('appendPage drops rows already shown', () => {
  assert.deepEqual(appendPage([img('a'), img('b')], [img('b'), img('c')]).map(it => it.id), ['a', 'b', 'c']);
});

test('collectAll fetches every remaining page, or stops past the cap', async () => {
  const pages = { p2: { items: [img('c'), img('d')], next: 'p3' }, p3: { items: [img('e')], next: '' } };
  const asked = [];
  const fetchPage = async token => { asked.push(token); return pages[token]; };
  const all = await collectAll(fetchPage, [img('a'), img('b')], 'p2');
  assert.deepEqual(all.items.map(it => it.id), ['a', 'b', 'c', 'd', 'e']);
  assert.equal(all.next, '');
  assert.deepEqual(asked, ['p2', 'p3']);
  const capped = await collectAll(fetchPage, [img('a'), img('b')], 'p2', 3);
  assert.deepEqual(capped.items.map(it => it.id), ['a', 'b', 'c', 'd']);
  assert.equal(capped.next, 'p3');
  assert.deepEqual(setAll(new Map(), all.items, true).size, 5);
});
