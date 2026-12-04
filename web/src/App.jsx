import { useCallback, useEffect, useLayoutEffect, useReducer, useRef, useState, useSyncExternalStore } from 'react';
import { createPortal } from 'react-dom';
import { ready, request, upload } from './api.js';
import { mediaAccept, mediaInfo, progressPercent, splitMediaBatch } from './media.js';
import { MusicForm } from './music-form.jsx';
import { DriveForm } from './drive-form.jsx';
import { DriveExportForm } from './drive-export-form.jsx';
import { exportBody, exportKinds, folderKinds } from './drive-export.js';
import { Segmented } from './segmented.jsx';
import { MediaPlayer } from './media-player.jsx';
import { mergeJobs, sortKeyOf } from './merge-jobs.js';
import { liveTabs, openTab } from './tab.js';
import { BEAT_MS, beat, byFolder, forget, IDS_PER_REQUEST, idsToCheck, tidy, tidyList, newUploadId, record, reconcile, saveNotes, saveSending, takeOver, withoutDuplicates } from './unsent.js';
import { addHost, getHosts, subscribeHosts } from './toast-hosts.js';
import { useLibrary } from './use-library.js';
import { CLEANUP_RANGES, cleanupIds, cleanupText, cleanupChooseLabel } from './folder-cleanup.js';
import { downloadName, zipErrorMessage, ZIP_MAX_ITEMS } from './download-name.js';
import { confirmText, FOLDERS_PER_REQUEST, idleSelection, resultText, selectionReducer, settleText, stillThere } from './folder-delete.js';

const MAX_UPLOADS = 3;
const BATCH = 500; // ids per rename/delete request (server limit)
const FACES = ['happy', 'sleepy', 'surprised', 'wink', 'dizzy', 'excited', 'curious', 'love'];
const art = (n) => `./art/${n}.webp`;
// Gương mặt chọn theo tên, tránh trùng với các thư mục đang có khi còn mặt chưa dùng.
function faceFor(name, used = []) {
  let h = 0;
  for (const ch of name) h = (h * 31 + ch.codePointAt(0)) >>> 0;
  for (let k = 0; k < FACES.length; k++) {
    const f = FACES[(h + k) % FACES.length];
    if (!used.includes(f) || used.length >= FACES.length) return f;
  }
  return FACES[h % FACES.length];
}
// Lớp nổi (thanh hàng loạt, modal, lớp kéo thả) phải nằm ngoài khung có backdrop-filter, nếu không fixed bị bám theo khung.
const toBody = (node) => createPortal(node, document.body);
// Strictly increasing local timestamps: files chosen together get distinct, ordered sort keys.
let lastStamp = 0;
const stamp = () => new Date((lastStamp = Math.max(Date.now(), lastStamp + 1))).toISOString();
const uid = () => Math.random().toString(36).slice(2, 10);
// Open a download link the way a tap on it would (the server sends it as an attachment, so the page stays).
function follow(href, name) {
  const a = document.createElement('a');
  a.href = href;
  if (name) a.download = name;
  document.body.appendChild(a); a.click(); a.remove();
}
// Downloads a same-origin file in a hidden frame, so an error answer never replaces the app (and its selection). A file
// leaves the frame blank; an error page fills it, and its JSON message goes to onError. A download fires no load event, so
// the frame goes after FRAME_MS: the server sends its headers once the first image is read, and from then on the browser
// keeps the download without the frame.
const FRAME_MS = 60_000;
function fetchInFrame(href, onError) {
  const frame = document.createElement('iframe');
  frame.hidden = true;
  frame.tabIndex = -1;
  frame.setAttribute('aria-hidden', 'true');
  frame.addEventListener('load', () => {
    let page = null;
    try { page = frame.contentDocument; } catch { /* not readable: not our error page */ }
    if (!page || page.URL === 'about:blank') return;
    const text = page.body?.textContent ?? '';
    frame.remove();
    onError(zipErrorMessage(text));
  });
  frame.src = href;
  document.body.appendChild(frame);
  setTimeout(() => frame.remove(), FRAME_MS);
}
function fmtBytes(n) {
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(0) + ' KB';
  return (n / 1024 / 1024).toFixed(1) + ' MB';
}
// The API keeps the library's labels; the card says what was removed in Vietnamese. Brand names stay as they are.
function signalLabel(signal) {
  const visible = signal.match(/^(.+?) visible watermark\b/i);
  return visible ? `Đã gỡ watermark ${visible[1]}` : `Đã gỡ ${signal}`;
}
function ago(t) {
  const s = Math.round((Date.now() - Date.parse(t)) / 1000);
  if (s < 60) return 'vừa xong';
  if (s < 3600) return Math.round(s / 60) + ' phút trước';
  if (s < 86400) return Math.round(s / 3600) + ' giờ trước';
  return Math.round(s / 86400) + ' ngày trước';
}

