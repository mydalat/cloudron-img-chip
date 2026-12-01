import assert from 'node:assert/strict';
import { test } from 'node:test';
import { LOCK_PREFIX, liveTabs, openTab } from './tab.js';

function fakeLocks() {
  const held = new Set();
  return {
    held,
    query: async () => ({ held: [...held].map(name => ({ name })), pending: [] }),
    request: (name, fn) => { held.add(name); return fn(); },
  };
}
const session = (id = null) => { const m = new Map(id ? [['img.tab', id]] : []); return { getItem: k => m.get(k) ?? null, setItem: (k, v) => m.set(k, v) }; };

test('a tab keeps its id across a reload and holds its lock', async () => {
  const locks = fakeLocks();
  assert.equal(await openTab(session('abc'), locks, () => 'new'), 'abc');
  assert.ok(locks.held.has(LOCK_PREFIX + 'abc'));
});

test('a duplicated tab whose id is held by the original takes a new id', async () => {
  const locks = fakeLocks();
  locks.held.add(LOCK_PREFIX + 'abc');
  assert.equal(await openTab(session('abc'), locks, () => 'dup'), 'dup');
});

test('open tabs come from the held locks; without Web Locks there is no answer', async () => {
  const locks = fakeLocks();
  locks.held.add(LOCK_PREFIX + 't1');
  locks.held.add('some-other-lock');
  assert.deepEqual([...await liveTabs(locks)], ['t1']);
  assert.equal(await liveTabs(undefined), null);
  assert.equal(await openTab(session(), undefined, () => 'fresh'), 'fresh');
});
