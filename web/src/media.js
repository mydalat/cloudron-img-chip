// The server inspects bytes. These hints only decide when to offer music before sending a file.
export function mediaAccept(isMusic) {
  return isMusic ? 'audio/*,video/*' : 'image/*,video/*';
}

export function videoHint(file) {
  if (file.type) return file.type.startsWith('video/') || (file.type === 'application/octet-stream' && videoExtension(file.name));
  return videoExtension(file.name);
}

function videoExtension(name) {
  return /\.(mp4|m4v|mov|webm|mkv|avi|m2ts|mts|3gp|mpeg|mpg)$/i.test(name);
}

// A picture given a movie suffix can still be uploaded without first creating a music track.
export async function needsMusicPicker(file) {
  try {
    const header = new Uint8Array(await file.slice(0, 64).arrayBuffer());
    const bytes = String.fromCharCode(...header);
    if (header[0] === 0xff && header[1] === 0xd8 && header[2] === 0xff) return false;
    if (header[0] === 0x89 && bytes.slice(1, 4) === 'PNG') return false;
    if (bytes.startsWith('RIFF')) {
      if (bytes.slice(8, 12) === 'AVI ') return true;
      if (['WEBP', 'WAVE'].includes(bytes.slice(8, 12))) return false;
    }
    if (bytes.slice(4, 8) === 'ftyp') {
      if (/^(avif|avis|heic|heix|hevc|hevx|mif1|msf1|M4A |M4B )$/.test(bytes.slice(8, 12))) return false;
      return !file.type?.startsWith('audio/') && !/\.(m4a|m4b)$/i.test(file.name);
    }
    if (bytes.startsWith('\x1a\x45\xdf\xa3')) return !file.type?.startsWith('audio/') && !/\.(weba|mka)$/i.test(file.name);
    if (bytes.startsWith('ID3') || bytes.startsWith('fLaC')) return false;
  } catch { /* The server can still inspect the file. */ }
  return videoHint(file);
}

export async function splitMediaBatch(files) {
  const batch = Array.from(files);
  const videos = [];
  const direct = [];
  // Limit simultaneous file reads when a whole photo album is selected.
  const chunkSize = 16;
  for (let start = 0; start < batch.length; start += chunkSize) {
    const chunk = batch.slice(start, start + chunkSize);
    const flags = await Promise.all(chunk.map(needsMusicPicker));
    chunk.forEach((file, i) => (flags[i] ? videos : direct).push(file));
  }
  return { videos, direct };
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

// Items arriving while the folder read was in flight also belong in that snapshot.
export function itemsAfterSnapshot(snapshot, events) {
  if (!events.size) return snapshot;
  return [...events.values()].reverse().concat(snapshot.filter(item => !events.has(item.id)));
}

export function primaryFor(item, job) {
  return job.item_id === item.id || item.job_id === job.id;
}
