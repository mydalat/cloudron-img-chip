// The built CSS must work on Safari/iOS 15 (older iPhones used by staff). Builds the app into a temporary folder and
// rejects syntax those browsers drop: a media query in range form, :has(), and dvh/svh/lvh without a vh fallback.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readdirSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { build } from 'vite';

export function problems(css) {
  const found = [];
  for (const m of css.matchAll(/@(media|container)([^{]*)\{/g)) {
    if (/[<>]/.test(m[2])) found.push(`range query: @${m[1]}${m[2].trimEnd()}`);
  }
  if (css.includes(':has(')) found.push(':has() selector');
  // Each rule body: a dynamic viewport unit needs the same property earlier with a fallback value.
  for (const m of css.matchAll(/\{([^{}]*)\}/g)) {
    const seen = new Set();
    for (const decl of m[1].split(';')) {
      const at = decl.indexOf(':');
      if (at < 0) continue;
      const prop = decl.slice(0, at).trim();
      if (/\d[dsl]vh/.test(decl) && !seen.has(prop)) found.push(`no fallback: ${decl.trim()}`);
      seen.add(prop);
    }
  }
  return found;
}

test('the checker catches what older Safari drops', () => {
  assert.deepEqual(problems('@media (width<=720px){a{b:c}}'), ['range query: @media (width<=720px)']);
  assert.deepEqual(problems('a:has(.b){c:d}'), [':has() selector']);
  assert.deepEqual(problems('a{min-height:100dvh}'), ['no fallback: min-height:100dvh']);
  assert.deepEqual(problems('@media (max-width:720px){a{min-height:100vh;min-height:100dvh}}'), []);
});

test('the production CSS has none of it', async () => {
  const out = mkdtempSync(join(tmpdir(), 'img-chip-build-'));
  try {
    await build({ root: fileURLToPath(new URL('..', import.meta.url)), logLevel: 'silent', build: { outDir: out, emptyOutDir: true } });
    const assets = join(out, 'assets');
    const css = readdirSync(assets).filter(f => f.endsWith('.css')).map(f => readFileSync(join(assets, f), 'utf8')).join('\n');
    assert.ok(css.length > 1000, 'no CSS was built');
    assert.deepEqual(problems(css), []);
  } finally {
    rmSync(out, { recursive: true, force: true });
  }
});
