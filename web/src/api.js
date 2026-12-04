const messages = {
  413: 'Tệp vượt quá dung lượng cho phép, không gửi được.',
  415: 'Định dạng hoặc kích thước tệp không được hỗ trợ.',
  503: 'Chưa thể nhận tệp. Hãy kiểm tra cấu hình S3.',
  507: 'Máy chủ không còn đủ dung lượng để nhận tệp.',
};
const offline = 'Không kết nối được với máy chủ. Hãy kiểm tra kết nối và thử lại.';
const signedOut = 'Phiên đăng nhập đã hết. Hãy tải lại trang để đăng nhập lại.';

function responseError(status, body) {
  return Object.assign(new Error(body?.message || messages[status] || 'Máy chủ chưa thể hoàn tất yêu cầu.'), {
    status, code: body?.error,
  });
}

export async function request(path, method = 'GET', data, signal) {
  let response;
  try {
    response = await fetch('/api/' + path, {
      method, signal, redirect: 'manual',
      headers: data ? { 'Content-Type': 'application/json' } : undefined,
      body: data ? JSON.stringify(data) : undefined,
    });
  } catch (error) {
    if (signal?.aborted) throw error;
    throw new Error(offline);
  }
  // Cloudron sends an expired session to its sign-in page; a redirect here means "sign in again", not "offline".
  if (response.type === 'opaqueredirect') throw Object.assign(new Error(signedOut), { code: 'signed_out' });
  if (response.status === 204) return;
  const body = await response.json().catch(() => null);
  if (!response.ok || !body) throw responseError(response.status, body);
  return body;
}

// A server that refuses an oversized upload early may close the connection while the browser is still sending, and a
// proxy then reports 502 or the request simply fails. For a file over the limit that means "too large", not "offline".
export function upload(folderId, file, progress, maxBytes, clientUploadId, fields = {}, signal) {
  const tooLarge = () => maxBytes && file.size > maxBytes;
  return new Promise((resolve, reject) => {
    if (signal?.aborted) { reject(signal.reason); return; }
    const xhr = new XMLHttpRequest();
    const abort = () => xhr.abort();
    signal?.addEventListener('abort', abort, { once: true });
    xhr.onloadend = () => signal?.removeEventListener('abort', abort);
    xhr.open('POST', '/api/folders/' + encodeURIComponent(folderId) + '/uploads?media=1');
    xhr.responseType = 'json';
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) progress(event.loaded / event.total);
    };
    xhr.onerror = xhr.onabort = () => reject(tooLarge() ? responseError(413) : new Error(offline));
    xhr.onload = () => {
      if (xhr.status === 202 && xhr.response?.id) resolve(xhr.response);
      else if (xhr.status === 401 || (xhr.status === 200 && !xhr.response)) reject(Object.assign(new Error(signedOut), { code: 'signed_out' }));
      else if (xhr.status === 502 && tooLarge()) reject(responseError(413));
      else reject(responseError(xhr.status, xhr.response));
    };
    const form = new FormData();
    if (clientUploadId) form.append('client_upload_id', clientUploadId); // before the file: read without buffering it
    for (const [key, value] of Object.entries(fields)) form.append(key, String(value));
    form.append('file', file);
    xhr.send(form);
  });
}

export function subscribe({ connected, poll, ...events }) {
  let stream;
  let fallback;
  function connect() {
    stream = new EventSource('/api/events');
    for (const [type, handler] of Object.entries(events)) {
      stream.addEventListener(type, event => handler(JSON.parse(event.data)));
    }
    stream.onopen = () => {
      clearInterval(fallback);
      fallback = undefined;
      connected();
    };
    stream.onerror = () => {
      if (fallback) return;
      fallback = setInterval(() => {
        poll();
        // CONNECTING retries natively. A terminal HTTP response leaves it CLOSED.
        if (stream.readyState === EventSource.CLOSED) connect();
      }, 2000);
    };
  }
  // Back from the background: Safari suspends a hidden tab (its stream can stay open yet silent) and closes the stream of a
  // page kept in the back-forward cache. Reconnect a closed stream (connected() then reads everything); otherwise read
  // once now, which the caller skips while a read is already running.
  const resume = () => {
    if (document.visibilityState !== 'visible') return;
    if (stream.readyState === EventSource.CLOSED) connect();
    else poll();
  };
  document.addEventListener('visibilitychange', resume);
  window.addEventListener('pageshow', resume);
  connect();
  return () => {
    document.removeEventListener('visibilitychange', resume);
    window.removeEventListener('pageshow', resume);
    clearInterval(fallback);
    stream.close();
  };
}

// Thumbnails already decoded in this page: a card that mounts with one shows it at once, without the loading frame.
export const ready = new Set();

// Decode a thumbnail before its card appears, so a finished job turns into its image without a loading frame.
export function preload(url) {
  if (ready.has(url)) return Promise.resolve();
  const img = new Image();
  img.src = url;
  return img.decode().then(() => { ready.add(url); }, () => {});
}
