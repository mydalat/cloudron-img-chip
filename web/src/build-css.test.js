// The build must work on Safari/iOS 15.4 (older iPhones used by staff). Builds the app into a temporary folder and rejects
// what those browsers drop: in CSS a media or container query in range form, @container, nesting, color-mix(), :has(), and
// dvh/svh/lvh without a vh fallback; in JS a regular expression lookbehind.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readdirSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { build } from 'vite';

export function lookbehinds(js) {
  return [...js.matchAll(/\(\?<[=!]/g)].map(m => m[0]);
}

export function problems(css) {
  const found = [];
  for (const m of css.matchAll(/@(media|container)([^{]*)\{/g)) {
    if (/[<>]/.test(m[2])) found.push(`range query: @${m[1]}${m[2].trimEnd()}`);
  }
  if (css.includes(':has(')) found.push(':has() selector');
  if (css.includes('@container')) found.push('@container');
  if (css.includes('color-mix(')) found.push('color-mix()');
  // Nesting: a block opened inside a style rule (at-rules such as @media or @starting-style may hold rules).
  const open = [];
  let prelude = '';
  for (const ch of css) {
    if (ch === '{') {
      if (open.length && !open.at(-1).startsWith('@')) found.push(`nested rule: ${prelude.trim()}`);
      open.push(prelude.trim());
      prelude = '';
    } else if (ch === '}') { open.pop(); prelude = ''; } else if (ch === ';') prelude = ''; else prelude += ch;
  }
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
  assert.deepEqual(problems('a{color:red;&:hover{color:blue}}'), ['nested rule: &:hover']);
  assert.deepEqual(problems('@starting-style{.t{opacity:0}}'), []);
  assert.deepEqual(problems('a{color:color-mix(in srgb,red,blue)}'), ['color-mix()']);
  assert.deepEqual(problems('@container (min-width:1px){a{b:c}}'), ['@container']);
  assert.deepEqual(lookbehinds('x.replace(/(?<=a)b/,"")'), ['(?<=']);
});

test('the production build has none of it', async () => {
  const out = mkdtempSync(join(tmpdir(), 'img-chip-build-'));
  try {
    await build({ root: fileURLToPath(new URL('..', import.meta.url)), logLevel: 'silent', build: { outDir: out, emptyOutDir: true } });
    const assets = join(out, 'assets');
    const css = readdirSync(assets).filter(f => f.endsWith('.css')).map(f => readFileSync(join(assets, f), 'utf8')).join('\n');
    assert.ok(css.length > 1000, 'no CSS was built');
    assert.deepEqual(problems(css), []);
    const js = readdirSync(assets).filter(f => f.endsWith('.js')).map(f => readFileSync(join(assets, f), 'utf8')).join('\n');
    assert.deepEqual(lookbehinds(js), []);
  } finally {
    rmSync(out, { recursive: true, force: true });
  }
});
