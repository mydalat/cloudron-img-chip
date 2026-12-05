import { progressPercent } from './media.js';

// What the open folder shows: its filter counts, its summary line, and the state of each card. Pure, so it is tested.

const VIDEO_NAME = /\.(mp4|m4v|mov|webm|mkv|avi|m2ts|mts|3gp|mpeg|mpg)$/i;
const AUDIO_NAME = /\.(m4a|m4b|mp3|aac|wav|flac|ogg|opus|weba|mka)$/i;

// Image, video or audio, for an item (the server says) or a job (its kind, or what the browser knew when sending it).
export function mediaOf(entry) {
  if (entry.media) return entry.media;
  if (entry.kind === 'video') return 'video';
  if (entry.kind === 'extract') return 'audio';
  if (entry.kind === 'clean') return 'image';
  if (VIDEO_NAME.test(entry.name || '')) return 'video';
  if (AUDIO_NAME.test(entry.name || '')) return 'audio';
  return 'image';
}

// «Tất cả / Ảnh / Reels» (and «Nhạc» when the folder has music): every card shown counts once, cards in progress too.
export function filterCounts(items, jobs) {
  const counts = { all: 0, image: 0, video: 0, audio: 0 };
  for (const entry of [...items, ...jobs]) {
    counts.all++;
    counts[mediaOf(entry)]++;
  }
  return counts;
}

export function filterOptions(counts) {
  const options = [
    { value: 'all', label: 'Tất cả' },
    { value: 'image', label: `Ảnh (${counts.image})` },
    { value: 'video', label: `Reels (${counts.video})` },
  ];
  if (counts.audio) options.push({ value: 'audio', label: `Nhạc (${counts.audio})` });
  return options;
}

export const matchesFilter = (entry, filter) => filter === 'all' || mediaOf(entry) === filter;

const BUSY = ['queued', 'uploading', 'processing'];

// «10 tệp · 2 ảnh đang gỡ watermark · 1 video đang lồng nhạc · 3 tệp đang chờ · 1 tệp lỗi», from the folder's real state.
export function folderSummary(itemCount, jobs) {
  let cleaning = 0, mixing = 0, waiting = 0, failed = 0;
  for (const job of jobs) {
    if (job.status === 'error') failed++;
    else if (!BUSY.includes(job.status)) continue;
    else if (job.status !== 'processing') waiting++;
    else if (mediaOf(job) === 'image') cleaning++;
    else mixing++;
  }
  return [
    `${itemCount} tệp`,
    cleaning && `${cleaning} ảnh đang gỡ watermark`,
    mixing && `${mixing} video đang xử lý nhạc`,
    waiting && `${waiting} tệp đang chờ`,
    failed && `${failed} tệp lỗi`,
  ].filter(Boolean).join(' · ');
}

export const STAGE = {
  queued: { art: 'f-sleepy', text: 'Đang chờ tới lượt' },
  uploading: { art: 'w-insert', text: 'Đang tải lên' },
  processing: { art: 'w-focus', text: 'Đang gỡ watermark' },
  done: { art: 'w-done', text: 'Xong' },
  error: { art: 'f-dizzy', text: 'Lỗi' },
};

const PHASES = {
  gdrive: 'Đang tải từ Google Drive', waiting_music: 'Đang chờ nhạc', downloading: 'Đang tải nhạc từ link', extracting: 'Đang tách tiếng',
  measuring: 'Đang đo âm lượng', encoding: 'Đang xuất video', checking: 'Đang kiểm chất lượng', uploading: 'Đang lưu lên S3',
};

export function jobLabel(job) {
  if (job.error) return job.error;
  if (job.kind === 'drive_up') {
    if (job.status === 'done') return job.stage === 'drive_exists' ? 'Đã có trên Drive, không gửi lại' : 'Đã lên Drive';
    return job.status === 'queued' ? 'Đang chờ lên Drive' : 'Đang đưa lên Drive';
  }
  if (PHASES[job.stage] && job.status !== 'done') return PHASES[job.stage];
  if (job.status === 'queued' && job.position) return `Đang chờ · vị trí ${job.position}`;
  if (job.status === 'uploading' && !job.local) return 'Đang lưu tệp lên S3';
  if (job.status === 'processing' && job.kind === 'video') return 'Đang lồng nhạc';
  if (job.status === 'processing' && job.kind === 'extract') return 'Đang nhập nhạc';
  return STAGE[job.status].text;
}

// A card in progress: what its picture says (the percent when the job reports one, else its step) and its tone.
export function cardState(job) {
  const percent = progressPercent(job);
  const tone = job.status === 'error' ? 'error' : job.status === 'done' ? 'done' : job.status === 'queued' ? 'wait' : 'busy';
  return { tone, percent, label: jobLabel(job), badge: percent != null && tone === 'busy' ? `${percent}%` : jobLabel(job) };
}

// The API keeps the library's labels; the card says what was removed in Vietnamese. Brand names stay as they are.
export function signalLabel(signal) {
  const visible = signal.match(/^(.+?) visible watermark\b/i);
  return visible ? `Đã gỡ watermark ${visible[1]}` : `Đã gỡ ${signal}`;
}

// The labels of a finished file. A video item only exists once music was mixed into it (without music only the sound is
// kept, in the music folder), so every video says so.
export function resultLabels(item) {
  const labels = (Array.isArray(item.signals) ? item.signals : []).map(signal => ({ key: signal, text: signalLabel(signal), title: signal }));
  if (item.media === 'video') labels.push({ key: 'music', text: 'Đã lồng nhạc' });
  return labels;
}