export default function App() {
  const [tab, setTab] = useState('folders');
  const [openId, setOpenId] = useState(null);
  const [localJobs, setLocalJobs] = useState([]);
  const [musicDialogs, setMusicDialogs] = useState([]);
  const dialog = musicDialogs[0];
  const currentDialog = useRef(dialog);
  currentDialog.current = dialog;
  const closeMusic = () => setMusicDialogs(prev => prev.filter(entry => entry.key !== dialog?.key));
  const [driveFolder, setDriveFolder] = useState(null);
  // «Lên Drive»: { items: ids, folderIds: ids, count, kinds } of the files going up, while its dialog is open.
  const [driveExport, setDriveExport] = useState(null);
  const [toasts, setToasts] = useState([]);
  const toast = useCallback((text, face = 'happy') => {
    const id = uid();
    setToasts((ts) => [...ts.slice(-2), { id, text, face }]);
    // 4 s on screen (as Sonner): long enough to read a sentence, and to be seen by a slower tester.
    setTimeout(() => setToasts((ts) => ts.map((t) => (t.id === id ? { ...t, leaving: true } : t))), 4000);
    setTimeout(() => setToasts((ts) => ts.filter((t) => t.id !== id)), 4200);
  }, []);

  const library = useLibrary(openId, toast);
  const { folders, status, refresh } = library;
  // The server stamps a job when the upload completes, so two files dropped together can arrive out of order.
  // Each server job keeps the time its local card was created (by job id), and passes it to its item (item_id).
  const placed = useRef(new Map());
  const returned = useRef(new Set()); // server jobs whose upload request came back: they no longer stand for a local card
  const sortKey = useCallback(x => sortKeyOf(x, placed.current), []);
  // Queue positions follow the server's arrival order (seq), which never ties.
  const queuedOrder = library.jobs.filter(j => j.status === 'queued').sort((a, b) => a.seq - b.seq).map(j => j.id);
  const merged = mergeJobs(localJobs, library.jobs.map(j => j.status === 'queued'
    ? { ...j, position: queuedOrder.indexOf(j.id) + 1 } : j), placed.current, library.settled, returned.current);
  // A claimed card's time becomes the job's sort key at once, and passes to its image when the job names it.
  for (const [id, key] of merged.claims) placed.current.set(id, key);
  for (const j of [...library.jobs, ...library.settled]) if (j.item_id && placed.current.has(j.id)) placed.current.set(j.item_id, placed.current.get(j.id));
  const jobs = merged.sort((a, b) => sortKey(b).localeCompare(sortKey(a)));

  // Leaving the page while files are still travelling would lose them: let the browser ask first.
  const sending = localJobs.some(j => j.status === 'uploading' || j.status === 'queued');
  // The files not yet sent are recorded continuously (names and folder only), so a closed tab can offer them again.
  // Recorded only when a file changes state (not on every progress tick); a heartbeat marks this tab as open.
  const [tabId, setTabId] = useState(null);
  const locks = typeof navigator !== 'undefined' ? navigator.locks : undefined;
  const sendingRecord = JSON.stringify(record(localJobs, folders, ''));
  useEffect(() => {
    if (!tabId) return;
    const now = new Date().toISOString();
    saveSending(localStorage, tabId, JSON.parse(sendingRecord).map(e => ({ ...e, since: e.since || now })));
  }, [tabId, sendingRecord]);
  // Files left from the last visit: this tab before a reload, and tabs that have closed. With Web Locks a closed tab
  // is known at once; while this tab is open, closed tabs are picked up on focus and every few seconds (a tab must be
  // seen closed twice, 2.5 s apart, so one that is only reloading is not taken over). Without Web Locks a heartbeat decides.
  const [notes, setNotes] = useState([]);
  const changeNotes = fn => setNotes(prev => { const next = fn(prev); if (tabId) saveNotes(localStorage, tabId, next); return next; });
  useEffect(() => {
    let alive = true;
    let timer;
    let stopLooking = () => {};
    const goneSince = new Map();
    (async () => {
      const id = await openTab(sessionStorage, locks, newUploadId);
      if (!alive) return;
      setTabId(id);
      setNotes(takeOver(localStorage, id, await liveTabs(locks)));
      if (!locks) { timer = setInterval(() => beat(localStorage, id), BEAT_MS); return; }
      const look = async () => {
        const live = await liveTabs(locks);
        const now = Date.now();
        const owners = Object.keys(localStorage).filter(k => /^img\.(sending|unsent)\./.test(k)).map(k => k.slice(k.indexOf('.', 4) + 1));
        const settled = new Set(live);
        for (const owner of owners) {
          if (live.has(owner) || owner === id) { goneSince.delete(owner); continue; }
          if (!goneSince.has(owner)) goneSince.set(owner, now);
          if (now - goneSince.get(owner) < 2500) settled.add(owner); // not yet: it may only be reloading
        }
        if (!alive || owners.every(o => settled.has(o) || o === id)) return;
        const taken = takeOver(localStorage, id, settled, now, { ownSending: false });
        setNotes(taken);
      };
      timer = setInterval(look, 3000);
      window.addEventListener('focus', look);
      document.addEventListener('visibilitychange', look);
      stopLooking = () => { window.removeEventListener('focus', look); document.removeEventListener('visibilitychange', look); };
    })();
    return () => { alive = false; clearInterval(timer); stopLooking(); };
  }, []); // eslint-disable-line react-hooks/exhaustive-deps
  const unsent = notes.filter(e => e.state === 'waiting');
  const maybe = notes.filter(e => e.state === 'maybe');
  useEffect(() => {
    if (!sending) return;
    const ask = e => { e.preventDefault(); e.returnValue = ''; };
    window.addEventListener('beforeunload', ask);
    return () => window.removeEventListener('beforeunload', ask);
  }, [sending]);
  const booting = library.folderId === undefined;
  const openFolder = folders.find(f => f.id === openId);
  const report = error => {
    toast(error.message, 'dizzy');
    if (error.code === 's3_not_configured') refresh();
  };

  async function createFolder(name) {
    try {
      const folder = await request('folders', 'POST', { name });
      refresh();
      toast(`Đã tạo thư mục «${folder.name}»`, folder.face);
    } catch (error) { report(error); }
  }

  // An open folder that disappears from the list (deleted here, in another tab or by another person) closes. Only a
  // deletion made elsewhere is announced: this tab's own one has its own notice.
  const deletingFolders = useRef(new Set());
  // Folders this tab is deleting, shown as such until the answer comes (cards dimmed, not openable nor selectable).
  const [deletingIds, setDeletingIds] = useState(() => new Set());
  useEffect(() => {
    if (booting || !openId || folders.some(f => f.id === openId)) return;
    setOpenId(null);
    if (!deletingFolders.current.has(openId)) toast('Thư mục này vừa bị xoá ở nơi khác', 'dizzy');
  }, [booting, openId, folders, toast]);

  // Deletes under way here. The server's events often remove the folders before it answers: once all of a delete's
  // folders have left the list it is announced at once, and the answer only adds what was left undone.
  const runs = useRef(new Set());
  useEffect(() => {
    if (booting) return;
    const present = new Set(folders.map(f => f.id));
    for (const run of runs.current) {
      if (run.announced || stillThere(run.ids, present)) continue;
      run.announced = true;
      const { text, face } = resultText({ deleted: run.ids, skipped: [], failed: [] }, id => run.names.get(id));
      toast(text, face);
    }
  }, [booting, folders, toast]);

  // Folders with every image in them. The server skips a folder with work in progress and keeps images S3 refused.
  async function deleteFolders(ids) {
    const names = new Map(folders.map(f => [f.id, f.name]));
    const run = { ids, names, announced: false };
    runs.current.add(run);
    for (const id of ids) deletingFolders.current.add(id);
    setDeletingIds(prev => new Set([...prev, ...ids]));
    const result = { deleted: [], skipped: [], failed: [] };
    try {
      for (let i = 0; i < ids.length; i += FOLDERS_PER_REQUEST) {
        const r = await request('folders/delete', 'POST', { ids: ids.slice(i, i + FOLDERS_PER_REQUEST) });
        for (const k of Object.keys(result)) result[k].push(...r[k]);
      }
      if (result.deleted.includes(openId)) setOpenId(null);
      const notice = settleText(result, run.announced, id => names.get(id));
      run.announced = true;
      if (notice) toast(notice.text, notice.face);
    } catch (error) { report(error); }
    runs.current.delete(run);
    await refresh();
    for (const id of ids) deletingFolders.current.delete(id);
    setDeletingIds(prev => new Set([...prev].filter(id => !ids.includes(id))));
    return result;
  }

  // A folder gone from the list: the files still waiting in this tab for it are not sent, and its cards leave the queue.
  const knownFolders = useRef(null);
  useEffect(() => {
    if (booting || status?.s3_configured === false) return;
    const now = new Set(folders.map(f => f.id));
    const gone = knownFolders.current ? [...knownFolders.current].filter(id => !now.has(id)) : [];
    knownFolders.current = now;
    if (!gone.length) return;
    const lost = new Set(gone);
    const before = waiting.current.length;
    waiting.current = waiting.current.filter(task => !lost.has(task.folderId));
    const dropped = before - waiting.current.length;
    setLocalJobs(js => js.filter(j => !lost.has(j.folder_id) || j.status === 'uploading'));
    if (dropped) toast(`${dropped} tệp chưa gửi vì thư mục đã bị xoá`, 'dizzy');
  }, [booting, folders, status?.s3_configured, toast]);

  const forgetLocal = id => setLocalJobs(js => js.filter(j => j.id !== id));
  async function clearError(job) {
    if (job.local) forgetLocal(job.id);
    else {
      await request('jobs/' + encodeURIComponent(job.id), 'DELETE');
      refresh();
    }
  }

  // At most MAX_UPLOADS files travel at once; the rest wait here, so choosing hundreds of images cannot fill the server's scratch disk.
  const waiting = useRef([]);
  const active = useRef(0);
  const pump = () => {
    while (active.current < MAX_UPLOADS && waiting.current.length) {
      const task = waiting.current.shift();
      active.current++;
      task().finally(() => { active.current--; pump(); });
    }
  };

  function askMusic(folderId, files, failedJob) {
    setMusicDialogs(prev => {
      const existing = prev.find(entry => entry.mode === 'video' && !entry.drive && entry.folderId === folderId && entry.failedJob === failedJob);
      if (existing) return prev.map(entry => entry === existing ? { ...entry, files: [...entry.files, ...files] } : entry);
      return [...prev, { key: uid(), mode: 'video', folderId, files, failedJob }];
    });
  }

  async function chooseFiles(folderId, files, failedJob) {
    const { direct, videos } = await splitMediaBatch(files);
    if (videos.length) askMusic(folderId, videos, failedJob);
    if (direct.length) enqueue(folderId, direct, failedJob);
  }

  async function useMusic(choice, settings) {
    const latest = currentDialog.current;
    if (!latest || latest.key !== dialog.key) return;
    if (dialog.mode === 'retry') {
      const job = await request('jobs/' + encodeURIComponent(dialog.failedJob.id) + '/retry', 'POST', choice);
      library.accept(job);
    } else if (latest.drive) {
      await importDrive(latest.folderId, latest.drive, { ...choice, ...settings });
    } else if (dialog.mode === 'video') {
      enqueue(latest.folderId, latest.files, latest.failedJob, { ...choice, ...settings });
    } else toast('Đã nhận yêu cầu nhập nhạc');
    closeMusic();
    refresh();
  }

  // Google Drive: the server downloads each chosen file and queues it as if it had been uploaded here.
  async function importDrive(folderId, choice, fields = {}) {
    const { jobs, skipped } = await request('folders/' + encodeURIComponent(folderId) + '/drive/import', 'POST',
      { source: choice.source, url: choice.url, file_ids: choice.file_ids, ...fields });
    for (const job of jobs) library.accept(job);
    toast('Đã nhận ' + jobs.length + ' tệp từ Google Drive' + (skipped.length ? ', bỏ qua ' + skipped.length + ' tệp không hỗ trợ' : ''));
    refresh();
  }

  async function chooseDrive(choice) {
    const folderId = driveFolder;
    if (choice.videos) {
      setDriveFolder(null);
      setMusicDialogs(prev => [...prev, { key: uid(), mode: 'video', folderId, drive: choice, count: choice.videos }]);
      return;
    }
    await importDrive(folderId, choice);
    setDriveFolder(null);
  }

  function enqueue(folderId, files, failedJob, fields = {}) {
    if (!status?.s3_configured) {
      toast(status ? 'Chưa cấu hình S3, chưa nhận tệp được' : 'Ứng dụng đang khởi động, thử lại sau giây lát', 'sleepy');
      return;
    }
    // A mislabeled video may exceed the image limit. Only the server knows the actual type.
    const limitMb = Math.max(status.max_upload_mb || 0, status.max_video_mb || 0, status.max_audio_mb || 0);
    const fits = Array.from(files).filter(file => {
      if (!limitMb || file.size <= limitMb * 1024 * 1024) return true;
      toast(`Tệp «${file.name}» vượt ${limitMb} MB, không gửi được`, 'dizzy');
      return false;
    });
    for (const file of fits) {
      const id = uid();
      const patch = change => setLocalJobs(js => js.map(j => j.id === id ? { ...j, ...change } : j));
      const created = stamp();
      const clientId = newUploadId(); // sent with the file: the server keeps it on the job, so this upload can be found again
      setLocalJobs(js => [...js, { id, local: true, client_upload_id: clientId, folder_id: folderId, name: file.name,
        size: file.size, status: 'queued', progress: 0, created_at: created }]);
      const task = () => (patch({ status: 'uploading', started_at: new Date().toISOString() }), upload(folderId, file, progress => patch({ progress }), limitMb && limitMb * 1024 * 1024, clientId, fields)).then(async job => {
        placed.current.set(job.id, created);
        returned.current.add(job.id);
        changeNotes(prev => tidyList(forget(prev, folderId, file.name)));
        library.accept(job);
        forgetLocal(id);
        refresh();
        if (failedJob) await clearError(failedJob).catch(report);
      }).catch(error => {
        patch({ status: 'error', error: error.message });
        report(error);
      });
      task.folderId = folderId;
      waiting.current.push(task);
    }
    pump();
  }

  // Check the files left "sending" against the server: those that arrived are dropped, the rest are unsent, and if the
  // server cannot be asked they are "maybe sent".
  // Ask the server which of the recorded uploads it has (by upload id, any status). Sending and "maybe" files are
  // checked every time new ones are taken over.
  const checked = useRef(new Set());
  const [recheck, setRecheck] = useState(0);
  const knownIds = async ids => {
    const found = new Set();
    for (let i = 0; i < ids.length; i += IDS_PER_REQUEST) {
      const { jobs } = await request('jobs?client_upload_id=' + ids.slice(i, i + IDS_PER_REQUEST).map(encodeURIComponent).join(','));
      for (const j of jobs) found.add(j.client_upload_id);
    }
    return found;
  };
  useEffect(() => {
    const ids = idsToCheck(notes).filter(id => !checked.current.has(id));
    const legacy = notes.some(e => e.state === 'sending' && !e.id);
    if (booting || (!ids.length && !legacy)) return;
    for (const id of ids) checked.current.add(id);
    const asked = new Set(ids); // only these are judged by the answer
    (async () => {
      let found = null;
      try { if (status?.s3_configured) found = await knownIds(ids); } catch { found = null; }
      if (!found && ids.length) {
        // No answer: these stay "maybe" and are asked again a little later.
        setTimeout(() => { for (const id of ids) checked.current.delete(id); setRecheck(n => n + 1); }, 15000);
      }
      changeNotes(prev => tidy(reconcile(prev, found, folders.map(f => f.id), asked)));
    })();
  }, [booting, notes, status, folders, recheck]); // eslint-disable-line react-hooks/exhaustive-deps

  // Picking files again from the notice skips those already in the folder since the visit that was left.
  async function pickAgain(group, files) {
    let found;
    // Every recorded file of the folder counts, the arrived ones included: picking the whole selection again skips them.
    const entries = notes.filter(e => e.folder_id === group.folder_id);
    try { found = await knownIds(idsToCheck(entries)); } catch (error) { report(error); return; }
    const { send, skipped } = withoutDuplicates(Array.from(files), entries, found);
    if (skipped.length) {
      toast(`Bỏ qua ${skipped.length} tệp đã có trong thư mục`, 'wink');
      changeNotes(prev => tidyList(skipped.reduce((list, f) => forget(list, group.folder_id, f.name), prev)));
    }
    if (send.length) {
      chooseFiles(group.folder_id, send);
      // Show where the images go, with their progress.
      setTab('folders');
      setOpenId(group.folder_id);
    }
  }

  // Up to a Shared Drive: each file becomes a job of the queue (beside processing); the dialog closes once they are in.
  async function sendToDrive(place) {
    const { items = [], folderIds = [] } = driveExport;
    const { jobs: queued } = await request('drive/exports', 'POST', exportBody({ place, items, folderIds }));
    for (const job of queued) library.accept(job);
    setDriveExport(null);
    toast('Đã nhận ' + queued.length + ' tệp lên Drive');
    refresh();
  }
  const canExport = Boolean(status?.gdrive_sa_enabled && status?.s3_configured);
  const exportFiles = canExport ? items => setDriveExport({ items: items.map(it => it.id), count: items.length, kinds: exportKinds(items) }) : null;
  const exportFolders = canExport ? chosen => setDriveExport({ folderIds: chosen.map(f => f.id),
    count: chosen.reduce((n, f) => n + (f.item_count || 0), 0), kinds: folderKinds(chosen) }) : null;

  const retry = (job, files) => {
    if (job.kind === 'drive_up') {
      request('jobs/' + encodeURIComponent(job.id) + '/retry', 'POST', {}).then(library.accept, report);
      return;
    }
    if (files) chooseFiles(job.folder_id, files, job);
    else setMusicDialogs(prev => [...prev, { key: uid(), mode: 'retry', folderId: job.folder_id, failedJob: job }]);
  };
  const dismiss = job => clearError(job).catch(report);

  return (
    <div className="stage">
      <div className="shell">
        <header className="top">
          <button className="brand press" onClick={() => { setOpenId(null); setTab('folders'); }} aria-label="Về trang chính">
            <img src={art('f-happy')} alt="" width="36" height="36" />
            <span>img<b>.chip</b></span>
          </button>
          <Segmented label="Màn chính" value={tab} onChange={(v) => { setTab(v); if (v === 'queue') setOpenId(null); }}
            options={[{ value: 'folders', label: 'Thư mục' }, { value: 'queue', label: 'Hàng chờ', badge: jobs.length }]} />
        </header>

        <main className="body">
          {(unsent.length > 0 || maybe.length > 0) && <UnsentNotice unsent={unsent} maybe={maybe} folders={folders} musicFolderId={status?.music_folder_id} loaded={!booting}
            onPick={pickAgain} onDismiss={() => changeNotes(() => [])} />}
          <div className="view" key={tab === 'queue' ? 'queue' : openId || 'root'}>
          {status?.s3_configured === false ? (
            <Empty face="sleepy" title="Chưa cấu hình S3" text="Quản trị viên cần điền endpoint và bucket trong cấu hình ứng dụng, đặt khoá S3 bằng cloudron env set rồi khởi động lại ứng dụng." />
          ) : library.error ? (
            <div><Empty face="dizzy" title="Chưa tải được dữ liệu" text={library.error} /><button className="btn press" onClick={refresh}>Tải lại</button></div>
          ) : tab === 'queue' ? (
            <QueueView jobs={jobs} folders={folders} musicFolderId={status?.music_folder_id} onRetry={retry} onClear={dismiss} />
          ) : openFolder ? (
            <FolderView key={openFolder.id} folder={{ ...openFolder, items: library.folderId === openId ? library.items : [] }}
              loading={library.folderId !== openId} sortKey={sortKey} onRetry={retry} onClear={dismiss} onExport={exportFiles}
              jobs={jobs.filter(j => j.folder_id === openId && j.kind !== 'drive_up')}
              onBack={() => setOpenId(null)} onUpload={files => chooseFiles(openId, files)}
              onDrive={(status?.gdrive_enabled || status?.gdrive_sa_enabled) && status?.s3_configured ? () => setDriveFolder(openId) : null}
              isMusic={openId === status?.music_folder_id} onLink={openId === status?.music_folder_id && status?.ytdlp_enabled
                ? () => setMusicDialogs(prev => [...prev, { key: uid(), mode: 'link', folderId: openId }]) : null} refresh={refresh} toast={toast}
              onDeleteFolder={() => deleteFolders([openFolder.id])} folderDeleting={deletingIds.has(openFolder.id)} />
          ) : (
            <FoldersView booting={booting} folders={folders} jobs={jobs} onOpen={setOpenId} onCreate={createFolder} usedFaces={folders.map((f) => f.face)}
              onDelete={deleteFolders} deleting={deletingIds} onExport={exportFolders} />
          )}
          </div>
        </main>
        <footer className="credit">Made with <span role="img" aria-label="love">♥</span> by chip.vn</footer>
      </div>
      {dialog && toBody(<Overlay key={dialog.key} className="music-overlay" label={dialog.mode === 'link' ? 'Thêm nhạc từ link' : 'Chọn nhạc'} onCancel={closeMusic}>
        <MusicForm mode={dialog.mode} count={dialog.files?.length ?? dialog.count} status={status || {}} onAccept={library.accept}
          folderName={folders.find(f => f.id === status?.music_folder_id)?.name || status?.music_folder_name || 'music'}
          destinationName={folders.find(f => f.id === dialog.folderId)?.name} onComplete={useMusic} onCancel={closeMusic} />
      </Overlay>)}
      {driveFolder && !dialog && toBody(<Overlay key={'drive-' + driveFolder} className="music-overlay" label="Tải từ Google Drive" onCancel={() => setDriveFolder(null)}>
        <DriveForm linkEnabled={!!status?.gdrive_enabled} sharedEnabled={!!status?.gdrive_sa_enabled} folderId={driveFolder} folderName={folders.find(f => f.id === driveFolder)?.name || ''} onChoose={chooseDrive} onCancel={() => setDriveFolder(null)} />
      </Overlay>)}
      {driveExport && !dialog && toBody(<Overlay key="drive-export" className="music-overlay" label="Đưa lên Google Drive" onCancel={() => setDriveExport(null)}>
        <DriveExportForm count={driveExport.count} kinds={driveExport.kinds} folders={Boolean(driveExport.folderIds?.length)} max={status?.gdrive_max_files || Infinity}
          hasDefaults={Boolean(status?.gdrive_upload_default_image || status?.gdrive_upload_default_video)}
          onSend={sendToDrive} onCancel={() => setDriveExport(null)} />
      </Overlay>)}
      <Toasts toasts={toasts} />
    </div>
  );
}

