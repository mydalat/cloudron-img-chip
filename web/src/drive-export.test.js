import test from 'node:test';
import assert from 'node:assert/strict';
import { exportBody, exportKinds, exportPlan, existsText, folderKinds } from './drive-export.js';
import { listPath } from './shared-drive.js';

const both = { image: { name: 'Ảnh đã xử lý' }, video: { name: 'Video đã xử lý' } };

test('types are counted, music apart from videos', () => {
  assert.deepEqual(exportKinds([{ media: 'image' }, { media: 'video' }, { media: 'audio' }, {}]), { image: 2, video: 1, audio: 1 });
});

test('without a chosen folder each type names its default folder', () => {
  const plan = exportPlan({ count: 3, kinds: { image: 1, video: 1, audio: 1 }, place: null, defaults: both });
  assert.equal(plan.ready, true);
  assert.equal(plan.label, 'Đưa 3 tệp vào thư mục mặc định');
  assert.deepEqual(plan.lines.map(l => l.text), ['Ảnh → Ảnh đã xử lý', 'Video, nhạc → Video đã xử lý']);
});

test('a chosen folder takes every file', () => {
  const plan = exportPlan({ count: 2, kinds: { image: 2, video: 0, audio: 0 }, place: { name: 'Đích' }, defaults: {} });
  assert.deepEqual([plan.ready, plan.label, plan.lines], [true, 'Đưa 2 tệp vào «Đích»', []]);
});

test('a type without a usable default blocks until a folder is chosen', () => {
  const plan = exportPlan({ count: 2, kinds: { image: 1, video: 1, audio: 0 }, place: null,
    defaults: { image: { name: 'A' }, video: null } });
  assert.equal(plan.ready, false);
  assert.match(plan.note, /video/);
  const broken = exportPlan({ count: 1, kinds: { image: 0, video: 0, audio: 1 }, place: null,
    defaults: { image: { name: 'A' }, video: { error: 'Thư mục mặc định không dùng được: x' } } });
  assert.equal(broken.ready, false);
  assert.equal(broken.lines[0].error, true);
  const onlyImages = exportPlan({ count: 1, kinds: { image: 1, video: 0, audio: 0 }, place: null,
    defaults: { image: { name: 'A' }, video: { error: 'x' } } });
  assert.equal(onlyImages.ready, true); // the broken video default does not stop images
});

test('no defaults at all: the folder must be chosen, as before', () => {
  const plan = exportPlan({ count: 1, kinds: { image: 1, video: 0, audio: 0 }, place: null, defaults: { image: null, video: null } });
  assert.deepEqual([plan.ready, plan.label, plan.lines], [false, 'Chọn thư mục để đưa lên', []]);
  assert.equal(exportPlan({ count: 1, kinds: null, place: null, defaults: undefined }).ready, false);
});

test('whole folders (types unknown) go when one default works; the cap is shown', () => {
  const plan = exportPlan({ count: 4, kinds: null, place: null, defaults: { image: { name: 'A' }, video: null } });
  assert.equal(plan.ready, true);
  assert.equal(plan.lines.length, 2);
  const over = exportPlan({ count: 201, kinds: null, place: { name: 'B' }, defaults: both, max: 200 });
  assert.equal(over.ready, false);
  assert.match(over.note, /200/);
});

test('the request names the chosen place, a drive root by its id', () => {
  assert.deepEqual(exportBody({ place: null, items: ['i1'] }), { items: ['i1'], folder_ids: [] });
  assert.deepEqual(exportBody({ place: { drive: 'd1', folder: '' }, folderIds: ['f1'] }), { items: [], folder_ids: ['f1'], target_id: 'd1', drive_id: 'd1' });
  assert.deepEqual(exportBody({ place: { drive: 'd1', folder: 'x1' } }), { items: [], folder_ids: [], target_id: 'x1', drive_id: 'd1' });
});

test('folders only listing and the already-there notice', () => {
  assert.equal(listPath({ drive: 'd1', folder: 'x1', foldersOnly: true }), 'drive/list?drive=d1&folder=x1&folders_only=1');
  assert.equal(existsText(['a.png']), '«a.png» đã có trên Drive, không gửi lại');
  assert.equal(existsText(['a', 'b']), '2 tệp đã có trên Drive, không gửi lại');
});

test('whole folders: their files are counted by type, so a type without a usable default blocks the button', () => {
  const kinds = folderKinds([{ kinds: { image: 2, video: 1, audio: 0 } }, { kinds: { image: 0, video: 0, audio: 1 } }]);
  assert.deepEqual(kinds, { image: 2, video: 1, audio: 1 });
  const plan = exportPlan({ count: 4, kinds, place: null, defaults: { image: { name: 'Ảnh' }, video: { error: 'Thư mục mặc định không dùng được: x' } } });
  assert.equal(plan.ready, false);
  assert.match(plan.note, /video, nhạc/);
  const images = exportPlan({ count: 2, kinds: folderKinds([{ kinds: { image: 2, video: 0, audio: 0 } }]), place: null,
    defaults: { image: { name: 'Ảnh' }, video: { error: 'x' } } });
  assert.equal(images.ready, true);
  assert.equal(folderKinds([{ item_count: 3 }]), null); // an older server: types unknown, the server decides
});
