import test from 'node:test';
import assert from 'node:assert/strict';
import { mediaAccept, mediaInfo, progressPercent, videoHint, needsMusicPicker, splitMediaBatch, jobsAfterSnapshot, itemsAfterSnapshot, primaryFor } from './media.js';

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

test('both folder pickers offer video and split a mixed selection into a single video batch', async () => {
  assert.equal(mediaAccept(false), 'image/*,video/*');
  assert.equal(mediaAccept(true), 'audio/*,video/*');
  const video = new File(['....ftypisom'], 'movie.png', { type: 'image/png' });
  const second = new File(['RIFF....AVI '], 'movie.avi', { type: '' });
  const track = new File(['....ftypM4A '], 'track.mp4', { type: 'video/mp4' });
  const photo = new File(['RIFF....WEBP'], 'picture.webp', { type: 'image/webp' });
  assert.deepEqual(await splitMediaBatch([track, video, photo, second]), { videos: [video, second], direct: [track, photo] });
});

test('large selections keep file reads bounded and retain picker order', async () => {
  let active = 0, peak = 0;
  const files = Array.from({ length: 100 }, (_, i) => ({
    name: i + '.jpg', type: 'image/jpeg',
    slice() { return { async arrayBuffer() {
      peak = Math.max(peak, ++active);
      await Promise.resolve();
      active--;
      return Uint8Array.of(255, 216, 255);
    } }; },
  }));
  assert.deepEqual((await splitMediaBatch(files)).direct, files);
  assert.ok(peak > 1 && peak <= 16);
});

test('video form offers extraction into the configured music folder before loading the library', async () => {
  const { createServer } = await import('vite');
  const { createElement } = await import('react');
  const { renderToStaticMarkup } = await import('react-dom/server');
  const server = await createServer({ server: { middlewareMode: true, hmr: false, watch: null }, appType: 'custom' });
  try {
    const { MusicForm } = await server.ssrLoadModule('/src/music-form.jsx');
    const render = (mode, destinationName) => renderToStaticMarkup(createElement(MusicForm, {
      mode, destinationName, count: 2, folderName: 'Âm thanh', status: { ytdlp_enabled: true },
    }));
    for (const folder of ['Clip mới', 'Âm thanh']) {
      const html = render('video', folder);
      assert.match(html, /Tải lên 2 video/);
      assert.match(html, /Không chọn nhạc: chỉ tách tiếng vào Âm thanh/);
      assert.match(html, /<option value="none" selected="">/);
      assert.match(html, /<button class="btn primary press spin-label">Tách tiếng<\/button>/);
      assert.doesNotMatch(html, /Nhập để nghe thử/);
    }
    assert.doesNotMatch(render('retry', 'Clip mới'), /value="none"/);
    assert.doesNotMatch(render('link', 'Âm thanh'), /value="none"/);
    const { MediaPlayer } = await server.ssrLoadModule('/src/media-player.jsx');
    const video = renderToStaticMarkup(createElement(MediaPlayer, { item: { id: 'film', media: 'video', width: 720, height: 1280 } }));
    assert.match(video, /aspect-ratio:720 \/ 1280/);
  } finally {
    await server.close();
  }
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

test('final folder snapshot restores missing items and retires jobs whose result belongs elsewhere', () => {
  const job = { id: 'extract', status: 'processing', folder_id: 'clips', revision: 1 };
  const done = { ...job, status: 'done', item_id: 'sound', revision: 2 };
  const ticks = new Map([[job.id, done]]);
  const sound = { id: 'sound', folder_id: 'music', job_id: 'extract' };
  assert.deepEqual(jobsAfterSnapshot([job], ticks), []);
  assert.deepEqual(itemsAfterSnapshot([], new Map()), []);
  assert.deepEqual(itemsAfterSnapshot([sound], new Map()), [sound]);
  const updated = { ...sound, name: 'Nhạc mới' };
  assert.deepEqual(itemsAfterSnapshot([sound], new Map([[sound.id, updated]])), [updated]);
  assert.deepEqual(itemsAfterSnapshot([], new Map([[sound.id, updated]])), [updated]);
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
  for (const folder of ['folder', 'music']) {
    await upload(folder, new Blob(['video']), () => {}, 1024, 'extract', {});
    assert.equal(forms.at(-1).url, '/api/folders/' + folder + '/uploads?media=1');
    assert.deepEqual(Object.keys(forms.at(-1).fields).sort(), ['client_upload_id', 'file']);
  }
});