function UnsentNotice({ unsent, maybe, folders, musicFolderId, loaded, onPick, onDismiss }) {
  const exists = id => !loaded || folders.some(f => f.id === id); // hide the button only once the folder is known to be gone
  // Every name is listed (the list scrolls when long), so none is lost from view.
  const list = g => `«${g.folder_name || 'Thư mục'}» (${g.names.length} tệp): ${g.names.join(', ')}`;
  // Each list says which group it belongs to, so the two regions of one folder have distinct names (and keys).
  const groupRow = (kind, label) => g => (
    <div key={kind + g.folder_id} className="unsent-group">
      <span className="tmeta unsent-names" tabIndex={0} role="region" aria-label={`${label} trong «${g.folder_name || 'Thư mục'}»`}>{list(g)}</span>
      {exists(g.folder_id) && <label className="btn primary press retry-file">Tải lại tệp<input type="file" accept={mediaAccept(g.folder_id === musicFolderId)} multiple
        aria-label={`Tải lại ${label.toLowerCase()} vào «${g.folder_name}»`} onChange={e => { onPick(g, Array.from(e.target.files)); e.target.value = ''; }} /></label>}
    </div>
  );
  const groups = byFolder(unsent);
  const doubtful = byFolder(maybe);
  return (
    <section className="unsent" aria-label="Tệp chưa gửi">
      <img src={art('f-curious')} alt="" width="56" height="56" />
      <div className="unsent-main">
        {groups.length > 0 && <strong>{unsent.length} tệp chưa gửi khi bạn rời trang</strong>}
        {groups.map(groupRow('unsent', 'Tệp chưa gửi'))}
        {doubtful.length > 0 && <strong>{maybe.length} tệp có thể đã gửi, kiểm thư mục trước khi tải lại</strong>}
        {doubtful.map(groupRow('maybe', 'Tệp có thể đã gửi'))}
      </div>
      <button className="btn press" onClick={onDismiss}>Bỏ qua</button>
    </section>
  );
}

