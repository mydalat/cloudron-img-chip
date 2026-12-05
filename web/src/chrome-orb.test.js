import { test } from 'node:test';
import assert from 'node:assert/strict';
import { advancePhase, canvasSize, frameDue, ORB_FPS, orbShouldRun } from './chrome-orb.js';

test('the orb runs only on screen, in a shown tab, with motion allowed and the button usable', () => {
  const on = { visible: true, hidden: false, reducedMotion: false, disabled: false };
  assert.equal(orbShouldRun(on), true);
  assert.equal(orbShouldRun({ ...on, visible: false }), false);
  assert.equal(orbShouldRun({ ...on, hidden: true }), false);
  assert.equal(orbShouldRun({ ...on, reducedMotion: true }), false);
  assert.equal(orbShouldRun({ ...on, disabled: true }), false);
});

test('frames are paced at about 30 a second', () => {
  assert.equal(ORB_FPS, 30);
  assert.equal(frameDue(0, null), true);
  assert.equal(frameDue(1016, 1000), false); // one 60 Hz frame later: skip
  assert.equal(frameDue(1033, 1000), true); // two 60 Hz frames later: draw
  assert.equal(frameDue(1007, 1000, 120), true);
});

test('the phase loops within one turn and hovering moves it faster', () => {
  const slow = advancePhase(0, 1000, 1);
  const fast = advancePhase(0, 1000, 2.4);
  assert.ok(fast > slow && slow > 0);
  for (const dt of [16, 33, 7000, 123456]) {
    const p = advancePhase(6.2, dt, 2.4);
    assert.ok(p >= 0 && p < Math.PI * 2, String(p));
  }
  assert.ok(Math.abs(advancePhase(0, 7000, 1)) < 1e-9 || Math.abs(advancePhase(0, 7000, 1) - Math.PI * 2) < 1e-9); // one loop
});

test('the canvas is sized from its box and the pixel ratio, never 0x0', () => {
  assert.deepEqual(canvasSize(36, 36, 2), [72, 72]);
  assert.deepEqual(canvasSize(40, 40, 3), [120, 120]);
  assert.deepEqual(canvasSize(0, 0, 2), [1, 1]);
  assert.deepEqual(canvasSize(36, 36, undefined), [36, 36]);
  assert.deepEqual(canvasSize(36, 36, 5), [108, 108]);
});
