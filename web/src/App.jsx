import { useCallback, useEffect, useId, useLayoutEffect, useReducer, useRef, useState, useSyncExternalStore } from 'react';
import { createPortal } from 'react-dom';
import { ready, request, upload } from './api.js';
import { formatTime, mediaAccept, mediaInfo, progressPercent, splitMediaBatch, videoHint } from './media.js';
import { cardState, filterCounts, filterOptions, folderSummary, jobLabel, matchesFilter, resultLabels, STAGE } from './folder-view-model.js';import { MusicForm } from './music-form.jsx';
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
import { mountChromeOrb } from './chrome-orb.js';

const MAX_UPLOADS = 3;
// One switch for the upload button's glass body and chrome orb (top bar and the phone's floating button); false brings back
// the plain primary button.
const HERO_UPLOAD = true;
// Edge refraction needs an SVG filter on the backdrop (Chromium); Safari (prefixed backdrop-filter) and the rest get frosted glass.
const REFRACT = HERO_UPLOAD && typeof CSS !== 'undefined' && CSS.supports('backdrop-filter', 'url(#hero-glass)') && !CSS.supports('-webkit-backdrop-filter', 'none');
const UPLOAD_CLASS = HERO_UPLOAD ? 'btn btn-hero press' + (REFRACT ? ' refract' : '') : 'btn primary press';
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
  // Phone and tablet: the sidebar opens as a drawer from the menu button.
  const [drawer, setDrawer] = useState(false);
  useEffect(() => {
    const wide = window.matchMedia('(min-width: 1024px)');
    const close = () => { if (wide.matches) setDrawer(false); };
    wide.addEventListener('change', close);
    return () => wide.removeEventListener('change', close);
  }, []);
  // A picture chosen on this device stands for its card while it is sent and cleaned (by upload id, local or server job).
  const previews = useRef(new Map());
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
      const media = fields.music_item_id || fields.music_job_id || videoHint(file) ? 'video' : 'image';
      if (media === 'image' && file.type?.startsWith('image/')) previews.current.set(clientId, URL.createObjectURL(file));
      setLocalJobs(js => [...js, { id, local: true, client_upload_id: clientId, folder_id: folderId, name: file.name,
        size: file.size, status: 'queued', progress: 0, created_at: created, media }]);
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

  // A preview goes once no card of its upload is left (the finished image has its own thumbnail by then).
  const previewIds = jobs.map(j => j.client_upload_id).filter(Boolean).join(',');
  useEffect(() => {
    const live = new Set(previewIds.split(','));
    for (const [id, url] of previews.current) if (!live.has(id)) { URL.revokeObjectURL(url); previews.current.delete(id); }
  }, [previewIds]);
  const previewOf = job => previews.current.get(job.client_upload_id);

  // Tools of the sidebar and the upload button of the top bar send files to the open folder; with none open they ask for one.
  const isMusicOpen = Boolean(openFolder) && openFolder.id === status?.music_folder_id;
  const picker = useRef(null);
  const needFolder = () => {
    toast('Hãy chọn hoặc tạo một thư mục trước', 'curious');
    setTab('folders');
    setOpenId(null);
  };
  const pick = accept => {
    if (!openFolder) { needFolder(); return; }
    picker.current.accept = accept;
    picker.current.click();
  };
  const tool = name => {
    if (name === 'clean' && isMusicOpen) { toast('Thư mục nhạc chỉ nhận nhạc và video', 'curious'); return; }
    pick(name === 'clean' ? 'image/*' : 'video/*');
  };
  const canDrive = Boolean((status?.gdrive_enabled || status?.gdrive_sa_enabled) && status?.s3_configured);
  const openFromSide = id => { setTab('folders'); setOpenId(id); setDrawer(false); };
  const sidebar = inDrawer => (
    <Sidebar folders={folders} jobs={jobs} openId={tab === 'folders' ? openId : null} booting={booting} deleting={deletingIds}
      usedFaces={folders.map(f => f.face)} onOpen={openFromSide} onCreate={createFolder}
      onTool={name => { if (inDrawer) setDrawer(false); tool(name); }} />
  );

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
      {REFRACT && <GlassFilter />}
      <div className="shell">
        <header className="top">
          <div className="top-start">
            <button className="icon-btn press menu-btn" onClick={() => setDrawer(true)} aria-label="Thư mục và công cụ" aria-haspopup="dialog"
              aria-expanded={drawer}><MenuIcon /></button>
            <button className="brand press" onClick={() => { setOpenId(null); setTab('folders'); }} aria-label="Về trang chính">
              <img src={art('f-happy')} alt="" width="36" height="36" />
              <span>img<b>.chip</b></span>
            </button>
          </div>
          <Segmented label="Màn chính" value={tab} onChange={(v) => { setTab(v); if (v === 'queue') setOpenId(null); }}
            options={[{ value: 'folders', label: 'Thư mục' }, { value: 'queue', label: 'Hàng chờ', badge: jobs.length }]} />
          <div className="top-end">
            <UploadButton className={UPLOAD_CLASS + ' top-upload'} wrapClassName="top-upload-wrap" disabled={status?.s3_configured === false}
              onDevice={() => pick(mediaAccept(isMusicOpen))} onDrive={openFolder && canDrive ? () => setDriveFolder(openFolder.id) : null}>
              <UploadFace label="Tải tệp lên" disabled={status?.s3_configured === false} />
            </UploadButton>
            <input ref={picker} type="file" multiple hidden onChange={e => { if (openFolder) chooseFiles(openFolder.id, e.target.files); e.target.value = ''; }} />
          </div>
        </header>

        <div className="frame">
        <aside className="side" aria-label="Thư mục và công cụ">{sidebar(false)}</aside>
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
              loading={library.folderId !== openId} sortKey={sortKey} previewOf={previewOf} onRetry={retry} onClear={dismiss} onExport={exportFiles}
              jobs={jobs.filter(j => j.folder_id === openId && j.kind !== 'drive_up')}
              onBack={() => setOpenId(null)} onUpload={files => chooseFiles(openId, files)}
              onDrive={canDrive ? () => setDriveFolder(openId) : null}
              isMusic={openId === status?.music_folder_id} onLink={openId === status?.music_folder_id && status?.ytdlp_enabled
                ? () => setMusicDialogs(prev => [...prev, { key: uid(), mode: 'link', folderId: openId }]) : null} refresh={refresh} toast={toast}
              onDeleteFolder={() => deleteFolders([openFolder.id])} folderDeleting={deletingIds.has(openFolder.id)} />
          ) : (
            <FoldersView booting={booting} folders={folders} jobs={jobs} onOpen={setOpenId} onCreate={createFolder} usedFaces={folders.map((f) => f.face)}
              onDelete={deleteFolders} deleting={deletingIds} onExport={exportFolders} />
          )}
          </div>
        </main>
        </div>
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
      {drawer && toBody(<Drawer onClose={() => setDrawer(false)}>{sidebar(true)}</Drawer>)}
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
          <button className="btn danger press" aria-label={working ? 'Đang xoá' : 'Xoá'} onClick={() => setConfirm(true)} disabled={working} aria-busy={working || undefined}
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