// "Select all" with its third state: some, not all, chosen.
function CheckAll({ total, chosen, onChange, disabled }) {
  const box = useRef(null);
  useEffect(() => { if (box.current) box.current.indeterminate = chosen > 0 && chosen < total; }, [chosen, total]);
  return (
    <label className="check-all"><span className="check"><input ref={box} type="checkbox" checked={chosen === total && chosen > 0} disabled={disabled}
      onChange={(e) => onChange(e.target.checked)} /><span /></span>Chọn tất cả</label>
  );
}

function FoldersView({ booting, folders, jobs, onOpen, onCreate, usedFaces, onDelete, deleting, onExport }) {
  const [creating, setCreating] = useState(false);
  // Choosing folders to delete: the same pattern as choosing images (ticks on cards, select all, the bar at the bottom).
  // While a delete runs the choice is frozen (selectionReducer), and selection mode ends with the answer.
  const [{ selecting, sel, deleting: removing }, select] = useReducer(selectionReducer, idleSelection);
  const [confirm, setConfirm] = useState(false);
  const [cleaning, setCleaning] = useState(false);
  // Folders deleted elsewhere leave the selection (not during this tab's own delete: its choice stays as it was).
  useEffect(() => { select({ type: 'keep', ids: new Set(folders.map(f => f.id)) }); }, [folders]);
  const chosen = folders.filter(f => sel.has(f.id));
  const selectable = folders.filter(f => !deleting.has(f.id));
  const working = removing !== null;
  // While deleting, the bar counts the folders still in the list; once none is left the selection ends with the next event.
  const left = working ? stillThere(removing, new Set(folders.map(f => f.id))) : 0;
  // Everything chosen was deleted elsewhere while the dialog was open: nothing left to confirm.
  useEffect(() => { if (confirm && !chosen.length) setConfirm(false); }, [confirm, chosen.length]);
  const barShown = selecting && (working ? left > 0 : sel.size > 0);
  return (
    <section>
      <div className="section-head">
        <div>
          <h1>Thư mục</h1>
          <p className="muted">{booting ? 'Đang tải…' : `${folders.length} thư mục`}</p>
        </div>
        <div className="tools">
          {folders.length > 0 && (
            <button className={'btn press' + (selecting ? ' active' : '')} onClick={() => select({ type: selecting ? 'exit' : 'start' })} disabled={working}>{selecting ? 'Xong' : 'Chọn'}</button>
          )}
          {folders.length > 0 && (
            <button className="btn press" onClick={() => setCleaning(true)} disabled={working || booting}>Dọn</button>
          )}
          <button className="btn primary press" onClick={() => setCreating(true)} disabled={booting || selecting}>
            <PlusIcon /> Thư mục mới
          </button>
        </div>
      </div>
      {selecting && (
        <div className="select-row">
          <CheckAll total={working ? sel.size : selectable.length} chosen={sel.size} disabled={working}
            onChange={(all) => select({ type: 'all', ids: all ? selectable.map((f) => f.id) : [] })} />
          <span className="muted">{sel.size} / {working ? sel.size : selectable.length} thư mục</span>
        </div>
      )}
      <div className="folder-grid">
        {creating && <NewFolderCard used={usedFaces} onDone={(name) => { setCreating(false); if (name) onCreate(name); }} />}
        {booting
          ? Array.from({ length: 3 }, (_, i) => <div key={i} className="folder-card skel" style={{ '--i': i }}><div className="skel-tile shimmer" /><div className="skel-line shimmer" /><div className="skel-line short shimmer" /></div>)
          : folders.map((f, i) => {
              const going = deleting.has(f.id);
              const busy = going || jobs.some((j) => j.folder_id === f.id && j.kind !== 'drive_up' && ['queued', 'uploading', 'processing'].includes(j.status));
              return (
                <button key={f.id} className={'folder-card press enter' + (sel.has(f.id) ? ' checked' : '') + (going ? ' deleting' : '')} style={{ '--i': Math.min(i, 8) }}
                  onClick={() => (selecting ? select({ type: 'toggle', id: f.id }) : onOpen(f.id))} aria-pressed={selecting ? sel.has(f.id) : undefined}
                  disabled={going || working}>
                  {selecting && <span className={'check on' + (sel.has(f.id) ? ' ticked' : '')} aria-hidden="true"><span /></span>}
                  <div className="tile">
                    <img key={busy ? 'busy' : 'idle'} className={'face swap' + (busy ? ' working' : '')} src={art(busy ? 'w-focus' : 'f-' + f.face)} alt="" width="180" height="180" />
                    {f.item_count > 0 && <span className="count">{f.item_count}</span>}
                  </div>
                  <span className="fname">{f.name}</span>
                  <span className="fmeta">{going ? 'Đang xoá…' : busy ? 'Đang xử lý tệp…' : f.item_count ? `${f.item_count} tệp · ${ago(f.latest_at)}` : 'Chưa có tệp'}</span>
                </button>
              );
            })}
        {!booting && !folders.length && !creating && (
          <Empty face="sleepy" title="Chưa có thư mục nào" text="Tạo thư mục đầu tiên để bắt đầu tải tệp lên." />
        )}
      </div>
      {toBody(<div className={'bulk-bar' + (barShown ? ' show' : '')} aria-hidden={!barShown} inert={!barShown} aria-busy={working}
        onFocus={(e) => { if (!barShown) e.target.blur(); }}>
        <span>{working ? <>Đang xoá <b>{left}</b> thư mục…</> : <><b>{sel.size}</b> thư mục đã chọn</>}</span>
        <div className="bulk-actions">
          {onExport && <button className="btn primary press" aria-label="Lên Drive" onClick={() => onExport(chosen)} disabled={working || !chosen.length}
            tabIndex={barShown ? undefined : -1}><DriveIcon /> <span className="hide-sm">Lên Drive</span></button>}
          <button className="btn danger press" aria-label={working ? 'Đang xoá' : 'Xoá'} onClick={() => setConfirm(true)} disabled={working}
            tabIndex={barShown ? undefined : -1}><TrashIcon /> <span className="hide-sm">{working ? 'Đang xoá…' : 'Xoá'}</span></button>
        </div>
      </div>)}
      {cleaning && toBody(<CleanupModal folders={folders} deleting={deleting} onCancel={() => setCleaning(false)}
        onChoose={(ids) => { setCleaning(false); select({ type: 'start' }); select({ type: 'all', ids }); }} />)}
      {confirm && chosen.length > 0 && toBody(<DeleteModal label="Xoá thư mục" {...confirmText(chosen)} onCancel={() => setConfirm(false)}
        onConfirm={async () => {
          setConfirm(false);
          const ids = chosen.map(f => f.id);
          if (!ids.length) return;
          select({ type: 'delete', ids });
          try { await onDelete(ids); } finally { select({ type: 'done', ids }); }
        }} />)}
    </section>
  );
}

