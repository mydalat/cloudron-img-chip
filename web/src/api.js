const messages = {
  413: 'Ảnh vượt quá dung lượng cho phép.',
  415: 'Tệp không phải ảnh được hỗ trợ hoặc vượt quá 25 megapixel.',
  503: 'Chưa thể nhận ảnh. Hãy kiểm tra cấu hình S3.',
  507: 'Máy chủ không còn đủ dung lượng để nhận ảnh.',
};
const offline = 'Không kết nối được với máy chủ. Hãy kiểm tra kết nối và thử lại.';

function responseError(status, body) {
  return Object.assign(new Error(body?.message || messages[status] || 'Máy chủ chưa thể hoàn tất yêu cầu.'), {
    status, code: body?.error,
  });
}

export async function request(path, method = 'GET', data, signal) {
  let response;
  try {
    response = await fetch('/api/' + path, {
      method, signal,
      headers: data ? { 'Content-Type': 'application/json' } : undefined,
      body: data ? JSON.stringify(data) : undefined,
    });
  } catch (error) {
    if (signal?.aborted) throw error;
    throw new Error(offline);
  }
  if (response.status === 204) return;
  const body = await response.json().catch(() => null);
  if (!response.ok || !body) throw responseError(response.status, body);
  return body;
}

export function upload(folderId, file, progress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', '/api/folders/' + encodeURIComponent(folderId) + '/uploads');
    xhr.responseType = 'json';
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) progress(event.loaded / event.total);
    };
    xhr.onerror = xhr.onabort = () => reject(new Error(offline));
    xhr.onload = () => {
      if (xhr.status === 202 && xhr.response?.id) resolve(xhr.response);
      else reject(responseError(xhr.status, xhr.response));
    };
    const form = new FormData();
    form.append('file', file);
    xhr.send(form);
  });
}