// The sidebar: every folder with its mascot (busy ones at work), the tools, and a folder created in place.
function Sidebar({ folders, jobs, openId, booting, deleting, usedFaces, onOpen, onCreate, onTool }) {
  const [creating, setCreating] = useState(false);
  return (
    <div className="side-inner">
      <h2 className="side-title" id="side-folders">Thư mục</h2>
      <ul className="side-list" aria-labelledby="side-folders">
        {booting && Array.from({ length: 3 }, (_, i) => <li key={i}><div className="side-item skel"><span className="side-face shimmer" /><span className="skel-line shimmer" /></div></li>)}
        {folders.map(f => {
          const going = deleting.has(f.id);
          const busy = going || jobs.some(j => j.folder_id === f.id && j.kind !== 'drive_up' && ['queued', 'uploading', 'processing'].includes(j.status));
          const active = f.id === openId;
          return (
            <li key={f.id}>
              <button className={'side-item press' + (active ? ' active' : '')} aria-current={active ? 'page' : undefined} disabled={going}
                onClick={() => onOpen(f.id)}>
                <img key={busy ? 'busy' : 'idle'} className={'side-face swap' + (busy ? ' working' : '')} src={art(busy ? 'w-focus' : 'f-' + f.face)} alt="" width="32" height="32" />
                <span className="side-name">{f.name}</span>
                {f.item_count > 0 && <span className="side-count" aria-label={`${f.item_count} tệp`}>{f.item_count}</span>}
              </button>
            </li>
          );
        })}
        <li>
          {creating
            ? <NewFolderRow used={usedFaces} onDone={name => { setCreating(false); if (name) onCreate(name); }} />
            : <button className="side-item side-new press" onClick={() => setCreating(true)} disabled={booting}><span className="side-icon"><PlusIcon /></span>Thư mục mới</button>}
        </li>
      </ul>
      <h2 className="side-title" id="side-tools">Công cụ</h2>
      <ul className="side-list" aria-labelledby="side-tools">
        <li><button className="side-item press" onClick={() => onTool('clean')}><span className="side-icon"><SparkIcon /></span>Gỡ watermark AI</button></li>
        <li><button className="side-item press" onClick={() => onTool('reel')}><span className="side-icon"><MusicIcon /></span>Thêm nhạc Reels</button></li>
        <li><span className="side-item soon" aria-disabled="true"><span className="side-icon"><PlusIcon /></span>Công cụ khác<span className="soon-tag">Sắp có</span></span></li>
      </ul>
    </div>
  );
}