function NewFolderCard({ onDone, used }) {
  const [name, setName] = useState('');
  const face = faceFor(name || 'mới', used);
  return (
    <form className="folder-card new" onSubmit={(e) => { e.preventDefault(); onDone(name.trim()); }}>
      <div className="tile"><img key={face} className="face pop" src={art('f-' + face)} alt="" width="180" height="180" /></div>
      <input autoFocus value={name} onChange={(e) => setName(e.target.value)} placeholder="Tên thư mục" maxLength={120}
        onKeyDown={(e) => e.key === 'Escape' && onDone('')} onBlur={() => !name.trim() && onDone('')} aria-label="Tên thư mục mới" />
      <span className="fmeta">Enter để tạo · gương mặt tự chọn theo tên</span>
    </form>
  );
}

// «Tải lên»: straight to the file picker, or, when Google Drive is configured, a menu of «Từ máy» and «Từ Google Drive».
function UploadButton({ className, wrapClassName = '', up, onDevice, onDrive, children }) {
  const [open, setOpen] = useState(false);
  const trigger = useRef(null);
  if (!onDrive) return <button className={className} aria-label="Tải lên" onClick={onDevice}>{children}</button>;
  // Focus the trigger first: the menu item is removed, and the dialog returns focus to whatever opened it.
  const pick = action => () => { trigger.current?.focus(); setOpen(false); action(); };
  return (
    <div className={'menu-wrap ' + wrapClassName} onBlur={(e) => { if (!e.currentTarget.contains(e.relatedTarget)) setOpen(false); }}
      onKeyDown={(e) => { if (e.key === 'Escape' && open) { e.stopPropagation(); setOpen(false); e.currentTarget.querySelector('button').focus(); } }}>
      <button ref={trigger} className={className} aria-label="Tải lên" aria-haspopup="true" aria-expanded={open} onClick={() => setOpen(o => !o)}>{children}</button>
      {open && <div className={'menu upload-menu' + (up ? ' up' : '')}>
        <button className="btn press" autoFocus onClick={pick(onDevice)}><UploadIcon /> Từ máy</button>
        <button className="btn press" onClick={pick(onDrive)}><DriveIcon /> Từ Google Drive</button>
      </div>}
    </div>
  );
}

