import { useCallback, useEffect, useRef, useState } from 'react';
import { request, subscribe } from './api.js';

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
          setData({ ...folders, ...jobs, ...items, status, folderId });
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
          setData(prev => ({ ...prev, jobs: prev.jobs.filter(j => j.id !== job.id) }));
          sync();
          return;
        }
        setData(prev => ({ ...prev, jobs: [job, ...prev.jobs.filter(j => j.id !== job.id)] }));
        if (pending) version++;
      },
      item(item) {
        setData(prev => {
          if (prev.folderId !== item.folder_id) return prev;
          return { ...prev, items: [item, ...prev.items.filter(it => it.id !== item.id)] };
        });
        sync();
      },
      status(status) {
        setData(prev => ({ ...prev, status }));
        sync();
      },
    });
    syncRef.current = sync;
    sync();
    return () => { syncRef.current = null; controller.abort(); unsubscribe(); };
  }, [folderId, toast]);

  return { ...data, error, refresh, accept };
}
