import { useEffect, useRef, useState } from 'react';
import { request } from './api.js';
import { mediaLabel, rowNote, sizeLabel } from './drive.js';
import { exportPlan } from './drive-export.js';
import { appendPage, canImport, collectAll, emptySelection, importLabel, listPath, placeKey, placeState, setAll, sharedChoice, toggle }
  from './shared-drive.js';

const Svg = (d) => function Icon() { return <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{d}</svg>; };
const BackIcon = Svg(<path d="M15 18l-6-6 6-6" />);
const NextIcon = Svg(<path d="M9 6l6 6-6 6" />);
const FolderIcon = Svg(<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" />);
const DriveIcon = Svg(<path d="M7 18h10.5a4 4 0 0 0 .4-7.98A6 6 0 0 0 6.2 9.2 4.5 4.5 0 0 0 7 18z" />);
const FileIcon = Svg(<><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z" /><path d="M14 3v5h5" /></>);

function Thumb({ item }) {
  const [broken, setBroken] = useState(false);
  const Icon = item.media === 'folder' ? FolderIcon : FileIcon;
  return <span className="drive-thumb" aria-hidden="true"><Icon />
    {item.thumb && !broken && <img src={'/api/drive/thumb/' + encodeURIComponent(item.id)} alt="" width="40" height="40" loading="lazy"
      decoding="async" onError={() => setBroken(true)} />}
  </span>;
}

// Browse the Shared Drives shared with the app's service account: drives, then folders (breadcrumb, back), a name
// search across the drive, and ticks that survive moving between folders. The server downloads what is chosen.
// destination: choosing where files go up instead ({ count, kinds, folders, defaults, max, onSend(place) }): folders only, no
// ticks; the folder open is the destination, the list of drives stands for the default folders.
export function SharedDrivePicker({ folderId, onChoose, onCancel, destination }) {
  const [drives, setDrives] = useState(null);
  const [maxFiles, setMaxFiles] = useState(Infinity);
  // null: the list of drives; else { drive: {id, name}, folder: '' | id, trail: the folders above and including it, or
  // null when opened from a search (the server's breadcrumb fills it in) }
  const [place, setPlace] = useState(null);
  const [query, setQuery] = useState('');
  const [search, setSearch] = useState('');
  const [list, setList] = useState({ items: [], next: '', crumbs: [], loading: false, error: '' });
  const [sel, setSel] = useState(emptySelection);
  const [selecting, setSelecting] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const loader = useRef(null);
  const scroller = useRef(null);
  const sentinel = useRef(null);
  const back = useRef(null);
  const moved = useRef(false);
  const crumbs = useRef(null);
  const choice = sharedChoice(sel.chosen, maxFiles);
  const key = place && placeKey({ drive: place.drive.id, folder: place.folder, query: search });
  const here = placeState(sel, list.items, key, Boolean(list.next));
  const pickFolder = Boolean(destination);
  const trailNow = place?.trail || [];
  const target = place && { drive: place.drive.id, folder: place.folder,
    name: place.folder ? trailNow.at(-1)?.name || list.crumbs.at(-1)?.name || '…' : place.drive.name };
  const plan = pickFolder && exportPlan({ ...destination, place: target, busy });
  const ready = pickFolder ? plan.ready : canImport(choice, { busy, selecting });

  useEffect(() => {
    const controller = new AbortController();
    request('drive/drives', 'GET', undefined, controller.signal)
      .then(data => { setDrives(data.drives); setMaxFiles(data.max_files || Infinity); })
      .catch(err => { if (!controller.signal.aborted) { setDrives([]); setError(err.message); } });
    return () => { controller.abort(); loader.current?.abort(); };
  }, []);

  useEffect(() => {
    const timer = setTimeout(() => setSearch(query.trim()), 300);
    return () => clearTimeout(timer);
  }, [query]);

  async function load(page) {
    if (!place) return;
    loader.current?.abort();
    const controller = new AbortController();
    loader.current = controller;
    setSelecting(false);
    setList(prev => ({ ...(page ? prev : { items: [], next: '', crumbs: [] }), loading: true, error: '' }));
    try {
      const data = await request(listPath({ drive: place.drive.id, folder: place.folder, query: search, page,
        into: pickFolder ? '' : folderId, foldersOnly: pickFolder }), 'GET', undefined, controller.signal);
      setList(prev => ({ items: page ? appendPage(prev.items, data.items) : data.items, next: data.next,
        crumbs: page || search ? prev.crumbs : data.breadcrumb, loading: false, error: '' }));
      if (!page && !search && !place.trail) setPlace(p => (p === place ? { ...p, trail: data.breadcrumb } : p));
    } catch (err) {
      if (!controller.signal.aborted) setList(prev => ({ ...prev, loading: false, error: err.message, errorCode: err.code }));
    }
  }

  useEffect(() => {
    if (!place) { loader.current?.abort(); setSelecting(false); setList({ items: [], next: '', crumbs: [], loading: false, error: '' }); return; }
    scroller.current?.scrollTo?.(0, 0);
    load('');
  }, [place?.drive.id, place?.folder, search]); // eslint-disable-line react-hooks/exhaustive-deps

  // The next page loads when its marker scrolls into view (the «Tải thêm» button does the same by keyboard).
  useEffect(() => {
    const marker = sentinel.current;
    if (!marker || !list.next || list.loading || typeof IntersectionObserver === 'undefined') return;
    const watcher = new IntersectionObserver(entries => { if (entries.some(e => e.isIntersecting)) load(list.next); },
      { root: scroller.current, rootMargin: '160px' });
    watcher.observe(marker);
    return () => watcher.disconnect();
  }, [list.next, list.loading]); // eslint-disable-line react-hooks/exhaustive-deps

  // Moving between places removes the button that was pressed: keep the keyboard on the back button (or the first drive).
  useEffect(() => {
    if (!moved.current) return;
    moved.current = false;
    (back.current || scroller.current?.querySelector('button'))?.focus();
  }, [place, drives]);

  // The breadcrumb is one line that scrolls sideways; the current place (its end) stays in view.
  useEffect(() => {
    const nav = crumbs.current;
    if (nav) nav.scrollLeft = nav.scrollWidth;
  }, [place, search]);

  function go(next) {
    moved.current = true;
    setQuery('');
    setSearch('');
    setPlace(next);
  }

  const trail = place?.trail || [];
  // Into a folder of the list: its trail is known at once (no waiting for the server, back is never a level off).
  const open = folder => go({ drive: place.drive, folder: folder.id, trail: search ? null : [...trail, { id: folder.id, name: folder.name }] });
  const toCrumb = i => go({ drive: place.drive, folder: i < 0 ? '' : trail[i].id, trail: trail.slice(0, i + 1) });

  function up() {
    if (search || query) { setQuery(''); setSearch(''); return; }
    if (place?.folder) toCrumb(trail.length - 2);
    else go(null);
  }

  // «Chọn tất cả»: on also covers the pages not loaded yet (they are fetched first, the list shows them too); import
  // waits until they are ticked. Off drops every file chosen in this place, shown or not.
  async function tickAll(on) {
    if (!on || !list.next) { setSel(s => setAll(s, list.items, on, key, true)); return; }
    loader.current?.abort();
    const controller = new AbortController();
    loader.current = controller;
    setSelecting(true);
    setList(prev => ({ ...prev, loading: true, error: '' }));
    const fetchPage = page => request(listPath({ drive: place.drive.id, folder: place.folder, query: search, page, into: folderId }),
      'GET', undefined, controller.signal);
    try {
      const all = await collectAll(fetchPage, list.items, list.next, maxFiles);
      if (controller.signal.aborted) return;
      setList(prev => ({ ...prev, items: all.items, next: all.next, loading: false }));
      setSel(s => setAll(s, all.items, true, key, !all.next));
    } catch (err) {
      if (!controller.signal.aborted) setList(prev => ({ ...prev, loading: false, error: err.message, errorCode: err.code }));
    } finally {
      if (loader.current === controller) setSelecting(false);
    }
  }

  async function submit() {
    if (!ready) return;
    setBusy(true); setError('');
    try {
      if (pickFolder) await destination.onSend(target);
      else await onChoose({ source: 'shared', file_ids: choice.ids, videos: choice.videos, count: choice.count });
    } catch (err) {
      setError(err.message);
      setBusy(false);
    }
  }

  const where = !place ? (pickFolder ? 'Hoặc chọn thư mục khác' : 'Chọn một Shared Drive') : search ? 'Kết quả tìm «' + search + '»' : (place.folder && trail.at(-1)?.name) || place.drive.name;
  return <form className="drive-pane" noValidate aria-busy={busy} onSubmit={e => { e.preventDefault(); submit(); }}>
    <div className="music-body drive-browse">
      {place && <div className="drive-bar">
        <button type="button" ref={back} className="icon-btn press" onClick={up}
          aria-label={search || query ? 'Bỏ tìm kiếm' : 'Lên một cấp'}><BackIcon /></button>
        <nav className="drive-crumbs" ref={crumbs} aria-label="Vị trí trong Shared Drive"><ol>
          <li><button type="button" onClick={() => go(null)}>Shared Drive</button></li>
          <li>{place.folder || search ? <button type="button" onClick={() => toCrumb(-1)}>{place.drive.name}</button>
            : <span aria-current="location">{place.drive.name}</span>}</li>
          {!search && place.folder && trail.map((c, i) => <li key={c.id}>{i < trail.length - 1
            ? <button type="button" onClick={() => toCrumb(i)}>{c.name}</button>
            : <span aria-current="location">{c.name}</span>}</li>)}
          {search && <li><span aria-current="location">Tìm «{search}»</span></li>}
        </ol></nav>
      </div>}
      {place && <input type="search" className="drive-search" enterKeyHint="search" aria-label={'Tìm theo tên trong ' + place.drive.name}
        placeholder={'Tìm trong ' + place.drive.name} value={query} onChange={e => setQuery(e.target.value)}
        onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); setSearch(query.trim()); } }} />}
      <div className="drive-list">
        <div className="drive-head">
          <span className="drive-title" title={where}>{where}</span>
          {!pickFolder && here.files > 0 && <label className="check-all" aria-busy={list.loading}><span className="check"><input type="checkbox" checked={here.all}
            ref={el => { if (el) el.indeterminate = here.some; }}
            disabled={list.loading} onChange={e => tickAll(e.target.checked)} /><span /></span>Chọn tất cả{search ? '' : ' trong thư mục'}</label>}
        </div>
        <ul ref={scroller} aria-label={where} aria-busy={list.loading || drives === null}>
          {!place && drives === null && <li className="drive-empty" role="status">Đang tải danh sách Shared Drive…</li>}
          {!place && drives?.length === 0 && !error && <li className="drive-empty">Chưa có Shared Drive nào được chia sẻ cho app.</li>}
          {!place && drives?.map(d => <li key={d.id} className="drive-row">
            <button type="button" className="drive-open" onClick={() => go({ drive: d, folder: '', trail: [] })}>
              <span className="drive-thumb" aria-hidden="true"><DriveIcon /></span>
              <span className="drive-name"><span className="drive-file" title={d.name}>{d.name}</span><span className="tmeta">Shared Drive</span></span>
              <NextIcon />
            </button>
          </li>)}
          {place && list.items.map(it => it.media === 'folder'
            ? <li key={it.id} className="drive-row">
              <button type="button" className="drive-open" onClick={() => open(it)}>
                <Thumb item={it} />
                <span className="drive-name"><span className="drive-file" title={it.name}>{it.name}</span><span className="tmeta">Thư mục</span></span>
                <NextIcon />
              </button>
            </li>
            : <li key={it.id} className={'drive-row' + (it.supported ? '' : ' off') + (sel.chosen.has(it.id) ? ' picked' : '')}>
              <label>
                <span className="check on"><input type="checkbox" disabled={!it.supported} checked={sel.chosen.has(it.id)}
                  onChange={() => setSel(s => toggle(s, it, key))} /><span /></span>
                <Thumb item={it} />
                <span className="drive-name"><span className="drive-file" title={it.name}>{it.name}</span>
                  <span className="tmeta">{[mediaLabel(it), sizeLabel(it.size), rowNote(it)].filter(Boolean).join(' · ')}</span></span>
              </label>
            </li>)}
          {place && !list.loading && !list.error && !list.items.length && <li className="drive-empty">{pickFolder
            ? (search ? 'Không có thư mục nào khớp.' : 'Không có thư mục con. Bấm nút bên dưới để đưa tệp vào đây.')
            : search ? 'Không có tệp nào khớp.' : 'Thư mục trống.'}</li>}
          {place && list.loading && <li className="drive-empty" role="status">Đang tải…</li>}
          {list.error && <li className="drive-empty"><span className="music-error" role="alert">{list.error}</span>
            <button type="button" className="btn press" onClick={() => load(list.items.length && list.next && list.errorCode !== 'gdrive_bad_request' ? list.next : '')}>Thử lại</button></li>}
          {place && list.next && !list.loading && !list.error && <li ref={sentinel} className="drive-more">
            <button type="button" className="btn press" onClick={() => load(list.next)}>Tải thêm</button></li>}
        </ul>
      </div>
      {pickFolder ? <div className="drive-count-row">
        <div className="drive-count" aria-live="polite">
          {/* A refused send says it below on its own: the same reason is not shown twice. */}
          {plan.lines.filter(l => !(error && l.error)).map(l => <p key={l.text} className={l.error ? 'music-error' : 'tmeta'}>{l.text}</p>)}
          {!plan.lines.length && place && <p className="tmeta">{destination.folders
            ? 'Tệp sẽ vào thư mục đang mở, trong một thư mục con cùng tên với mỗi thư mục của app.' : 'Tệp sẽ vào thư mục đang mở.'}</p>}
          {plan.note && !error && <p className="music-error">{plan.note}</p>}
        </div>
        {place && (destination.defaults?.image?.name || destination.defaults?.video?.name)
          && <button type="button" className="btn press drive-clear" onClick={() => go(null)}>Dùng thư mục mặc định</button>}
      </div> : <div className="drive-count-row">
        <p className="tmeta drive-count" aria-live="polite">{selecting ? 'Đang chọn tất cả tệp trong thư mục…' : choice.count
          ? 'Đã chọn ' + choice.count + ' tệp' + (choice.videos ? ', có ' + choice.videos + ' video: bước sau chọn nhạc để lồng hoặc chỉ tách tiếng.' : '.')
          : 'Chưa chọn tệp nào. Lựa chọn được giữ khi đổi thư mục.'}</p>
        {choice.count > 0 && !selecting && <button type="button" className="btn press drive-clear" onClick={() => setSel(emptySelection())}>Bỏ chọn hết</button>}
      </div>}
      {!pickFolder && choice.tooMany && <p className="music-error" role="alert">Mỗi lần nhập tối đa {maxFiles} tệp, hãy bỏ chọn bớt.</p>}
      {error && <p className="music-error" role="alert">{error}</p>}
    </div>
    <div className="modal-actions"><button type="button" className="btn press" onClick={onCancel}>Đóng</button>
      <button className="btn primary press spin-label" aria-busy={busy || undefined} disabled={!ready}>{pickFolder ? plan.label : busy ? 'Đang gửi…' : selecting ? 'Đang chọn…' : importLabel(choice)}</button></div>
  </form>;
}
