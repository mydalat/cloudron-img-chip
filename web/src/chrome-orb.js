// The chrome orb of the upload button: one small WebGL canvas inside the orb, drawing a polished metal ball with sharp
// light and dark bands, RGB fringes at the band edges and a seamless loop. It runs only while it can be seen and motion
// is welcome, at most about 30 frames a second; otherwise it keeps one still frame. Without WebGL the CSS gradient under
// the canvas stands in for it.

export const ORB_FPS = 30;
const LOOP_SECONDS = 7; // one full turn of the pattern; every time term below is a whole multiple of it, so it loops cleanly
const TAU = Math.PI * 2;

// Whether the orb animates: on screen, tab shown, motion allowed and the button usable.
export function orbShouldRun({ visible, hidden, reducedMotion, disabled }) {
  return Boolean(visible && !hidden && !reducedMotion && !disabled);
}

// Frame pacing: draw when at least one frame interval (less a little slack for timer jitter) has passed.
export function frameDue(now, last, fps = ORB_FPS) {
  return last === null || now - last >= 1000 / fps - 2;
}

// Phase of the loop after dt milliseconds at the given speed, kept in [0, 2π).
export function advancePhase(phase, dt, speed) {
  const next = phase + (dt / 1000) * speed * (TAU / LOOP_SECONDS);
  return ((next % TAU) + TAU) % TAU;
}

// Canvas pixels for a box of css pixels: never 0, so the drawing buffer is never empty.
export function canvasSize(cssWidth, cssHeight, dpr) {
  const scale = Math.min(Math.max(dpr || 1, 1), 3);
  return [Math.max(1, Math.round(cssWidth * scale)), Math.max(1, Math.round(cssHeight * scale))];
}

const VERTEX = `
attribute vec2 a_pos;
varying vec2 v_uv;
void main() { v_uv = a_pos; gl_Position = vec4(a_pos, 0.0, 1.0); }
`;

// p: point on the disc (-1..1). The ball reflects a banded environment: n is the sphere normal, the reflected
// direction is bent hardest at the rim. band() is one sharp light/dark edge field; each colour channel reads it a
// little apart along the bend, which splits red and blue at the edges of every band.
const FRAGMENT = `
precision mediump float;
varying vec2 v_uv;
uniform float u_phase;
uniform float u_px;

float field(vec2 q) {
  float w = q.y * 2.2 + 0.9 * sin(q.x * 2.6 + u_phase) + 0.55 * sin(q.y * 3.4 - q.x * 1.3 + 2.0 * u_phase)
          + 0.35 * cos(q.x * 4.1 + q.y * 1.7 - u_phase);
  return sin(w * 1.6);
}

float band(vec2 q, float soft) {
  return smoothstep(-soft, soft, field(q));
}

void main() {
  vec2 p = v_uv;
  float r = length(p);
  if (r > 1.0) discard;
  float z = sqrt(max(0.0, 1.0 - r * r));
  vec3 n = vec3(p, z);
  vec2 q = p / (0.42 + z);
  float split = 0.035 + 0.11 * r * r;
  vec2 dir = normalize(vec2(0.35, 1.0));
  float soft = 0.06 + 0.04 * (1.0 - z);
  vec3 s = vec3(band(q + dir * split, soft), band(q, soft), band(q - dir * split, soft));
  vec3 dark = vec3(0.035, 0.04, 0.055);
  vec3 light = vec3(0.93, 0.95, 0.99);
  vec3 col = mix(dark, light, s);
  // Sky above, floor below: the top half of the ball reads lighter, as polished chrome does.
  col = mix(col, col * 0.55 + vec3(0.05), smoothstep(0.1, -0.9, p.y) * 0.5);
  float spec = pow(max(dot(n, normalize(vec3(-0.45, 0.6, 0.66))), 0.0), 48.0);
  col += vec3(spec);
  float rim = pow(1.0 - z, 3.0);
  col = mix(col, vec3(0.98, 0.99, 1.0), rim * 0.55);
  float edge = 1.5 / u_px;
  float alpha = 1.0 - smoothstep(1.0 - edge * 2.0, 1.0, r);
  gl_FragColor = vec4(col * alpha, alpha);
}
`;

function compile(gl, type, source) {
  const shader = gl.createShader(type);
  gl.shaderSource(shader, source);
  gl.compileShader(shader);
  if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
    console.warn('chrome orb: shader did not compile', gl.getShaderInfoLog(shader));
    gl.deleteShader(shader);
    return null;
  }
  return shader;
}

