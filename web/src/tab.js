// Who this tab is, and which tabs are open.
//
// The id lives in sessionStorage, so it survives a reload of the same tab. Each tab holds a Web Lock named after its id
// for as long as it lives; the browser releases it when the tab closes or reloads. A duplicated tab copies
// sessionStorage, finds its id's lock held by the original, and takes a new id.

export const LOCK_PREFIX = 'imgchip-tab-';
const KEY = 'img.tab';

export async function openTab(session, locks, makeId) {
  let id = null;
  try { id = session.getItem(KEY); } catch { /* ignore */ }
  if (locks) {
    const { held = [] } = await locks.query();
    if (!id || held.some(l => l.name === LOCK_PREFIX + id)) id = makeId();
    locks.request(LOCK_PREFIX + id, () => new Promise(() => {})); // held until the tab goes away
  } else if (!id) {
    id = makeId();
  }
  try { session.setItem(KEY, id); } catch { /* ignore */ }
  return id;
}

/** Ids of the tabs open right now, or null when the browser has no Web Locks. */
export async function liveTabs(locks) {
  if (!locks) return null;
  const { held = [], pending = [] } = await locks.query();
  return new Set([...held, ...pending].map(l => l.name).filter(n => n?.startsWith(LOCK_PREFIX)).map(n => n.slice(LOCK_PREFIX.length)));
}