function NewFolderRow({ onDone, used }) {
  const [name, setName] = useState('');
  const face = faceFor(name || 'mới', used);
  return (
    <form className="side-item side-form" onSubmit={(e) => { e.preventDefault(); onDone(name.trim()); }}>
      <img key={face} className="side-face pop" src={art('f-' + face)} alt="" width="32" height="32" />
      <input autoFocus value={name} onChange={(e) => setName(e.target.value)} placeholder="Tên thư mục" maxLength={120}
        onKeyDown={(e) => { if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); onDone(''); } }} onBlur={() => !name.trim() && onDone('')} aria-label="Tên thư mục mới" />
    </form>
  );
}

// The sidebar on a narrow screen: a modal panel from the left (focus kept inside, Escape or a tap outside closes it).
function Drawer({ onClose, children }) {
  const [closing, exit] = useExit();
  const close = useCallback(() => exit(onClose), [exit, onClose]);
  return (
    <Overlay label="Thư mục và công cụ" className="drawer-overlay" closing={closing} onCancel={close}>
      <div className="drawer">
        <div className="drawer-head">
          <span className="brand"><img src={art('f-happy')} alt="" width="32" height="32" /><span>img<b>.chip</b></span></span>
          <button className="icon-btn press" onClick={close} aria-label="Đóng"><CloseIcon /></button>
        </div>
        {children}
      </div>
    </Overlay>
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
function UploadButton({ className, wrapClassName = '', up, disabled, onDevice, onDrive, children }) {
  const [open, setOpen] = useState(false);
  const trigger = useRef(null);
  if (!onDrive) return <button className={className} aria-label="Tải lên" disabled={disabled} onClick={onDevice}>{children}</button>;
  // Focus the trigger first: the menu item is removed, and the dialog returns focus to whatever opened it.
  const pick = action => () => { trigger.current?.focus(); setOpen(false); action(); };
  return (
    <div className={'menu-wrap ' + wrapClassName} onBlur={(e) => { if (!e.currentTarget.contains(e.relatedTarget)) setOpen(false); }}
      onKeyDown={(e) => { if (e.key === 'Escape' && open) { e.stopPropagation(); setOpen(false); e.currentTarget.querySelector('button').focus(); } }}>
      <button ref={trigger} className={className} aria-label="Tải lên" aria-haspopup="true" aria-expanded={open} disabled={disabled} onClick={() => setOpen(o => !o)}>{children}</button>
      {open && <div className={'menu upload-menu' + (up ? ' up' : '')}>
        <button className="btn press" autoFocus onClick={pick(onDevice)}><UploadIcon /> Từ máy</button>
        <button className="btn press" onClick={pick(onDrive)}><DriveIcon /> Từ Google Drive</button>
      </div>}
    </div>
  );
}

// Bends what is behind the upload button's rim (used by backdrop-filter in .btn-hero.refract).
function GlassFilter() {
  return (
    <svg className="glass-defs" width="0" height="0" aria-hidden="true" focusable="false">
      <filter id="hero-glass" x="0" y="0" width="100%" height="100%" colorInterpolationFilters="sRGB">
        <feTurbulence type="fractalNoise" baseFrequency="0.012 0.05" numOctaves="2" seed="5" result="noise" />
        <feDisplacementMap in="SourceGraphic" in2="noise" scale="18" xChannelSelector="R" yChannelSelector="G" />
      </filter>
    </svg>
  );
}

// The label of the upload button: with HERO_UPLOAD a chrome orb holding the arrow, otherwise the plain icon.
function UploadFace({ label, disabled = false }) {
  if (!HERO_UPLOAD) return <><UploadIcon /> {label}</>;
  return <><span className="hero-glass" aria-hidden="true" /><ChromeOrb disabled={disabled} /><span className="hero-label">{label}</span></>;
}

// The canvas sits under the arrow inside the orb; pointing at the button speeds the bands up.
function ChromeOrb({ disabled }) {
  const canvas = useRef(null);
  const orb = useRef(null);
  const paint = 'orb-arrow-' + useId().replace(/[^\w-]/g, '');
  // Mounted once; the effect below passes later changes of disabled to the running orb.
  useEffect(() => {
    const el = canvas.current;
    orb.current = mountChromeOrb(el, { disabled });
    if (!orb.current) return;
    const button = el.closest('button');
    const fast = () => orb.current?.setSpeed(2.4);
    const slow = () => orb.current?.setSpeed(1);
    button?.addEventListener('pointerenter', fast);
    button?.addEventListener('pointerleave', slow);
    return () => {
      button?.removeEventListener('pointerenter', fast);
      button?.removeEventListener('pointerleave', slow);
      orb.current?.destroy();
      orb.current = null;
    };
  }, []);
  useEffect(() => { orb.current?.setDisabled(disabled); }, [disabled]);
  return (
    <span className="hero-orb" aria-hidden="true">
      <canvas ref={canvas} className="hero-orb-gl" />
      <svg className="hero-orb-icon" viewBox="0 0 24 24">
        <defs>
          <linearGradient id={paint} x1="7" y1="19" x2="17" y2="5" gradientUnits="userSpaceOnUse">
            <stop offset="0" stopColor="#144C99" /><stop offset="1" stopColor="#2B6CF3" />
          </linearGradient>
        </defs>
        <path d="M12 4.2l6.6 7h-4.1V19.5h-5V11.2H5.4z" fill={`url(#${paint})`} />
      </svg>
    </span>
  );
}

function FolderView({ folder, jobs, onBack, onUpload, onRetry, onClear, loading, sortKey, previewOf, refresh, toast, onDeleteFolder, folderDeleting, isMusic, onLink, onDrive, onExport }) {
  const [view, setView] = useState(() => localStorage.getItem('view') || 'grid');
  // «Tất cả / Ảnh / Reels»: starts at «Tất cả» in every folder (the view is keyed by folder).
  const [filter, setFilter] = useState('all');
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
  const counts = filterCounts(folder.items, jobs);
  const visibleItems = folder.items.filter(it => matchesFilter(it, filter));
  const shown = [...jobs.filter(j => matchesFilter(j, filter)).map((j) => ({ k: sortKey(j), j })), ...visibleItems.map((it) => ({ k: sortKey(it), it }))]
    .sort((a, b) => b.k.localeCompare(a.k));
  // A filter hides cards: the selection keeps only what stays in view, so an action never touches a hidden file.
  const changeFilter = next => {
    setFilter(next);
    const keep = new Set(folder.items.filter(it => matchesFilter(it, next)).map(it => it.id));
    setSel(s => new Set([...s].filter(id => keep.has(id))));
  };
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
            <p className="muted folder-stats">{loading ? 'Đang tải…' : folderSummary(folder.items.length, jobs)}</p>
          </div>
        </div>
        <div className="tools">
          {!loading && counts.all > 0 && <div className="filter-wrap"><Segmented small label="Lọc tệp" value={filter} onChange={changeFilter} options={filterOptions(counts)} /></div>}
          <Segmented small label="Kiểu xem" value={view} onChange={setView}
            options={[{ value: 'grid', label: <GridIcon />, ariaLabel: 'Lưới' }, { value: 'list', label: <ListIcon />, ariaLabel: 'Danh sách' }]} />
          {folder.items.length > 0 && (
            <button className={'btn press' + (selecting ? ' active' : '')} onClick={() => (selecting ? exitSelect() : setSelecting(true))}>{selecting ? 'Xong' : 'Chọn'}</button>
          )}
          {!loading && (!folder.items.length && !jobs.length ? (
            <button className="btn danger press" onClick={askDeleteFolder} disabled={folderDeleting} aria-busy={folderDeleting || undefined}><TrashIcon /> {folderDeleting ? 'Đang xoá…' : 'Xoá thư mục'}</button>
          ) : !pending.length && (
            <button className="icon-btn danger press" aria-label={folderDeleting ? 'Đang xoá thư mục' : 'Xoá thư mục'} onClick={askDeleteFolder} disabled={folderDeleting} aria-busy={folderDeleting || undefined}><TrashIcon /></button>
          ))}
          {onLink && <button className="btn press" onClick={onLink}>Nhập từ link</button>}
          <input ref={input} type="file" accept={mediaAccept(isMusic)} multiple hidden onChange={(e) => { onUpload(e.target.files); e.target.value = ''; }} />
        </div>
      </div>

      {selecting && (
        <div className="select-row">
          <CheckAll total={visibleItems.length} chosen={sel.size} onChange={(all) => setSel(all ? new Set(visibleItems.map((i) => i.id)) : new Set())} />
          <span className="muted">{sel.size} / {visibleItems.length} tệp</span>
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
          {!shown.length && <p className="muted filter-empty">Không có tệp nào trong mục này.</p>}
          {shown.map(({ j, it }, i) => (j ? <JobCard key={j.id} job={j} preview={previewOf(j)} isMusic={isMusic} onRetry={onRetry} onClear={onClear} /> : (
            <ThumbCard key={it.id} item={it} i={i} enter={firstItems.current?.has(it.id)} selecting={selecting} checked={sel.has(it.id)}
              onClick={() => (selecting ? toggle(it.id) : setPreview(it))} onCheck={() => { setSelecting(true); toggle(it.id); }}
              onDownload={() => download([it])} onRename={() => setModal({ type: 'rename', items: [it] })} onDelete={() => setModal({ type: 'delete', items: [it] })} />
          )))}
        </div>
      )}

      {!sel.size && !modal && !preview && !drag && toBody(
        <UploadButton className={UPLOAD_CLASS + ' upload-mobile'} wrapClassName="upload-mobile-wrap" up onDevice={() => input.current.click()} onDrive={onDrive}>
          <UploadFace label="Tải lên" />
        </UploadButton>
      )}
      {toBody(<div className={'bulk-bar' + (selecting && sel.size ? ' show' : '')} aria-hidden={!(selecting && sel.size)} inert={!(selecting && sel.size)}
        onFocus={(e) => { if (!(selecting && sel.size)) e.target.blur(); }}>
        <span className="bulk-count"><b>{sel.size}</b> đã chọn</span>
        <button className="bulk-clear press hide-sm" onClick={exitSelect}>Bỏ chọn</button>
        <div className="bulk-actions">
          <button className="btn primary press" aria-label={selected.length > 1 ? `Tải ZIP ${selected.length} tệp` : 'Tải về'} onClick={() => download(selected)}
            disabled={zipping} aria-busy={zipping || undefined}><DownloadIcon /> <span className="hide-sm">{selected.length > 1 ? 'Tải ZIP' : 'Tải về'}</span></button>
          {onExport && <button className="btn press wide-only" aria-label="Lên Drive" onClick={() => onExport(selected)}><DriveIcon /> <span className="hide-sm">Lên Drive</span></button>}
          <button className="btn press wide-only" aria-label="Đổi tên" onClick={() => setModal({ type: 'rename', items: selected })}><EditIcon /> <span className="hide-sm">Đổi tên</span></button>
          <button className="btn danger press" aria-label="Xoá" onClick={() => setModal({ type: 'delete', items: selected })}><TrashIcon /> <span className="hide-sm">Xoá</span></button>
          <BulkMore actions={[
            onExport && { label: 'Lên Drive', icon: <DriveIcon />, run: () => onExport(selected) },
            { label: 'Đổi tên', icon: <EditIcon />, run: () => setModal({ type: 'rename', items: selected }) },
            { label: 'Bỏ chọn', icon: <CloseIcon />, run: exitSelect },
          ].filter(Boolean)} />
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

// fit="contain" (videos): the whole frame shows, over a blurred copy of itself, so a vertical Reel keeps its subject.
// The actions that do not fit the selection bar of a phone, in a «…» menu that opens upwards.
function BulkMore({ actions }) {
  const [open, setOpen] = useState(false);
  const trigger = useRef(null);
  const run = action => () => { trigger.current?.focus(); setOpen(false); action(); };
  return (
    <div className="menu-wrap narrow-only" onBlur={(e) => { if (!e.currentTarget.contains(e.relatedTarget)) setOpen(false); }}
      onKeyDown={(e) => { if (e.key === 'Escape' && open) { e.stopPropagation(); setOpen(false); trigger.current?.focus(); } }}>
      <button ref={trigger} className="btn press" aria-label="Thêm thao tác" aria-haspopup="true" aria-expanded={open} onClick={() => setOpen(o => !o)}><DotsIcon /></button>
      {open && <div className="menu up">
        {actions.map((a, i) => <button key={a.label} className="btn press" autoFocus={i === 0} onClick={run(a.run)}>{a.icon} {a.label}</button>)}
      </div>}
    </div>
  );
}

function SmartImg({ src, alt, fit = 'cover' }) {
  const [loaded, setLoaded] = useState(() => ready.has(src));
  const [failed, setFailed] = useState(false);
  return (
    <div className={'thumb-box' + (fit === 'contain' ? ' contain' : '') + (loaded || failed ? '' : ' shimmer')}>
      {fit === 'contain' && !failed && <img src={src} alt="" aria-hidden="true" className={'pic-backdrop' + (loaded ? ' in' : '')} />}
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
        <SmartImg src={item.thumb_url} alt={item.name} fit={item.media === 'video' ? 'contain' : 'cover'} />
        {item.media === 'video' && <span className="dur" aria-hidden="true"><PlayIcon />{formatTime(item.duration)}</span>}
      </button>
      <label className={'check' + (selecting || checked ? ' on' : '')}>
        <input type="checkbox" checked={checked} onChange={onCheck} aria-label={`Chọn ${item.name}`} /><span />
      </label>
      <div className="thumb-info">
        <div className="tname" title={item.name}>{item.name}</div>
        <div className="tmeta">{mediaInfo(item)} · {fmtBytes(item.size)} · {ago(item.created_at)}</div>
        {resultLabels(item).length > 0 && <div className="chips">{resultLabels(item).map((l) => <span key={l.key} className="chip ok" title={l.title}>{l.text}</span>)}</div>}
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

// A file on its way: its own picture (when this device sent it) or its mascot, dimmed, with the real percent or the step on it.
function JobCard({ job, preview, isMusic, onRetry, onClear }) {
  const st = STAGE[job.status];
  const state = cardState(job);
  const [broken, setBroken] = useState(false);
  const pic = preview && !broken;
  // What the file is going through (cleaning, mixing music…), shown under the card when the picture shows a percent.
  const chip = state.tone === 'done' ? 'Xong' : jobLabel({ ...job, stage: undefined, position: undefined });
  return (
    <div className={'thumb-card job ' + job.status}>
      <div className={'thumb-box job-box' + (pic ? ' has-pic' : '')}>
        {pic
          ? <img className="job-pic" src={preview} alt="" onError={() => setBroken(true)} />
          : <img key={st.art} className="job-face" src={art(st.art)} alt="" width="140" height="140" />}
        {state.tone !== 'error' && (
          <div className="job-overlay">
            <span className="job-badge">{state.badge}</span>
            <Bar job={job} />
          </div>
        )}
      </div>
      <div className="thumb-info">
        <div className="tname">{job.name}</div>
        {state.tone === 'error'
          ? <div className="tmeta">{state.label}</div>
          : <div className="tmeta">{fmtBytes(job.size)}{state.percent != null && state.badge !== state.label ? ` · ${state.label}` : ''}</div>}
        {job.hdr && <p className="tmeta">Video HDR sẽ được chuyển sang màu chuẩn để hiển thị đúng trên mạng xã hội.</p>}
        {state.tone === 'error' ? <ErrorActions job={job} isMusic={isMusic} onRetry={onRetry} onClear={onClear} />
          : chip !== state.badge && <div className="chips"><span className={'chip ' + (state.tone === 'done' ? 'ok' : 'info')}>{chip}</span></div>}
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
const PlayIcon = () => <svg width="10" height="10" viewBox="0 0 10 10" aria-hidden="true"><path d="M2 1l7 4-7 4z" fill="currentColor" /></svg>;
const MenuIcon = I(<path d="M4 7h16M4 12h16M4 17h16" />);
const SparkIcon = I(<path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8L12 3zM19 16l.7 1.8 1.8.7-1.8.7L19 21l-.7-1.8-1.8-.7 1.8-.7L19 16z" />);
const MusicIcon = I(<><path d="M9 18V5l11-2v13" /><circle cx="6" cy="18" r="3" /><circle cx="17" cy="16" r="3" /></>);
const ListIcon = I(<path d="M9 6h11M9 12h11M9 18h11M4 6h.01M4 12h.01M4 18h.01" />);
