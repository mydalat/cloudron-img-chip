import { useCallback, useEffect, useRef, useState } from 'react';
import { itemsAfterSnapshot, jobsAfterSnapshot, primaryFor } from './media.js';
import { preload, request, subscribe } from './api.js';
import { existsText } from './drive-export.js';
import { applyDeleted, applyFolderDeleted, applyRenamed, withLatestName, withoutFolders } from './library-events.js';

// Each snapshot belongs to one opened folder. Invalidate in-flight reads when a
// newer event arrives so old queue positions or finished jobs cannot reappear.
export function useLibrary(folderId, toast) {
  const [data, setData] = useState({ folders: [], jobs: [], items: [], status: null });
  const [error, setError] = useState('');
  const syncRef = useRef(null);
  const finalSyncRef = useRef(null);
  const refresh = useCallback(() => syncRef.current?.(), []);
  // Jobs seen finished. A late upload response (202, status "queued") must not bring one of them back.
  const settledRef = useRef(new Map());
  const settle = job => {
    settledRef.current.set(job.id, job);
    if (settledRef.current.size > 500) settledRef.current.delete(settledRef.current.keys().next().value);
  };
  const accept = job => {
    if (job.status === 'done') { settle(job); finalSyncRef.current?.(); return; }
    setData(prev => settledRef.current.has(job.id) || prev.jobs.some(j => j.id === job.id)
      || prev.items.some(it => it.id === job.item_id) ? prev : { ...prev, jobs: [job, ...prev.jobs] });
  };

  useEffect(() => {
    const controller = new AbortController();
    // Folder counts come from the server: one small request shortly after new images, never a local "+1" that a
    // concurrent snapshot could count twice.
    let foldersTimer;
    const goneFolders = new Set();
    const refreshFolders = () => {
      clearTimeout(foldersTimer);
      foldersTimer = setTimeout(() => read('folders').then(({ folders }) => {
        if (!controller.signal.aborted) setData(prev => ({ ...prev, folders: withoutFolders(folders, goneFolders) }));
      }, () => {}), 300);
    };
    const read = path => request(path, 'GET', undefined, controller.signal);
    // A finished job keeps its card until the image's thumbnail is decoded; then both change in one update.
    // Images deleted or renamed while this folder is open: a thumbnail still decoding must not bring one back, nor
    // insert it under its old name.
    const gone = new Set();
    const names = new Map();
    const swapIn = async found => {
      if (found.folder_id === folderId) await preload(found.thumb_url);
      if (controller.signal.aborted || gone.has(found.id)) return;
      const item = withLatestName(found, names);
      setData(prev => {
        const jobs = prev.jobs.filter(j => !primaryFor(item, j));
        if (prev.folderId !== item.folder_id) return { ...prev, jobs };
        return { ...prev, jobs, items: [item, ...prev.items.filter(it => it.id !== item.id)] };
      });
      refreshFolders();
    };
    // Files found already on Drive (same name and content), announced together a moment after the last one.
    let exists = [];
    let existsTimer;
    const announceExists = name => {
      exists.push(name);
      clearTimeout(existsTimer);
      existsTimer = setTimeout(() => { toast(existsText(exists), 'wink'); exists = []; }, 800);
    };
    let ticks = new Map();
    let receivedItems = new Map();
    let pending = false;
    let version = 0;
    let lastError = '';
    let finalTimer;
    let readAfterPending = false;
    // Several files can finish together. Read once after their done events, even if the item stream fell silent.
    function scheduleFinalSync() {
      clearTimeout(finalTimer);
      finalTimer = setTimeout(() => {
        if (pending) readAfterPending = true;
        else sync();
      }, 600);
    }
    async function sync() {
      version++;
      if (pending) return;
      pending = true;
      let started;
      do {
        readAfterPending = false;
        started = version;
        ticks = new Map();
        receivedItems = new Map();
        try {
          const status = await read('status');
          const [folders, jobs, items] = status.s3_configured
            ? await Promise.all([read('folders'), read('jobs'), folderId ? read('folders/' + encodeURIComponent(folderId) + '/items') : { items: [] }])
            : [{ folders: [] }, { jobs: [] }, { items: [] }];
          if (controller.signal.aborted || started !== version) continue;
          // /jobs excludes finished work. A primary item may be in a different folder or its thumbnail may still be loading.
          setData({
            folders: withoutFolders(folders.folders, goneFolders), status, folderId,
            jobs: jobsAfterSnapshot(jobs.jobs, ticks),
            items: itemsAfterSnapshot(items.items, receivedItems),
          });
          setError('');
          lastError = '';
        } catch (err) {
          if (controller.signal.aborted || started !== version) continue;
          setError(err.message);
          if (lastError !== err.message) toast(err.message, 'dizzy');
          lastError = err.message;
        }
      } while (!controller.signal.aborted && (started !== version || readAfterPending));
      pending = false;
    }
    const unsubscribe = subscribe({
      connected: sync,
      poll: () => { if (!pending) sync(); },
      job(job) {
        if (pending) ticks.set(job.id, job);
        if (job.status === 'done') {
          if (job.kind === 'drive_up' && job.stage === 'drive_exists' && !settledRef.current.has(job.id)) announceExists(job.name);
          settle(job);
          scheduleFinalSync();
          // In the open folder the card stays (as "done") until its image is ready; the item handler removes it.
          setData(prev => prev.folderId === job.folder_id && job.kind !== 'drive_up' && !prev.items.some(it => it.id === job.item_id)
            ? { ...prev, jobs: prev.jobs.map(j => j.id === job.id ? job : j) }
            : { ...prev, jobs: prev.jobs.filter(j => j.id !== job.id) });
          return;
        }
        setData(prev => {
          const seen = prev.jobs.find(j => j.id === job.id);
          if (seen && (seen.revision ?? 0) > (job.revision ?? 0)) return prev;
          return { ...prev, jobs: [job, ...prev.jobs.filter(j => j.id !== job.id)] };
        });
      },
      job_deleted({ id }) {
        setData(prev => ({ ...prev, jobs: prev.jobs.filter(job => job.id !== id) }));
        if (pending) version++;
      },
      item(item) {
        if (pending && item.folder_id === folderId) receivedItems.set(item.id, item);
        swapIn(item);
      },
      // Another tab (or person) renamed or deleted images, or created a folder. A full read already in flight may
      // carry the old state, so it is read again.
      items_renamed(event) {
        for (const it of event.items) names.set(it.id, it.name);
        setData(prev => applyRenamed(prev, event));
        if (pending) version++;
      },
      items_deleted(event) {
        for (const id of event.ids) gone.add(id);
        setData(prev => applyDeleted(prev, event));
        if (pending) version++;
        refreshFolders();
      },
      folder() {
        refreshFolders();
      },
      folder_deleted(event) {
        goneFolders.add(event.id);
        clearTimeout(foldersTimer);
        setData(prev => applyFolderDeleted(prev, event));
        if (pending) version++;
      },
      status(status) {
        setData(prev => ({ ...prev, status }));
        if (!status.s3_configured) sync();
      },
    });
    syncRef.current = sync;
    finalSyncRef.current = scheduleFinalSync;
    sync();
    return () => {
      syncRef.current = null; finalSyncRef.current = null;
      clearTimeout(finalTimer); clearTimeout(foldersTimer); controller.abort(); unsubscribe();
    };
  }, [folderId, toast]);

  return { ...data, error, refresh, accept, settled: [...settledRef.current.values()] };
}
