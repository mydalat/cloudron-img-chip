import { useEffect, useRef, useState } from 'react';
import { request } from './api.js';
import { choiceState, cleanLink, initialChoice, mediaLabel, rowNote, sizeLabel as size, submitLabel } from './drive.js';
import { Segmented } from './segmented.jsx';
import { SharedDrivePicker } from './shared-drive-picker.jsx';

const TABS = [{ value: 'link', label: 'Dán link' }, { value: 'shared', label: 'Shared Drive' }];

// «Từ Google Drive»: a public link (API key) or the Shared Drives shared with the app's service account. A source the
// server is not configured for says so instead of its form.
export function DriveForm({ linkEnabled, sharedEnabled, ...props }) {
  const [tab, setTab] = useState(linkEnabled || !sharedEnabled ? 'link' : 'shared');
  const enabled = tab === 'link' ? linkEnabled : sharedEnabled;
  return <div className={'modal music-form drive-form' + (tab === 'shared' ? ' drive-shared' : '')}>
    <h2>Tải từ Google Drive</h2>
    <Segmented label="Nguồn Google Drive" value={tab} onChange={setTab} options={TABS} />
    {!enabled ? <div className="drive-pane">
      <div className="music-body"><p className="tmeta drive-off" role="status">{tab === 'link' ? 'Chưa cấu hình link Google Drive.' : 'Chưa cấu hình Shared Drive.'}</p></div>
      <div className="modal-actions"><button type="button" className="btn press" onClick={props.onCancel}>Đóng</button></div>
    </div> : tab === 'link' ? <LinkForm {...props} /> : <SharedDrivePicker {...props} />}
  </div>;
}

// Paste a public Drive link, look at what it holds, choose, then hand the choice to the app (which asks for music when
// videos are in it). Nothing is downloaded by the browser: the server fetches each file.
function LinkForm({ folderId, folderName, onChoose, onCancel }) {
  const [url, setUrl] = useState('');
  const [listing, setListing] = useState(null);
  const [chosen, setChosen] = useState(new Set());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const action = useRef(null);
  useEffect(() => () => action.current?.abort(), []);
  const state = choiceState(listing, chosen);

  async function inspect() {
    const link = cleanLink(url);
    if (!link) { setError('Dán link Google Drive vào ô trên.'); return; }
    action.current?.abort();
    const controller = new AbortController();
    action.current = controller;
    setBusy(true); setError(''); setListing(null);
    try {
      const data = await request('folders/' + encodeURIComponent(folderId) + '/drive/inspect', 'POST', { url: link }, controller.signal);
      if (controller.signal.aborted) return;
      setListing({ ...data, url: link });
      setChosen(initialChoice(data));
    } catch (err) {
      if (!controller.signal.aborted) setError(err.message);
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  async function submit() {
    if (!listing) { await inspect(); return; }
    if (!state.count || state.tooMany) return;
    setBusy(true); setError('');
    try {
      await onChoose({ url: listing.url, file_ids: listing.kind === 'folder' ? state.ids : undefined, videos: state.videos, count: state.count });
    } catch (err) {
      setError(err.message);
      setBusy(false);
    }
  }

  const toggle = id => setChosen(prev => { const next = new Set(prev); if (next.has(id)) next.delete(id); else next.add(id); return next; });
  const single = listing?.kind === 'file' ? listing.items[0] : null;
  return <form className="drive-pane" noValidate aria-busy={busy} onSubmit={e => { e.preventDefault(); submit(); }}>
    <div className="music-body">
      <fieldset disabled={busy}>
        <label>Link tệp hoặc thư mục<input type="url" inputMode="url" autoFocus placeholder="https://drive.google.com/…" value={url}
          onChange={e => { setUrl(e.target.value); setListing(null); setError(''); }} /></label>
        <p className="tmeta">Đặt quyền chia sẻ «Bất kỳ ai có đường liên kết». Thư mục chỉ nhập một cấp, tệp vào «{folderName}».</p>
        {listing && !single && <div className="drive-list" role="group" aria-label={'Tệp trong thư mục ' + listing.name}>
          <div className="drive-head">
            <span className="drive-title" title={listing.name}>{listing.name || 'Thư mục'}</span>
            {state.supported > 0 && <label className="check-all"><span className="check"><input type="checkbox"
              checked={state.count === state.supported} ref={el => { if (el) el.indeterminate = state.count > 0 && state.count < state.supported; }}
              onChange={e => setChosen(e.target.checked ? initialChoice(listing) : new Set())} /><span /></span>Chọn tất cả</label>}
          </div>
          {!listing.items.length && <p className="tmeta">Thư mục trống hoặc chưa để công khai.</p>}
          <ul>{listing.items.map(it => <li key={it.id} className={'drive-row' + (it.supported ? '' : ' off')}>
            <label>
              <span className="check on"><input type="checkbox" disabled={!it.supported} checked={it.supported && chosen.has(it.id)} onChange={() => toggle(it.id)} /><span /></span>
              <span className="drive-name"><span className="drive-file" title={it.name}>{it.name}</span><span className="tmeta">{[mediaLabel(it), size(it.size), rowNote(it)].filter(Boolean).join(' · ')}</span></span>
            </label>
          </li>)}</ul>
          {listing.truncated && <p className="tmeta">Thư mục có nhiều tệp hơn số hiển thị; chỉ những tệp trên được nhập.</p>}
        </div>}
        {single && <div className={'drive-row drive-single' + (single.supported ? '' : ' off')}>
          <span className="drive-name"><span className="drive-file" title={single.name}>{single.name}</span><span className="tmeta">{[mediaLabel(single), size(single.size), single.reason ? '' : rowNote(single)].filter(Boolean).join(' · ')}</span></span>
          {single.reason && <p className="music-error" role="alert">{single.reason}</p>}
        </div>}
      </fieldset>
      {busy && <p className="tmeta" role="status">{listing ? 'Đang gửi…' : 'Đang đọc link…'}</p>}
      {listing && state.tooMany && <p className="music-error" role="alert">Mỗi lần nhập tối đa {listing.max_files} tệp, hãy bỏ chọn bớt.</p>}
      {listing && state.videos > 0 && !state.tooMany && <p className="tmeta">Có {state.videos} video: bước sau chọn nhạc để lồng hoặc chỉ tách tiếng.</p>}
      {error && <p className="music-error" role="alert">{error}</p>}
    </div>
    <div className="modal-actions"><button type="button" className="btn press" onClick={onCancel}>Đóng</button>
      <button className="btn primary press" disabled={busy || (listing && (!state.count || state.tooMany))}>{listing ? submitLabel(state) : 'Xem trước'}</button></div>
  </form>;
}
