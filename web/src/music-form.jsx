import { useEffect, useRef, useState } from 'react';
import { request, upload } from './api.js';
import { MediaPlayer } from './media-player.jsx';
import { cueTime } from './media.js';
import { newUploadId } from './unsent.js';

export function MusicForm({ mode, count, status, folderName, destinationName, onAccept, onComplete, onCancel }) {
  const standalone = mode === 'link';
  const [source, setSource] = useState(standalone ? 'link' : mode === 'video' ? 'none' : 'library');
  const [catalog, setCatalog] = useState(null);
  const [selected, setSelected] = useState('');
  const [file, setFile] = useState(null);
  const [url, setUrl] = useState('');
  const [note, setNote] = useState('');
  const [start, setStart] = useState(0);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [parent, setParent] = useState(null);
  const [loadedItem, setLoadedItem] = useState(null);
  const [reload, setReload] = useState(0);
  const [receiving, setReceiving] = useState(0);
  const action = useRef(null);
  const id = useRef(null);
  const player = useRef(null);
  useEffect(() => {
    if (source === 'none' || catalog) return;
    const controller = new AbortController();
    request('music', 'GET', undefined, controller.signal).then(data => {
      if (!controller.signal.aborted) { setCatalog(data); setSelected(old => old || data.items[0]?.id || ''); }
    }).catch(err => { if (!controller.signal.aborted) setError(err.message); });
    return () => controller.abort();
  }, [source, catalog, reload]);
  useEffect(() => () => action.current?.abort(), []);

  // Jobs that finish before the upload response or while the tab sleeps can always be found by import id.
  useEffect(() => {
    if (!parent || loadedItem || standalone || parent.status === 'error') return;
    const controller = new AbortController();
    let timer;
    function importGone() {
      const message = 'Bài vừa nhập không còn trong thư viện.';
      setParent({ ...parent, status: 'error', error: message });
      setError(message);
    }
    async function poll() {
      try {
        let job = parent;
        if (!job.item_id) {
          const { jobs } = await request('jobs?client_upload_id=' + encodeURIComponent(parent.client_upload_id), 'GET', undefined, controller.signal);
          job = jobs.find(entry => entry.id === parent.id);
        }
        if (controller.signal.aborted) return;
        if (!job) { importGone(); return; }
        if (job.status === 'error') { setParent(job); setError(job.error); return; }
        if (job.item_id) {
          const data = await request('music', 'GET', undefined, controller.signal);
          if (controller.signal.aborted) return;
          const item = data.items.find(it => it.id === job.item_id);
          if (!item) { importGone(); return; }
          setError(''); setLoadedItem(item); setCatalog(data); return;
        }
      } catch (err) {
        if (controller.signal.aborted) return;
        setError(err.message);
      }
      timer = setTimeout(poll, 1500);
    }
    poll();
    return () => { clearTimeout(timer); controller.abort(); };
  }, [parent, standalone, loadedItem]);

  function resetImport(change) {
    if (busy) return;
    setParent(null); setLoadedItem(null); setError(''); setStart(0); id.current = null;
    change();
  }
  const track = source === 'library' ? catalog?.items.find(it => it.id === selected) : loadedItem;
  const maxStart = Math.max(0, Math.ceil((track?.duration || 0) * 10) / 10 - 0.1);
  async function perform(previewOnly) {
    if (action.current) return;
    const controller = new AbortController();
    action.current = controller;
    setBusy(true); setReceiving(0); setError('');
    try {
      if (source === 'none') {
        await onComplete({}, {});
        return;
      }
      let choice;
      if (track) choice = { music_item_id: track.id };
      else {
        if (source === 'library') throw new Error('Hãy chọn bài nhạc trong thư viện.');
        if (source === 'link' && (!url.trim() || !note.trim())) throw new Error('Điền link và ghi chú nguồn nhạc.');
        if (source === 'file' && !file) throw new Error('Hãy chọn tệp nhạc.');
        if (parent?.status === 'error') throw new Error(parent.error);
        id.current ??= newUploadId();
        let job = parent;
        if (!job) {
          job = source === 'link'
            ? await request('music/from-url', 'POST', { url: url.trim(), note: note.trim(), client_upload_id: id.current }, controller.signal)
            : await upload(catalog.folder_id, file, setReceiving, status.max_audio_mb * 1024 * 1024, id.current, {}, controller.signal);
          if (controller.signal.aborted) return;
          job = { ...job, client_upload_id: job.client_upload_id || id.current };
          setParent(job); onAccept(job);
        }
        if (job.status === 'error') throw new Error(job.error);
        choice = job.item_id ? { music_item_id: job.item_id } : { music_job_id: job.id };
      }
      if (controller.signal.aborted) return;
      if (!previewOnly) await onComplete(choice, { music_start_s: start });
    } catch (err) {
      if (!controller.signal.aborted) setError(err.message);
    } finally {
      if (!controller.signal.aborted) setBusy(false);
      action.current = null;
    }
  }
  const title = standalone ? 'Thêm nhạc từ link' : mode === 'retry' ? 'Chọn nhạc để thử lại' : 'Tải lên ' + count + ' video';
  const pending = parent && !loadedItem && parent.status !== 'error';
  return <form className="modal music-form" noValidate onSubmit={e => { e.preventDefault(); perform(false); }}>
    <h2>{title}</h2>
    <div className="music-body"><fieldset disabled={busy}>
      {!standalone && <label>Nguồn nhạc<select value={source} onChange={e => resetImport(() => setSource(e.target.value))}>
        {mode === 'video' && <option value="none">Không chọn nhạc</option>}
        <option value="library">Thư mục {folderName}</option><option value="file">Tải tệp nhạc</option>
        {status.ytdlp_enabled && <option value="link">Link Facebook/TikTok</option>}
      </select></label>}
      {mode === 'video' && <p className="tmeta">{source === 'none'
        ? 'Không chọn nhạc: chỉ tách tiếng vào ' + folderName + '.'
        : 'Video lồng nhạc được lưu vào ' + (destinationName || 'thư mục đang mở') + ', tiếng gốc vào ' + folderName + '.'}</p>}
      {source === 'library' && <label>Bài nhạc<select value={selected} onChange={e => { setSelected(e.target.value); setStart(0); }}>
        {!catalog?.items.length && <option value="">{catalog ? 'Thư viện chưa có bài nhạc' : 'Đang tải thư viện…'}</option>}
        {catalog?.items.map(it => <option key={it.id} value={it.id}>{it.name} · {cueTime(it.duration)}</option>)}
      </select></label>}
      {source === 'file' && <label>Tệp nhạc<input type="file" accept="audio/*" onChange={e => resetImport(() => setFile(e.target.files[0] || null))} /></label>}
      {source === 'link' && <><label>Link Facebook hoặc TikTok<input type="url" placeholder="https://…" required value={url} onChange={e => resetImport(() => setUrl(e.target.value))} /></label>
        <label>Ghi chú nguồn<input required value={note} maxLength={500} onChange={e => resetImport(() => setNote(e.target.value))} /></label></>}
      {!standalone && (source === 'file' || source === 'link') && !track && <button className="btn press" type="button" disabled={!catalog || pending} onClick={() => { if (parent?.status === 'error') resetImport(() => {}); else perform(true); }}>{parent?.status === 'error' ? 'Chọn lại nguồn' : 'Nhập để nghe thử'}</button>}
      {!standalone && (source === 'library' || track) && <div className="music-preview">
        {mode !== 'retry' && <label>Bắt đầu từ {cueTime(start)}<input aria-label="Giây bắt đầu" type="range" step="0.1" min="0" max={maxStart} value={start} disabled={!track} onChange={e => setStart(Number(e.target.value))} /></label>}
        {track ? <MediaPlayer key={track.id} playerRef={player} item={track} start={start} />
          : <p className="tmeta player-placeholder">{catalog ? 'Chọn nguồn khác để thêm bài nhạc.' : error ? 'Chưa tải được bài nhạc.' : 'Đang tải bài nhạc…'}</p>}
        <button className="btn press" type="button" disabled={!track} onClick={() => { if (player.current) { player.current.currentTime = start; player.current.play().catch(() => setError('Chưa phát được bài nhạc.')); } }}>Nghe từ {cueTime(start)}</button>
      </div>}
    </fieldset>
    {busy || pending ? <p className="tmeta" role="status">{busy ? (receiving ? 'Đang tải ' + Math.round(receiving * 100) + '%' : 'Đang gửi…') : 'Đang nhập nhạc vào thư viện…'}</p> : null}
    {error && <div className="music-error" role="alert">{error} {!catalog && <button className="btn press" type="button" onClick={() => { setError(''); setReload(n => n + 1); }}>Thử tải lại</button>}</div>}
    </div>
    <div className="modal-actions"><button type="button" className="btn press" onClick={onCancel}>Đóng</button>
      <button className="btn primary press spin-label" aria-busy={busy || undefined} disabled={busy || (source !== 'none' && !catalog) || (source === 'library' && !selected) || (source === 'link' && !status.ytdlp_enabled)}>{standalone ? 'Nhập nhạc' : mode === 'retry' ? 'Thử lại' : source === 'none' ? 'Tách tiếng' : 'Lồng nhạc'}</button></div>
  </form>;
}