function setup(canvas) {
  let gl = null;
  try { gl = canvas.getContext('webgl', { alpha: true, premultipliedAlpha: true, antialias: false, preserveDrawingBuffer: false }); } catch { gl = null; }
  if (!gl) return null;
  const vs = compile(gl, gl.VERTEX_SHADER, VERTEX);
  const fs = compile(gl, gl.FRAGMENT_SHADER, FRAGMENT);
  if (!vs || !fs) return null;
  const program = gl.createProgram();
  gl.attachShader(program, vs);
  gl.attachShader(program, fs);
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
    console.warn('chrome orb: program did not link', gl.getProgramInfoLog(program));
    return null;
  }
  gl.useProgram(program);
  const buffer = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
  const pos = gl.getAttribLocation(program, 'a_pos');
  gl.enableVertexAttribArray(pos);
  gl.vertexAttribPointer(pos, 2, gl.FLOAT, false, 0, 0);
  gl.clearColor(0, 0, 0, 0);
  return { gl, phase: gl.getUniformLocation(program, 'u_phase'), px: gl.getUniformLocation(program, 'u_px') };
}

// Mounts the orb on a canvas. Returns { setSpeed, setDisabled, destroy }, or null when WebGL is unavailable (the CSS
// fallback then shows). The canvas is sized from its own box (ResizeObserver x devicePixelRatio).
export function mountChromeOrb(canvas, { speed = 1, disabled = false } = {}) {
  const ctx = setup(canvas);
  if (!ctx) return null;
  const { gl } = ctx;
  const motion = window.matchMedia('(prefers-reduced-motion: reduce)');
  const state = { visible: false, hidden: document.hidden, reducedMotion: motion.matches, disabled };
  let phase = 0.6;
  let rate = speed;
  let frame = 0;
  let lastDraw = null;
  let lastTick = null;
  let lost = false;

  function draw() {
    if (lost || canvas.width < 1 || canvas.height < 1) return;
    gl.viewport(0, 0, canvas.width, canvas.height);
    gl.clear(gl.COLOR_BUFFER_BIT);
    gl.uniform1f(ctx.phase, phase);
    gl.uniform1f(ctx.px, canvas.width / 2);
    gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
  }

  function tick(now) {
    frame = 0;
    if (!orbShouldRun(state) || lost) { lastTick = null; return; }
    if (lastTick !== null) phase = advancePhase(phase, now - lastTick, rate);
    lastTick = now;
    if (frameDue(now, lastDraw)) { lastDraw = now; draw(); }
    frame = requestAnimationFrame(tick);
  }

  function update() {
    if (orbShouldRun(state) && !lost) { if (!frame) frame = requestAnimationFrame(tick); }
    else { if (frame) cancelAnimationFrame(frame); frame = 0; lastTick = null; draw(); }
  }

  const resize = new ResizeObserver(([entry]) => {
    const box = entry.contentRect;
    if (box.width < 1 || box.height < 1) return; // hidden (display: none): keep the last buffer, draw nothing
    const [w, h] = canvasSize(box.width, box.height, window.devicePixelRatio);
    if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
    draw();
  });
  resize.observe(canvas);
  const seen = new IntersectionObserver(([entry]) => { state.visible = entry.isIntersecting; update(); });
  seen.observe(canvas);
  const onVisibility = () => { state.hidden = document.hidden; update(); };
  const onMotion = () => { state.reducedMotion = motion.matches; update(); };
  const onLost = (e) => { e.preventDefault(); lost = true; update(); };
  const onRestored = () => { const again = setup(canvas); if (again) { Object.assign(ctx, again); lost = false; draw(); update(); } };
  document.addEventListener('visibilitychange', onVisibility);
  motion.addEventListener('change', onMotion);
  canvas.addEventListener('webglcontextlost', onLost);
  canvas.addEventListener('webglcontextrestored', onRestored);

  return {
    setSpeed(next) { rate = next; },
    setDisabled(next) { state.disabled = next; update(); },
    destroy() {
      if (frame) cancelAnimationFrame(frame);
      frame = 0;
      resize.disconnect();
      seen.disconnect();
      document.removeEventListener('visibilitychange', onVisibility);
      motion.removeEventListener('change', onMotion);
      canvas.removeEventListener('webglcontextlost', onLost);
      canvas.removeEventListener('webglcontextrestored', onRestored);
    },
  };
}