function FolderView({ folder, jobs, onBack, onUpload, onRetry, onClear, loading, sortKey, refresh, toast, onDeleteFolder, folderDeleting, isMusic, onLink, onDrive, onExport }) {
  const [view, setView] = useState(() => localStorage.getItem('view') || 'grid');
  const [selecting, setSelecting] = useState(false);
  const [sel, setSel] = useState(() => new Set());
  const [drag, setDrag] = useState(false);
  const [modal, setModal] = useState(null);
  const [preview, setPreview] = useState(null);
  const input = useRef(null);

  useEffect(() => localStorage.setItem('view', view), [view]);
  const firstItems = useRef(null);
  if (!loading && firstItems.current === null) firstItems.current = new Set(folder.items.map(it => it.id));

  const toggle = (id) => setSel((s) => { const n = new Set(s); n.has(id) ? n.delete(id) : n.add(id); return n; });
  // Upload cards and images newest first, as the grid shows them; a selection keeps this order, so a ZIP lists them the same way.
  const shown = [...jobs.map((j) => ({ k: sortKey(j), j })), ...folder.items.map((it) => ({ k: sortKey(it), it }))]
    .sort((a, b) => b.k.localeCompare(a.k));
  const selected = shown.flatMap(({ it }) => (it && sel.has(it.id) ? [it] : []));
  const exitSelect = () => { setSelecting(false); setSel(new Set()); };

  // Images renamed or deleted elsewhere (another tab, another person) arrive as events and change folder.items.
  // Follow them here: drop vanished images from the selection, show a new name in the open preview, and close a
  // preview or dialog whose image is gone. Images this tab is deleting itself close without a notice.
  const deleting = useRef(new Set());
  useEffect(() => {
    if (loading) return;
    const ids = new Set(folder.items.map(it => it.id));
    const elsewhere = it => !ids.has(it.id) && !deleting.current.has(it.id);
    setSel(s => ([...s].every(id => ids.has(id)) ? s : new Set([...s].filter(id => ids.has(id)))));
    let notice = false;
    if (preview) {
      const now = folder.items.find(it => it.id === preview.id);
      if (now && now.name !== preview.name) setPreview(now);
      if (!now) { setPreview(null); notice ||= elsewhere(preview); }
    }
    if (modal?.items?.some(elsewhere)) { setModal(null); notice = true; }
    if (notice) toast('Tệp này vừa bị xoá ở nơi khác', 'dizzy');
  }, [folder.items, loading]);

  // One image downloads as it is; several come as one ZIP made by the server (a phone allows one download per tap).
  const [zipping, setZipping] = useState(false);
  const download = async (items) => {
    if (items.length === 1) {
      follow(items[0].download_url, downloadName(items[0].name));
      toast('Đang tải tệp', 'happy');
      return;
    }
    if (items.length > ZIP_MAX_ITEMS) { toast(`Mỗi lần tải ZIP tối đa ${ZIP_MAX_ITEMS} tệp`, 'dizzy'); return; }
    setZipping(true);
    toast(`Đang tạo tệp ZIP ${items.length} tệp`, 'happy');
    try {
      const { url } = await request('zips', 'POST', { folder_id: folder.id, ids: items.map(it => it.id) });
      fetchInFrame(url, (message) => toast(message, 'dizzy'));
    } catch (error) { toast(error.message, 'dizzy'); }
    setZipping(false);
  };
  async function remove(ids) {
    setModal(null);
    for (const id of ids) deleting.current.add(id);
    try {
      const deleted = [];
      for (let i = 0; i < ids.length; i += BATCH) deleted.push(...(await request('items/delete', 'POST', { ids: ids.slice(i, i + BATCH) })).deleted);
      if (deleted.length < ids.length) toast(`Đã xoá ${deleted.length}/${ids.length} tệp, còn ${ids.length - deleted.length} tệp chưa xoá được, thử lại sau`, 'dizzy');
      else toast(`Đã xoá ${deleted.length} tệp khỏi S3`, 'wink');
      setPreview(null);
      exitSelect();
    } catch (error) { toast(error.message, 'dizzy'); }
    // This tab's own events have arrived by the time the response and a fresh read are in; an image that could not be
    // deleted and is deleted later elsewhere must be announced like any other.
    await refresh();
    for (const id of ids) deleting.current.delete(id);
  }
  async function rename(map) {
    setModal(null);
    try {
      const entries = Object.entries(map).map(([id, name]) => ({ id, name }));
      const items = [];
      for (let i = 0; i < entries.length; i += BATCH) items.push(...(await request('items/rename', 'POST', { items: entries.slice(i, i + BATCH) })).items);
      setPreview(prev => items.find(it => it.id === prev?.id) || prev);
      toast('Đã đổi tên');
      exitSelect();
    } catch (error) { toast(error.message, 'dizzy'); }
    refresh();
  }

  const pending = jobs.filter((j) => j.status !== 'error');
  // The number of images comes from the server when the dialog opens (some may not be shown yet).
  async function askDeleteFolder() {
    let count = folder.items.length;
    try {
      const { folders } = await request('folders');
      count = folders.find(f => f.id === folder.id)?.item_count ?? count;
    } catch { /* the shown count is close enough */ }
    setModal({ type: 'delete-folder', count });
  }
  return (
    <section className="folder-view" onDragOver={(e) => { e.preventDefault(); setDrag(true); }} onDragLeave={(e) => e.currentTarget === e.target && setDrag(false)}
      onDrop={(e) => { e.preventDefault(); setDrag(false); onUpload(e.dataTransfer.files); }}>
      <div className="section-head sticky">
        <div className="crumbs">
          <button className="icon-btn press" onClick={onBack} aria-label="Quay lại danh sách thư mục"><BackIcon /></button>
          <img src={art('f-' + folder.face)} alt="" width="40" height="40" className="crumb-face" />
          <div>
            <h1>{folder.name}</h1>
            <p className="muted">{loading ? 'Đang tải…' : `${folder.items.length} tệp${pending.length ? ` · ${pending.length} đang xử lý` : ''}`}</p>
          </div>
        </div>
        <div className="tools">
          <Segmented small label="Kiểu xem" value={view} onChange={setView}
            options={[{ value: 'grid', label: <GridIcon />, ariaLabel: 'Lưới' }, { value: 'list', label: <ListIcon />, ariaLabel: 'Danh sách' }]} />
          {folder.items.length > 0 && (
            <button className={'btn press' + (selecting ? ' active' : '')} onClick={() => (selecting ? exitSelect() : setSelecting(true))}>{selecting ? 'Xong' : 'Chọn'}</button>
          )}
          {!loading && (!folder.items.length && !jobs.length ? (
            <button className="btn danger press" onClick={askDeleteFolder} disabled={folderDeleting}><TrashIcon /> {folderDeleting ? 'Đang xoá…' : 'Xoá thư mục'}</button>
          ) : !pending.length && (
            <button className="icon-btn danger press" aria-label={folderDeleting ? 'Đang xoá thư mục' : 'Xoá thư mục'} onClick={askDeleteFolder} disabled={folderDeleting}><TrashIcon /></button>
          ))}
          {onLink && <button className="btn press" onClick={onLink}>Nhập từ link</button>}
          <UploadButton className="btn primary press upload-inline" wrapClassName="upload-inline-wrap" onDevice={() => input.current.click()} onDrive={onDrive}><UploadIcon /> <span className="hide-sm">Tải lên</span></UploadButton>
          <input ref={input} type="file" accept={mediaAccept(isMusic)} multiple hidden onChange={(e) => { onUpload(e.target.files); e.target.value = ''; }} />
        </div>
      </div>

      {selecting && (
        <div className="select-row">
          <CheckAll total={folder.items.length} chosen={sel.size} onChange={(all) => setSel(all ? new Set(folder.items.map((i) => i.id)) : new Set())} />
          <span className="muted">{sel.size} / {folder.items.length} tệp</span>
        </div>
      )}

      {loading ? (
        <div className={view === 'grid' ? 'thumb-grid' : 'thumb-list'}>
          {Array.from({ length: Math.min(Math.max(folder.item_count || 0, 1), 12) }, (_, i) => <div key={i} className="thumb-card skel"><div className="thumb-box shimmer" /><div className="skel-line shimmer" /></div>)}
        </div>
      ) : !folder.items.length && !jobs.length ? (
        <button className="dropzone press" onClick={() => input.current.click()}>
          <img src={art('f-sleepy')} alt="" width="160" height="160" />
          <strong>Thư mục còn trống</strong>
          <span className="muted">{isMusic ? 'Kéo tệp vào đây hoặc bấm để chọn nhạc và video.' : 'Kéo tệp vào đây hoặc bấm để chọn ảnh và video.'}</span>
        </button>
      ) : (
        <div className={view === 'grid' ? 'thumb-grid' : 'thumb-list'}>
          {shown.map(({ j, it }, i) => (j ? <JobCard key={j.id} job={j} isMusic={isMusic} onRetry={onRetry} onClear={onClear} /> : (
            <ThumbCard key={it.id} item={it} i={i} enter={firstItems.current?.has(it.id)} selecting={selecting} checked={sel.has(it.id)}
              onClick={() => (selecting ? toggle(it.id) : setPreview(it))} onCheck={() => { setSelecting(true); toggle(it.id); }}
              onDownload={() => download([it])} onRename={() => setModal({ type: 'rename', items: [it] })} onDelete={() => setModal({ type: 'delete', items: [it] })} />
          )))}
        </div>
      )}

      {!sel.size && !modal && !preview && !drag && toBody(
        <UploadButton className="btn primary press upload-mobile" wrapClassName="upload-mobile-wrap" up onDevice={() => input.current.click()} onDrive={onDrive}>
          <UploadIcon /> Tải lên
        </UploadButton>
      )}
      {toBody(<div className={'bulk-bar' + (selecting && sel.size ? ' show' : '')} aria-hidden={!(selecting && sel.size)} inert={!(selecting && sel.size)}
        onFocus={(e) => { if (!(selecting && sel.size)) e.target.blur(); }}>
        <span><b>{sel.size}</b> tệp đã chọn</span>
        <div className="bulk-actions">
          <button className="btn primary press" aria-label={selected.length > 1 ? `Tải ZIP ${selected.length} tệp` : 'Tải về'} onClick={() => download(selected)}
            disabled={zipping}><DownloadIcon /> <span className="hide-sm">{selected.length > 1 ? 'Tải ZIP' : 'Tải về'}</span></button>
          {onExport && <button className="btn press" aria-label="Lên Drive" onClick={() => onExport(selected)}><DriveIcon /> <span className="hide-sm">Lên Drive</span></button>}
          <button className="btn press" aria-label="Đổi tên" onClick={() => setModal({ type: 'rename', items: selected })}><EditIcon /> <span className="hide-sm">Đổi tên</span></button>
          <button className="btn danger press" aria-label="Xoá" onClick={() => setModal({ type: 'delete', items: selected })}><TrashIcon /> <span className="hide-sm">Xoá</span></button>
        </div>
      </div>)}

      {drag && toBody(<div className="drop-overlay"><img src={art('f-excited')} alt="" width="200" height="200" /><strong>Thả tệp vào «{folder.name}»</strong></div>)}
      {preview && toBody(<Preview item={preview} onClose={() => setPreview(null)} onDownload={() => download([preview])}
        onExport={onExport && (() => onExport([preview]))}
        onRename={() => setModal({ type: 'rename', items: [preview] })} onDelete={() => setModal({ type: 'delete', items: [preview] })} />)}
      {modal?.type === 'delete' && toBody(<DeleteModal items={modal.items} onCancel={() => setModal(null)} onConfirm={() => remove(modal.items.map((i) => i.id))} />)}
      {modal?.type === 'delete-folder' && toBody(<DeleteModal label="Xoá thư mục" {...confirmText([{ ...folder, item_count: modal.count }])}
        onCancel={() => setModal(null)} onConfirm={() => { setModal(null); onDeleteFolder(); }} />)}
      {modal?.type === 'rename' && toBody(<RenameModal items={modal.items} onCancel={() => setModal(null)} onSave={rename} />)}
    </section>
  );
}

function SmartImg({ src, alt }) {
  const [loaded, setLoaded] = useState(() => ready.has(src));
  const [failed, setFailed] = useState(false);
  return (
    <div className={'thumb-box' + (loaded || failed ? '' : ' shimmer')}>
      {failed ? <span className="tmeta">Chưa tải được ảnh thu nhỏ</span> :
        <img src={src} alt={alt} loading="lazy" decoding="async" className={'pic' + (loaded ? ' in' : '')}
          onLoad={() => { ready.add(src); setLoaded(true); }} onError={() => setFailed(true)} />}
    </div>
  );
}

