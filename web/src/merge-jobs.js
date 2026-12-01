// Local upload cards and server jobs, merged without a frame that shows the same image twice.
//
// The server announces a job (SSE) as soon as its upload is stored, which can be before the browser's request for it
// returns. Until then the local card is still "uploading". A server job claims the local card of the same folder,
// file name and size; the merged entry keeps the local card's time as its sort key, so the card stays in place.
// Once the request returns, `placed` (server job id -> local time) keeps that sort key.
// A small image can even finish before its request returns: `settled` (jobs already done) still claim their local
// card, without being shown, so the card does not come back as "uploading".
// A job whose upload request already returned has no local card any more: it never claims one, so it cannot take the
// card of a new upload of the same file.

export function mergeJobs(localJobs, serverJobs, placed = new Map(), settled = [], returned = new Set()) {
  const claimed = new Set();
  const claims = new Map(); // server job id -> the claimed local card's time (callers record it in `placed`)
  const claim = job => {
    if (returned.has(job.id)) return undefined;
    // The upload id sent with the file identifies its card exactly; folder, name and size stand in for servers without it.
    const local = job.client_upload_id
      ? localJobs.find(l => !claimed.has(l.id) && l.client_upload_id === job.client_upload_id)
      : localJobs.find(l => !claimed.has(l.id) && l.status === 'uploading'
        && l.folder_id === job.folder_id && l.name === job.name && l.size === job.size);
    if (local) { claimed.add(local.id); claims.set(job.id, local.created_at); }
    return local;
  };
  const shown = new Set(serverJobs.map(j => j.id));
  for (const job of settled) if (!shown.has(job.id)) claim(job);
  // Claiming never depends on `placed`: a job keeps hiding its local card for as long as that card exists.
  const server = serverJobs.map(job => {
    const local = claim(job);
    const key = placed.get(job.id) ?? local?.created_at;
    return key ? { ...job, sort_key: key } : job;
  });
  const merged = [...localJobs.filter(l => !claimed.has(l.id)), ...server];
  merged.claims = claims;
  return merged;
}

export const sortKeyOf = (x, placed) => x.sort_key ?? placed.get(x.id) ?? x.created_at;
