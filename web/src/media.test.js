import test from 'node:test';
import assert from 'node:assert/strict';
import { mediaInfo, progressPercent, videoHint, needsMusicPicker, jobsAfterSnapshot, primaryFor } from './media.js';

test('picker partitions mixed batches, while an unknown type can still be inspected by the server', () => {
  const files = [{ type: 'image/jpeg', name: 'a.mp4' }, { type: 'video/quicktime', name: 'b.xyz' }, { type: '', name: 'C.MOV' }, { type: 'audio/mp4', name: 'd.m4a' }];
  assert.deepEqual(files.filter(videoHint), [files[1], files[2]]);
});

test('an image labeled as MP4 can be submitted without a music track', async () => {
  const jpeg = new File([Uint8Array.of(255, 216, 255, 224)], 'photo.mp4', { type: 'video/mp4' });
  assert.equal(await needsMusicPicker(jpeg), false);
  const movie = new File(['....ftypisom'], 'movie.mp4', { type: 'video/mp4' });
  assert.equal(await needsMusicPicker(movie), true);
});

test('progress uses XHR fraction and server percent independently', () => {
  assert.equal(progressPercent({ status: 'uploading', local: true, progress: .78 }), 78);
  assert.equal(progressPercent({ status: 'processing', progress: 42 }), 42);
  assert.equal(progressPercent({ status: 'processing' }), undefined);
});

test('audio captions use duration and video retains dimensions', () => {
  assert.equal(mediaInfo({ media: 'audio', duration: 66.8, width: 0, height: 0 }), 'Nhạc · 1:06');
  assert.equal(mediaInfo({ media: 'video', duration: 59, width: 720, height: 1280 }), 'Video · 0:59 · 720×1280');
});

test('a late snapshot keeps recent ticks and finished jobs stay gone', () => {
  const stale = [{ id: 'a', revision: 4 }, { id: 'b', revision: 6 }, { id: 'c', revision: 7 }];
  const events = new Map([['a', { id: 'a', revision: 7, progress: 90 }], ['b', { id: 'b', status: 'done', revision: 8 }], ['c', { id: 'c', revision: 4 }]]);
  assert.deepEqual(jobsAfterSnapshot(stale, events), [events.get('a'), stale[2]]);
});

test('only a primary item takes a job card even when timestamps collide', () => {
  const job = { id: 'a', item_id: 'video', created_at: 'same' };
  assert.equal(primaryFor({ id: 'music', created_at: 'same' }, job), false);
  assert.equal(primaryFor({ id: 'video', job_id: 'a' }, job), true);
});

test('upload sends the shared music choice with each video to the media endpoint', async t => {
  const { upload } = await import('./api.js');
  const forms = [];
  class CaptureXHR {
    upload = {};
    open(method, url) { this.method = method; this.url = url; }
    send(form) {
      forms.push({ method: this.method, url: this.url, fields: Object.fromEntries(form) });
      this.status = 202;
      this.response = { id: 'accepted' };
      this.onload();
      this.onloadend();
    }
  }
  const previous = globalThis.XMLHttpRequest;
  globalThis.XMLHttpRequest = CaptureXHR;
  t.after(() => { if (previous) globalThis.XMLHttpRequest = previous; else delete globalThis.XMLHttpRequest; });
  const fields = { music_job_id: 'parent', music_start_s: 2.3 };
  for (const id of ['a', 'b']) {
    await upload('folder', new Blob(['one']), () => {}, 1024, id, fields);
  }
  assert.deepEqual(forms.map(({ method, url }) => [method, url]), Array(2).fill(['POST', '/api/folders/folder/uploads?media=1']));
  assert.deepEqual(forms.map(({ fields: { file, ...options } }) => options), [
    { client_upload_id: 'a', music_job_id: 'parent', music_start_s: '2.3' },
    { client_upload_id: 'b', music_job_id: 'parent', music_start_s: '2.3' },
  ]);
});
