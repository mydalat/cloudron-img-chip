import { test } from 'node:test';
import assert from 'node:assert/strict';
import { appendPage, canImport, collectAll, emptySelection, importLabel, listPath, placeKey, placeState, setAll, sharedChoice, toggle }
  from './shared-drive.js';

const img = (id, extra = {}) => ({ id, name: id + '.png', media: 'image', supported: true, ...extra });

test('listPath asks for a folder, the root or a search', () => {
  assert.equal(listPath({ drive: 'D1' }), 'drive/list?drive=D1');
  assert.equal(listPath({ drive: 'D1', folder: 'D1' }), 'drive/list?drive=D1');
  assert.equal(listPath({ drive: 'D1', folder: 'F1', page: 'p 2', into: 'f_x' }), 'drive/list?drive=D1&folder=F1&page=p+2&into=f_x');
  assert.equal(listPath({ drive: 'D1', folder: 'F1', query: '  balo   da ' }), 'drive/list?drive=D1&q=balo+da');
});

test('the choice keeps files from other folders and ignores folders and unsupported rows', () => {
  let sel = toggle(emptySelection(), img('a'), 'd/');
  sel = toggle(sel, { id: 'f', media: 'folder', supported: true }, 'd/');
  sel = toggle(sel, img('x', { supported: false }), 'd/');
  assert.deepEqual([...sel.chosen.keys()], ['a']);
  const here = [img('b'), img('c'), { id: 'g', media: 'folder', supported: true }];
  sel = setAll(sel, here, true, 'd/sub', true);
  assert.deepEqual(placeState(sel, here, 'd/sub'), { files: 2, all: true, some: false });
  sel = setAll(sel, here, false, 'd/sub');
  assert.deepEqual([...sel.chosen.keys()], ['a']);
  assert.equal(toggle(sel, img('a'), 'd/').chosen.size, 0);
});

const pageOf = (from, n) => Array.from({ length: n }, (_, i) => img('c' + (from + i)));

test('«Bỏ chọn tất cả» in a folder whose 80 files were all chosen drops all 80, not only the page shown', () => {
  const parent = placeKey({ drive: 'd' }), child = placeKey({ drive: 'd', folder: 'sub' });
  let sel = toggle(emptySelection(), img('p1'), parent);           // 1 file in the parent
  const all = pageOf(0, 80);
  sel = setAll(sel, all, true, child, true);                         // «Chọn tất cả» in the child, every page fetched
  assert.equal(sharedChoice(sel.chosen).count, 81);
  const firstPage = all.slice(0, 25);                                // back in the child: only its first page shows again
  assert.deepEqual(placeState(sel, firstPage, child, true), { files: 25, all: true, some: false });
  sel = setAll(sel, firstPage, false, child);                        // untick the box
  assert.deepEqual(sharedChoice(sel.chosen).ids, ['p1']);
  assert.deepEqual(placeState(sel, firstPage, child, true), { files: 25, all: false, some: false });
  assert.equal(importLabel(sharedChoice(sel.chosen)), 'Nhập 1 tệp');
});

test('a folder only partly chosen shows a half box, also when its chosen files are on a page not shown', () => {
  const child = placeKey({ drive: 'd', folder: 'sub' });
  const all = pageOf(0, 80);
  let sel = setAll(emptySelection(), all, true, child, true);
  sel = toggle(sel, all[60], child);                                  // one file of a later page unticked
  const firstPage = all.slice(0, 25);
  assert.deepEqual(placeState(sel, firstPage, child, true), { files: 25, all: false, some: true });
  sel = setAll(sel, firstPage, false, child);
  assert.equal(sel.chosen.size, 0);
  // a file chosen in a search, then the folder chosen and unchosen: it goes too
  sel = toggle(emptySelection(), all[70], placeKey({ drive: 'd', query: 'C70' }));
  sel = setAll(sel, all, true, child, true);
  sel = setAll(sel, firstPage, false, child);
  assert.equal(sel.chosen.size, 0);
  assert.equal(placeKey({ drive: 'd', query: '  C70 ' }), placeKey({ drive: 'd', query: 'c70' }));
});

test('import waits while «Chọn tất cả» still fetches pages, so it never sends fewer files than shown', async () => {
  const parent = placeKey({ drive: 'd' }), child = placeKey({ drive: 'd', folder: 'sub' });
  let sel = toggle(emptySelection(), img('p1'), parent);
  let release;
  const page2 = new Promise(resolve => { release = resolve; });
  const fetchPage = () => page2;                                      // page 2 held, as on a slow network
  const pending = collectAll(fetchPage, pageOf(0, 25), 'tok2');
  const sending = [];
  const trySubmit = selecting => { const c = sharedChoice(sel.chosen); if (canImport(c, { selecting })) sending.push(c.ids); };
  trySubmit(true);                                                    // the import button while pages load
  assert.deepEqual(sending, []);
  release({ items: pageOf(25, 55), next: '' });
  const all = await pending;
  sel = setAll(sel, all.items, true, child, !all.next);
  trySubmit(false);
  assert.equal(sending.length, 1);
  assert.equal(sending[0].length, 81);
  assert.equal(canImport(sharedChoice(sel.chosen), { busy: true }), false);
  assert.equal(canImport(sharedChoice(new Map())), false);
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
  assert.deepEqual(setAll(emptySelection(), all.items, true, 'd/', true).chosen.size, 5);
});
