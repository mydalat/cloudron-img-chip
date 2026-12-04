// Wording for deleting folders with their images: the confirmation states the numbers, the result says what happened.

export const FOLDERS_PER_REQUEST = 100;

export function confirmText(folders) {
  const images = folders.reduce((n, f) => n + (f.item_count || 0), 0);
  const lost = 'Tệp bị xoá khỏi kho, không khôi phục được.';
  if (folders.length === 1) {
    const name = `«${folders[0].name}»`;
    return {
      title: `Xoá thư mục ${name}?`,
      text: images ? `Xoá thư mục ${name} và ${images} tệp bên trong. ${lost}` : `Thư mục ${name} đang trống. Xoá rồi thì không khôi phục được.`,
    };
  }
  return {
    title: `Xoá ${folders.length} thư mục?`,
    text: images ? `Xoá ${folders.length} thư mục và ${images} tệp bên trong. ${lost}` : `Xoá ${folders.length} thư mục trống. Xoá rồi thì không khôi phục được.`,
  };
}

// result: the merged answers ({deleted, skipped, failed}); nameOf(id) gives a folder's name when one folder is concerned.
export function resultText({ deleted, skipped, failed }, nameOf) {
  const count = (list, reason) => list.filter(x => x.reason === reason).length;
  const parts = [];
  if (deleted.length === 1) parts.push(`Đã xoá thư mục «${nameOf(deleted[0])}»`);
  else if (deleted.length) parts.push(`Đã xoá ${deleted.length} thư mục`);
  const notes = [
    [count(skipped, 'folder_busy'), 'đang có tệp tải lên hoặc đang xử lý, thử lại sau'],
    [count(skipped, 'folder_deleting'), 'đang được xoá ở nơi khác'],
    [count(failed, 's3_error'), 'chưa xoá hết tệp, thử lại sau'],
    [count(failed, 's3_unavailable'), 'chưa xoá được vì kho tệp không phản hồi, thử lại sau'],
    [count(failed, 'timeout'), 'còn tệp chưa xoá, bấm xoá lại để tiếp tục'],
  ];
  for (const [n, what] of notes) if (n) parts.push(`${n} thư mục ${what}`);
  if (!parts.length) parts.push('Thư mục đã được xoá trước đó');
  return { text: parts.join('; '), face: failed.length || count(skipped, 'folder_busy') ? 'dizzy' : 'wink' };
}

// How many of the folders being deleted are still in the list (the server's events can remove them before it answers).
export function stillThere(ids, present) {
  return ids.filter(id => present.has(id)).length;
}

// The notice when the server answers. A delete already announced (its folders vanished first) adds nothing more unless
// some folders were left as they were; a folder already gone is no news then.
export function settleText(result, announced, nameOf) {
  if (!announced) return resultText(result, nameOf);
  const rest = { deleted: [], skipped: result.skipped.filter(s => s.reason !== 'not_found'), failed: result.failed };
  return rest.skipped.length || rest.failed.length ? resultText(rest, nameOf) : null;
}

// Choosing folders. While a delete runs ("deleting" holds its ids) the choice is frozen: nothing can be ticked, untick
// or "select all". Selection mode ends as soon as every folder being deleted has left the list, or with the answer if
// that comes first; a late answer ("done" with the ids it was for) leaves a newer choice alone.
export const idleSelection = { selecting: false, sel: new Set(), deleting: null };

export function selectionReducer(state, action) {
  if (state.deleting && action.type !== 'done' && action.type !== 'keep') return state;
  switch (action.type) {
    case 'start': return { ...state, selecting: true };
    case 'exit': return idleSelection;
    case 'toggle': {
      const sel = new Set(state.sel);
      sel.has(action.id) ? sel.delete(action.id) : sel.add(action.id);
      return { ...state, sel };
    }
    case 'all': return { ...state, sel: new Set(action.ids) };
    case 'keep': { // folders gone elsewhere leave the choice
      if (state.deleting) return stillThere(state.deleting, action.ids) ? state : idleSelection;
      const kept = [...state.sel].filter(id => action.ids.has(id));
      return kept.length === state.sel.size ? state : { ...state, sel: new Set(kept) };
    }
    case 'delete': return { ...state, deleting: action.ids };
    case 'done': return state.deleting && state.deleting.join() === action.ids.join() ? idleSelection : state;
    default: return state;
  }
}