function ThumbCard({ item, i, enter, selecting, checked, onClick, onCheck, onDownload, onRename, onDelete }) {
  const [menu, setMenu] = useState(false);
  const more = useRef(null);
  // The menu item disappears when the dialog opens; focus its ⋯ button first so the dialog hands focus back there.
  const fromMenu = (action) => () => { more.current?.focus(); setMenu(false); action(); };
  return (
    <div className={'thumb-card' + (enter ? ' enter' : '') + (checked ? ' checked' : '') + (menu ? ' menu-open' : '')} style={{ '--i': Math.min(i, 8) }}>
      <button className="thumb-hit press" onClick={onClick} aria-label={selecting ? `Chọn ${item.name}` : `Xem ${item.name}`}
        aria-pressed={selecting ? checked : undefined}>
        <SmartImg src={item.thumb_url} alt={item.name} />
      </button>
      <label className={'check' + (selecting || checked ? ' on' : '')}>
        <input type="checkbox" checked={checked} onChange={onCheck} aria-label={`Chọn ${item.name}`} /><span />
      </label>
      <div className="thumb-info">
        <div className="tname" title={item.name}>{item.name}</div>
        <div className="tmeta">{mediaInfo(item)} · {fmtBytes(item.size)} · {ago(item.created_at)}</div>
        {Array.isArray(item.signals) && item.signals.length > 0 && <div className="chips">{item.signals.map((f) => <span key={f} className="chip" title={f}>{signalLabel(f)}</span>)}</div>}
      </div>
      {!selecting && (
        <div className="row-actions">
          <button className="icon-btn press" onClick={onDownload} aria-label="Tải về"><DownloadIcon /></button>
          <div className="menu-wrap" onBlur={(e) => {
            if (!e.currentTarget.contains(e.relatedTarget)) setMenu(false);
          }} onKeyDown={(e) => {
            if (e.key === 'Escape') {
              setMenu(false);
              e.currentTarget.querySelector('button').focus();
            }
          }}>
            <button ref={more} className="icon-btn press" onClick={() => setMenu((m) => !m)} aria-label={`Thêm thao tác cho ${item.name}`} aria-expanded={menu}><DotsIcon /></button>
            {menu && (
              <div className="menu">
                <button className="btn press" onClick={fromMenu(onRename)}><EditIcon /> Đổi tên</button>
                <button className="btn press danger" onClick={fromMenu(onDelete)}><TrashIcon /> Xoá</button>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

const STAGE = {
  queued: { art: 'f-sleepy', text: 'Đang chờ tới lượt' },
  uploading: { art: 'w-insert', text: 'Đang tải lên' },
  processing: { art: 'w-focus', text: 'Đang gỡ watermark' },
  done: { art: 'w-done', text: 'Xong' },
  error: { art: 'f-dizzy', text: 'Lỗi' },
};

function JobCard({ job, isMusic, onRetry, onClear }) {
  const st = STAGE[job.status];
  return (
    <div className={'thumb-card job ' + job.status}>
      <div className="thumb-box job-box">
        <img key={st.art} className="job-face" src={art(st.art)} alt="" width="140" height="140" />
      </div>
      <div className="thumb-info">
        <div className="tname">{job.name}</div>
        <div className="tmeta">{jobLabel(job)}{progressPercent(job) != null && ` · ${progressPercent(job)}%`}</div>
        {job.hdr && <p className="tmeta">Video HDR sẽ được chuyển sang màu chuẩn để hiển thị đúng trên mạng xã hội.</p>}
        {job.status === 'error' ? <ErrorActions job={job} isMusic={isMusic} onRetry={onRetry} onClear={onClear} /> : <Bar job={job} />}
      </div>
    </div>
  );
}

function ErrorActions({ job, isMusic, onRetry, onClear }) {
  const cutoff = Number(job.retry_until) * 1000;
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!(cutoff > Date.now())) return;
    const timer = setTimeout(() => setNow(Date.now()), cutoff - Date.now() + 1);
    return () => clearTimeout(timer);
  }, [cutoff]);
  if (job.kind === 'drive_up') return (
    <div className="retry-actions">
      <button className="btn press" onClick={() => onRetry(job)}>Thử lại</button>
      <button className="icon-btn danger press" aria-label="Xoá mục lỗi" onClick={() => onClear(job)}><TrashIcon /></button>
    </div>
  );
  return (
    <div className="retry-actions">
      {cutoff > now
        ? <button className="btn press" onClick={() => onRetry(job)}>Chọn nhạc khác</button>
        : <label className="btn press retry-file">Thử lại<input aria-label="Chọn lại tệp để thử lại" type="file" accept={mediaAccept(isMusic)}
          onChange={e => { if (e.target.files.length) onRetry(job, e.target.files); e.target.value = ''; }} /></label>}
      <button className="icon-btn danger press" aria-label="Xoá mục lỗi" onClick={() => onClear(job)}><TrashIcon /></button>
    </div>
  );
}

function jobLabel(job) {
  if (job.error) return job.error;
  if (job.kind === 'drive_up') {
    if (job.status === 'done') return job.stage === 'drive_exists' ? 'Đã có trên Drive, không gửi lại' : 'Đã lên Drive';
    return job.status === 'queued' ? 'Đang chờ lên Drive' : 'Đang đưa lên Drive';
  }
  const phases = {
    gdrive: 'Đang tải từ Google Drive', waiting_music: 'Đang chờ nhạc', downloading: 'Đang tải nhạc từ link', extracting: 'Đang tách tiếng', measuring: 'Đang đo âm lượng',
    encoding: 'Đang xuất video', checking: 'Đang kiểm chất lượng', uploading: 'Đang lưu lên S3',
  };
  if (phases[job.stage] && job.status !== 'done') return phases[job.stage];
  if (job.status === 'queued' && job.position) return `Đang chờ · vị trí ${job.position}`;
  if (job.status === 'uploading' && !job.local) return 'Đang lưu tệp lên S3';
  if (job.status === 'processing' && job.kind === 'video') return 'Đang lồng nhạc';
  if (job.status === 'processing' && job.kind === 'extract') return 'Đang nhập nhạc';
  return STAGE[job.status].text;
}

function Bar({ job }) {
  if (job.status === 'queued' || job.status === 'error') return null;
  const percent = progressPercent(job);
  return <div className={'bar' + (percent != null ? '' : ' indeterminate')} role="progressbar" aria-label={jobLabel(job)}
    aria-valuenow={percent}><span style={percent != null ? { transform: `scaleX(${percent / 100})` } : undefined} /></div>;
}

function QueueView({ jobs, folders, musicFolderId, onRetry, onClear }) {
  const name = id => folders.find(f => f.id === id)?.name || '';
  const active = jobs.filter(j => j.status !== 'error');
  return (
    <section>
      <div className="section-head">
        <div>
          <h1>Hàng chờ</h1>
          <p className="muted">{active.length ? `${active.length} tệp đang chờ hoặc đang xử lý` : jobs.length ? (jobs.every(j => j.kind === 'drive_up') ? 'Có tệp chưa lên được Drive' : 'Có tệp cần tải lại') : 'Mọi tệp đã xử lý xong'}</p>
        </div>
      </div>
      {!jobs.length ? (
        <Empty face="sleepy" title="Không có tệp nào đang chờ" text="Khi tải tệp lên, bạn có thể theo dõi tiến độ ở đây." />
      ) : (
        <ol className="queue">
          {jobs.map((j, i) => {
            const st = STAGE[j.status];
            return (
              <li key={j.id} className={'qrow enter ' + j.status} style={{ '--i': Math.min(i, 10) }}>
                <img key={st.art} className="qface job-face" src={art(st.art)} alt="" width="56" height="56" />
                <div className="qmain">
                  <div className="tname">{j.name}</div>
                  {j.hdr && <p className="tmeta">Video HDR sẽ được chuyển sang màu chuẩn để hiển thị đúng trên mạng xã hội.</p>}
                  <div className="tmeta">{jobLabel(j)} · {name(j.folder_id)} · {fmtBytes(j.size)}</div>
                  <Bar job={j} />
                </div>
                {j.status === 'error' ? <ErrorActions job={j} isMusic={j.folder_id === musicFolderId} onRetry={onRetry} onClear={onClear} /> : progressPercent(j) != null && <span className="qpct">{progressPercent(j)}%</span>}
              </li>
            );
          })}
        </ol>
      )}
    </section>
  );
}

// Thoát nhanh hơn vào: đóng thì chạy 150ms rồi mới gỡ khỏi cây.
function useExit() {
  const [closing, setClosing] = useState(false);
  const timer = useRef(null);
  useEffect(() => () => clearTimeout(timer.current), []);
  const exit = useCallback((fn) => {
    if (timer.current !== null) return;
    setClosing(true);
    timer.current = setTimeout(fn, 150);
  }, []);
  return [closing, exit];
}

function Overlay({ label, className = '', closing, onCancel, children }) {
  const ref = useRef(null);
  // Remember the opener while rendering: a child's autoFocus moves focus before any effect runs.
  const [opener] = useState(() => document.activeElement);
  // Layout effect: the cleanup runs while the dialog is still in the page, so focus goes back to the opener.
  useLayoutEffect(() => {
    const dialog = ref.current;
    dialog.showModal();
    const removeHost = addHost(dialog);
    return () => {
      removeHost();
      dialog.close();
      if (opener?.isConnected) opener.focus();
    };
  }, [opener]);
  return (
    <dialog ref={ref} aria-label={label} className={['overlay', className, closing && 'closing'].filter(Boolean).join(' ')}
      onCancel={(e) => { e.preventDefault(); onCancel(); }}
      onClick={(e) => { if (e.target === e.currentTarget) onCancel(); }}>
      {children}
    </dialog>
  );
}

function Preview({ item, onClose, onDownload, onExport, onRename, onDelete }) {
  const [closing, exit] = useExit();
  const close = useCallback(() => exit(onClose), [exit, onClose]);
  const [provenance, setProvenance] = useState(null);
  const [sourceError, setSourceError] = useState('');
  useEffect(() => {
    if (item.media !== 'audio' || !['facebook', 'tiktok'].includes(item.source)) return;
    const controller = new AbortController();
    request('music', 'GET', undefined, controller.signal).then(({ items }) => {
      if (!controller.signal.aborted) setProvenance(items.find(track => track.id === item.id) || null);
    }).catch(error => { if (!controller.signal.aborted) setSourceError(error.message); });
    return () => controller.abort();
  }, [item.id, item.source, item.media]);
  return (
    <Overlay label={item.name} closing={closing} onCancel={close}>
      <div className="lightbox" onClick={(e) => e.stopPropagation()}>
        <div className="lb-img">{item.media === 'video' || item.media === 'audio'
          ? <div className={'media-preview ' + item.media}>{item.media === 'audio' && <img src={item.thumb_url} alt="" />}<MediaPlayer key={item.id} item={item} /></div>
          : <SmartImg src={item.download_url} alt={item.name} />}</div>
        <div className="lb-bar">
          <div><div className="tname">{item.name}</div><div className="tmeta">{mediaInfo(item)} · {fmtBytes(item.size)}</div>
            {item.media === 'audio' && item.source && <p className="tmeta">Nguồn: {({ facebook: 'Facebook', tiktok: 'TikTok', video: 'Tiếng gốc của video', upload: 'Tệp tải lên', gdrive: 'Google Drive' })[item.source] || item.source}</p>}
            {provenance?.source_note && <p className="tmeta">{provenance.source_note}</p>}
            {sourceError && <p className="tmeta" role="status">Chưa tải được thông tin nguồn. {sourceError}</p>}
            {provenance?.source_url && /^https:\/\//i.test(provenance.source_url) && <a href={provenance.source_url} target="_blank" rel="noopener noreferrer">Xem nguồn nhạc</a>}</div>
          <div className="bulk-actions">
            <button className="btn primary press" onClick={onDownload}><DownloadIcon /> Tải về</button>
            {onExport && <button className="btn press" aria-label="Lên Drive" onClick={onExport}><DriveIcon /> <span className="hide-sm">Lên Drive</span></button>}
            <button className="icon-btn press" onClick={onRename} aria-label="Đổi tên"><EditIcon /></button>
            <button className="icon-btn danger press" onClick={onDelete} aria-label="Xoá"><TrashIcon /></button>
            <button className="icon-btn press" onClick={close} aria-label="Đóng"><CloseIcon /></button>
          </div>
        </div>
      </div>
    </Overlay>
  );
}

function DeleteModal({ items = [], label = 'Xoá tệp', title = `Xoá ${items.length} tệp?`, text = 'Tệp sẽ bị xoá khỏi S3 và không khôi phục được.', onCancel, onConfirm }) {
  const [holding, setHolding] = useState(false);
  const [closing, exit] = useExit();
  const timer = useRef(null);
  const start = () => {
    if (closing || timer.current !== null) return;
    setHolding(true);
    timer.current = setTimeout(() => exit(onConfirm), 1100);
  };
  const stop = useCallback(() => {
    clearTimeout(timer.current);
    timer.current = null;
    setHolding(false);
  }, []);
  useEffect(() => {
    window.addEventListener('blur', stop);
    return () => { clearTimeout(timer.current); window.removeEventListener('blur', stop); };
  }, [stop]);
  const cancel = () => exit(onCancel);
  return (
    <Overlay label={label} closing={closing} onCancel={cancel}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <img src={art('f-surprised')} alt="" width="96" height="96" />
        <h2>{title}</h2>
        <p className="muted">{text}</p>
        <div className="modal-actions">
          <button className="btn press" onClick={cancel}>Huỷ</button>
          <button className={'btn danger hold press' + (holding ? ' holding' : '')} onPointerDown={(e) => { if (e.button === 0) start(); }}
            onPointerUp={stop} onPointerLeave={stop} onPointerCancel={stop} onBlur={stop}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); if (!e.repeat) start(); }
            }}
            onKeyUp={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); stop(); } }}>
            <span className="hold-fill" aria-hidden="true" />
            <span className="hold-label">Giữ để xoá</span>
          </button>
        </div>
      </div>
    </Overlay>
  );
}

