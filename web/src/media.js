// The server inspects bytes. These hints only decide when to offer music before sending a file.
export const mediaAccept = 'image/*,video/*,audio/*';

export function videoHint(file) {
  if (file.type) return file.type.startsWith('video/') || (file.type === 'application/octet-stream' && videoExtension(file.name));
  return videoExtension(file.name);
}

function videoExtension(name) {
  return /\.(mp4|m4v|mov|webm|mkv|avi|m2ts|mts|3gp|mpeg|mpg)$/i.test(name);
}

// A picture given a movie suffix can still be uploaded without first creating a music track.
export async function needsMusicPicker(file) {
  if (!videoHint(file)) return false;
  try {
    const header = new Uint8Array(await file.slice(0, 64).arrayBuffer());
    const bytes = String.fromCharCode(...header);
    if (header[0] === 0xff && header[1] === 0xd8 && header[2] === 0xff) return false;
    if (header[0] === 0x89 && bytes.slice(1, 4) === 'PNG') return false;
    if (bytes.startsWith('RIFF') && ['WEBP', 'WAVE'].includes(bytes.slice(8, 12))) return false;
    if (bytes.slice(4, 8) === 'ftyp' && /^(avif|avis|heic|heix|mif1|M4A )$/.test(bytes.slice(8, 12))) return false;
    if (bytes.startsWith('ID3') || bytes.startsWith('fLaC')) return false;
  } catch { /* The server can still inspect the file. */ }
  return true;
}

export function formatTime(seconds = 0) {
  const n = Math.max(0, Math.floor(Number(seconds) || 0));
  return Math.floor(n / 60) + ':' + String(n % 60).padStart(2, '0');
}

export function cueTime(seconds) {
  const tenth = Math.round((seconds || 0) * 10);
  return formatTime(tenth / 10) + (tenth % 10 ? ',' + tenth % 10 : '');
}

export function mediaInfo(item) {
  const dimensions = item.width + '×' + item.height;
  if (item.media === 'audio') return 'Nhạc · ' + formatTime(item.duration);
  if (item.media === 'video') return 'Video · ' + formatTime(item.duration) + ' · ' + dimensions;
  return dimensions;
}

export function progressPercent(job) {
  if (!Number.isFinite(job.progress) || job.status === 'queued' || job.status === 'error') return undefined;
  return Math.max(0, Math.min(100, Math.round(job.progress * (job.local ? 100 : 1))));
}

// SSE ticks that arrived during a slow snapshot must survive the read. Snapshots can still remove dismissed jobs.
export function jobsAfterSnapshot(snapshot, events) {
  const indexed = new Map(snapshot.map(job => [job.id, job]));
  for (const job of events.values()) {
    const seen = indexed.get(job.id);
    if (job.status === 'done') indexed.delete(job.id);
    else if (!seen || (job.revision ?? 0) >= (seen.revision ?? 0)) indexed.set(job.id, job);
  }
  return [...indexed.values()];
}

export function primaryFor(item, job) {
  return job.item_id === item.id || item.job_id === job.id;
}
