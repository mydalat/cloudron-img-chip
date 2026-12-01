import { useCallback, useEffect, useRef, useState } from 'react';
import { preload, request, subscribe } from './api.js';

// Each snapshot belongs to one opened folder. Invalidate in-flight reads when a
// newer event arrives so old queue positions or finished jobs cannot reappear.
export function useLibrary(folderId, toast) {
  const [data, setData] = useState({ folders: [], jobs: [], items: [], status: null });
  const [error, setError] = useState('');
  const syncRef = useRef(null);
  const refresh = useCallback(() => syncRef.current?.(), []);
  const accept = job => setData(prev => prev.jobs.some(j => j.id === job.id) || prev.items.some(it => it.id === job.item_id)
    ? prev : { ...prev, jobs: [job, ...prev.jobs] });

  useEffect(() => {
    const controller = new AbortController();
    const read = path => request(path, 'GET', undefined, controller.signal);
    // A finished job keeps its card until the image's thumbnail is decoded; then both change in one update.
    // The item's own job is the one that names it (item_id) or, before its "done" event, the job of the same folder
    // stamped with the same created_at that is uploading it. Other jobs are left alone.
    const ownJob = item => j => j.item_id === item.id
      || (j.status === 'uploading' && j.folder_id === item.folder_id && j.created_at === item.created_at);
    const swapIn = item => preload(item.thumb_url).then(() => {
      if (controller.signal.aborted) return;
      setData(prev => {
        const isOwn = ownJob(item);
        const jobs = prev.jobs.filter(j => !isOwn(j));
        const known = prev.items.some(it => it.id === item.id);
        const folders = known ? prev.folders : prev.folders.map(f => f.id !== item.folder_id ? f
          : { ...f, item_count: f.item_count + 1, latest_at: !f.latest_at || item.created_at > f.latest_at ? item.created_at : f.latest_at });
        if (prev.folderId !== item.folder_id) return { ...prev, jobs, folders };
        return { ...prev, jobs, folders, items: [item, ...prev.items.filter(it => it.id !== item.id)] };
      });
    });
    let pending = false;
    let version = 0;
    let lastError = '';
    async function sync() {
      version++;
      if (pending) return;
      pending = true;
      let started;
      do {
        started = version;
        try {
          const status = await read('status');
          const [folders, jobs, items] = status.s3_configured
            ? await Promise.all([read('folders'), read('jobs'), folderId ? read('folders/' + encodeURIComponent(folderId) + '/items') : { items: [] }])
            : [{ folders: [] }, { jobs: [] }, { items: [] }];
          if (controller.signal.aborted || started !== version) continue;
          setData(prev => {
            const waiting = prev.folderId === folderId ? prev.jobs.filter(j => j.status === 'done') : [];
            const held = new Set(waiting.map(j => j.item_id));
            for (const it of items.items) if (held.has(it.id)) swapIn(it);
            return {
              ...folders, status, folderId,
              jobs: [...jobs.jobs, ...waiting.filter(j => !jobs.jobs.some(x => x.id === j.id))],
              items: items.items.filter(it => !held.has(it.id)),
            };
          });
          setError('');
          lastError = '';
        } catch (err) {
          if (controller.signal.aborted || started !== version) continue;
          setError(err.message);
          if (lastError !== err.message) toast(err.message, 'dizzy');
          lastError = err.message;
        }
      } while (!controller.signal.aborted && started !== version);
      pending = false;
    }
    const unsubscribe = subscribe({
      connected: sync,
      poll: () => { if (!pending) sync(); },
      job(job) {
        if (job.status === 'done') {
          // In the open folder the card stays (as "done") until its image is ready; the item handler removes it.
          setData(prev => prev.folderId === job.folder_id && !prev.items.some(it => it.id === job.item_id)
            ? { ...prev, jobs: prev.jobs.map(j => j.id === job.id ? job : j) }
            : { ...prev, jobs: prev.jobs.filter(j => j.id !== job.id) });
          return;
        }
        setData(prev => ({ ...prev, jobs: [job, ...prev.jobs.filter(j => j.id !== job.id)] }));
        if (pending) version++;
      },
      // Events carry what changed; a full reload happens only on (re)connect, on the polling fallback and on request.
      item(item) {
        swapIn(item);
      },
      status(status) {
        setData(prev => ({ ...prev, status }));
        if (!status.s3_configured) sync();
      },
    });
    syncRef.current = sync;
    sync();
    return () => { syncRef.current = null; controller.abort(); unsubscribe(); };
  }, [folderId, toast]);

  return { ...data, error, refresh, accept };
}