// "Dọn": pick an age range, see how much it covers, then choose those folders for the usual bulk delete.
function CleanupModal({ folders, deleting, onCancel, onChoose }) {
  const [range, setRange] = useState('7d');
  const [closing, exit] = useExit();
  const [now] = useState(() => Date.now());
  const ids = cleanupIds(folders, range, now, deleting);
  const picked = folders.filter(f => ids.includes(f.id));
  const body = useRef(null);
  useEffect(() => { body.current.querySelector('[role="tab"][aria-selected="true"]')?.focus(); }, []);
  const cancel = () => exit(onCancel);
  return (
    <Overlay label="Dọn thư mục" closing={closing} onCancel={cancel}>
      <div className="modal" ref={body} onClick={(e) => e.stopPropagation()}>
        <img src={art('f-wink')} alt="" width="96" height="96" />
        <h2>Dọn thư mục</h2>
        <Segmented label="Chọn thư mục theo tuổi" value={range} onChange={setRange} options={CLEANUP_RANGES} />
        <p className="muted" aria-live="polite">{cleanupText(picked)}</p>
        <div className="modal-actions">
          <button className="btn press" onClick={cancel}>Huỷ</button>
          <button className="btn primary press" disabled={!ids.length} aria-label={cleanupChooseLabel(ids.length).aria}
            onClick={() => exit(() => onChoose(ids))}>{cleanupChooseLabel(ids.length).label}</button>
        </div>
      </div>
    </Overlay>
  );
}

function RenameModal({ items, onCancel, onSave }) {
  const single = items.length === 1;
  const base = single ? items[0].name.replace(/\.\w+$/, '') : 'anh';
  const [v, setV] = useState(base);
  const ext = (n) => (n.match(/\.\w+$/) || [''])[0];
  const names = items.map((it, i) => (single ? v : `${v}-${String(i + 1).padStart(2, '0')}`) + ext(it.name));
  const [closing, exit] = useExit();
  const cancel = () => exit(onCancel);
  return (
    <Overlay label="Đổi tên tệp" closing={closing} onCancel={cancel}>
      <form className="modal" onClick={(e) => e.stopPropagation()} onSubmit={(e) => { e.preventDefault(); const m = Object.fromEntries(items.map((it, i) => [it.id, names[i]])); exit(() => onSave(m)); }}>
        <img src={art('f-wink')} alt="" width="96" height="96" />
        <h2>{single ? 'Đổi tên tệp' : `Đổi tên ${items.length} tệp`}</h2>
        <input autoFocus value={v} onChange={(e) => setV(e.target.value.replace(/[\\/:*?"<>|]/g, ''))} aria-label="Tên mới" />
        <p className="muted small">{single ? names[0] : `${names[0]}, ${names[1]}${names.length > 2 ? ', …' : ''}`}</p>
        <div className="modal-actions">
          <button type="button" className="btn press" onClick={cancel}>Huỷ</button>
          <button className="btn primary press" disabled={!v.trim()}>Lưu</button>
        </div>
      </form>
    </Overlay>
  );
}

function Empty({ face, title, text }) {
  return <div className="empty"><img src={art('f-' + face)} alt="" width="150" height="150" /><strong>{title}</strong><span className="muted">{text}</span></div>;
}

// While a modal dialog is open, everything outside it is inert and below it: a toast there is neither seen nor announced.
// Every host (the page and each open dialog) keeps a live region from the moment it exists; toasts show in the topmost.
function Toasts({ toasts }) {
  const hosts = useSyncExternalStore(subscribeHosts, getHosts);
  const top = hosts[hosts.length - 1] ?? null;
  const region = shown => (
    <div className="toasts" aria-live="polite">
      {shown && toasts.map((t) => <div key={t.id} className={'toast' + (t.leaving ? ' leaving' : '')}><img src={art('f-' + t.face)} alt="" width="28" height="28" />{t.text}</div>)}
    </div>
  );
  return (
    <>
      {region(!top)}
      {hosts.map((h, i) => createPortal(region(h === top), h, 'toasts-' + i))}
    </>
  );
}

const I = (d) => function Icon() { return <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{d}</svg>; };
const PlusIcon = I(<path d="M12 5v14M5 12h14" />);
const BackIcon = I(<path d="M15 18l-6-6 6-6" />);
const DriveIcon = I(<path d="M7 18h10.5a4 4 0 0 0 .4-7.98A6 6 0 0 0 6.2 9.2 4.5 4.5 0 0 0 7 18z" />);
const UploadIcon = I(<><path d="M12 16V4M7 9l5-5 5 5" /><path d="M5 20h14" /></>);
const DownloadIcon = I(<><path d="M12 4v12M7 11l5 5 5-5" /><path d="M5 20h14" /></>);
const EditIcon = I(<path d="M4 20h4L19 9l-4-4L4 16v4z" />);
const TrashIcon = I(<><path d="M4 7h16M10 11v6M14 11v6" /><path d="M6 7l1 13h10l1-13M9 7V4h6v3" /></>);
const DotsIcon = I(<><circle cx="5" cy="12" r="1" /><circle cx="12" cy="12" r="1" /><circle cx="19" cy="12" r="1" /></>);
const CloseIcon = I(<path d="M6 6l12 12M18 6L6 18" />);
const GridIcon = I(<><rect x="4" y="4" width="7" height="7" rx="1.5" /><rect x="13" y="4" width="7" height="7" rx="1.5" /><rect x="4" y="13" width="7" height="7" rx="1.5" /><rect x="13" y="13" width="7" height="7" rx="1.5" /></>);
const ListIcon = I(<path d="M9 6h11M9 12h11M9 18h11M4 6h.01M4 12h.01M4 18h.01" />);
