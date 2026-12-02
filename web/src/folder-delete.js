// Wording for deleting folders with their images: the confirmation states the numbers, the result says what happened.

export const FOLDERS_PER_REQUEST = 100;

export function confirmText(folders) {
  const images = folders.reduce((n, f) => n + (f.item_count || 0), 0);
  const lost = 'Ảnh bị xoá khỏi kho, không khôi phục được.';
  if (folders.length === 1) {
    const name = `«${folders[0].name}»`;
    return {
      title: `Xoá thư mục ${name}?`,
      text: images ? `Xoá thư mục ${name} và ${images} ảnh bên trong. ${lost}` : `Thư mục ${name} đang trống. Xoá rồi thì không khôi phục được.`,
    };
  }
  return {
    title: `Xoá ${folders.length} thư mục?`,
    text: images ? `Xoá ${folders.length} thư mục và ${images} ảnh bên trong. ${lost}` : `Xoá ${folders.length} thư mục trống. Xoá rồi thì không khôi phục được.`,
  };
}

// result: the merged answers ({deleted, skipped, failed}); nameOf(id) gives a folder's name when one folder is concerned.
export function resultText({ deleted, skipped, failed }, nameOf) {
  const busy = skipped.filter(s => s.reason === 'folder_busy').length;
  const parts = [];
  if (deleted.length === 1) parts.push(`Đã xoá thư mục «${nameOf(deleted[0])}»`);
  else if (deleted.length) parts.push(`Đã xoá ${deleted.length} thư mục`);
  if (busy) parts.push(`${busy} thư mục đang có ảnh tải lên hoặc đang xử lý, thử lại sau`);
  if (failed.length) parts.push(`${failed.length} thư mục chưa xoá hết ảnh, thử lại sau`);
  if (!parts.length) parts.push('Thư mục đã được xoá trước đó');
  return { text: parts.join('; '), face: busy || failed.length ? 'dizzy' : 'wink' };
}
