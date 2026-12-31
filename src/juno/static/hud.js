/* The Juno HUD: concentric rings around an arc-reactor core, drawn on a canvas.
   States: idle (slow, calm), thinking (faster, a scanning sweep), tool (amber segments, sweep),
   speaking (the core and the voice ring follow the audio level), listening (rings draw inward and
   follow your voice from the mic), awaiting (listening between turns: a slow inward breath).
   Mood tints the colour a little.
   With prefers-reduced-motion nothing rotates; only the glow follows the voice.
   At rest it draws at 15 fps: at 60 the page took most of a CPU core away from the voice. */
(function () {
  "use strict";

  // Mood colours (RGB). Neutral is the steel blue; the others lean away from it.
  const MOODS = {
    neutral: [115, 155, 218],
    calm: [28, 133, 143],
    excited: [201, 119, 36],
    serious: [63, 75, 155],
    amused: [128, 79, 176],
  };
  const AMBER = [201, 128, 32];
  const TAU = Math.PI * 2;
  const REST_FRAME_MS = 66; // idle and settled: the rings turn slowly enough for 15 fps

  const canvas = document.getElementById("hud");
  const ctx = canvas.getContext("2d");
  const root = document.getElementById("app");
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)");

  const s = {
    state: "idle",
    mood: "neutral",
    target: 0, // latest audio level, 0..1
    energy: 0, // smoothed level
    color: MOODS.neutral.slice(),
    speed: 0.25, // rotation multiplier, eased toward the state's speed
    sweep: 0, // 0..1 visibility of the thinking sweep
    amber: 0, // 0..1 tool tint
    listen: 0, // 0..1 listening look (inward pulses, bright brackets)
    t: 0,
    rot: 0,
    bars: new Float32Array(96),
    w: 0, h: 0, dpr: 1,
  };

  function resize() {
    const r = canvas.getBoundingClientRect();
    s.dpr = Math.min(window.devicePixelRatio || 1, 2);
    s.w = r.width; s.h = r.height;
    canvas.width = Math.max(1, Math.round(r.width * s.dpr));
    canvas.height = Math.max(1, Math.round(r.height * s.dpr));
  }
  new ResizeObserver(resize).observe(canvas);
  resize();

  const rgba = (c, a) => `rgba(${c[0] | 0},${c[1] | 0},${c[2] | 0},${a})`;
  const mix = (a, b, k) => [a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k, a[2] + (b[2] - a[2]) * k];

  function ring(cx, cy, r, color, width, a0 = 0, a1 = TAU) {
    ctx.beginPath();
    ctx.arc(cx, cy, r, a0, a1);
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.stroke();
  }

  function ticks(cx, cy, r, n, len, color, width, rot, every = 0, longLen = 0) {
    ctx.beginPath();
    for (let i = 0; i < n; i++) {
      const a = rot + (i / n) * TAU;
      const l = every && i % every === 0 ? longLen : len;
      const c = Math.cos(a), sn = Math.sin(a);
      ctx.moveTo(cx + c * r, cy + sn * r);
      ctx.lineTo(cx + c * (r - l), cy + sn * (r - l));
    }
    ctx.strokeStyle = color;
    ctx.lineWidth = width;
    ctx.stroke();
  }

  let last = -Infinity; // the first frame draws straight away
  let cssColor = "";

  function frame(now) {
    requestAnimationFrame(frame);
    const resting = s.state === "idle" && s.energy < 0.01 && s.sweep < 0.01 && s.amber < 0.01 && s.listen < 0.01;
    if (resting && now - last < REST_FRAME_MS) return;
    const dt = Math.min(0.07, (now - last) / 1000);
    last = now;
    const still = reduce.matches;
    s.t += dt;

    // Ease everything toward the current state.
    const speaking = s.state === "speaking";
    const listening = s.state === "listening";
    const busy = s.state === "thinking" || s.state === "tool";
    const lvl = speaking || listening || s.state === "awaiting" ? s.target : 0;
    s.energy += (lvl - s.energy) * (lvl > s.energy ? 0.45 : 0.12);
    s.target *= 0.92; // decays if no new level arrives
    const wantSpeed = still ? 0 : busy ? 1.6 : speaking ? 0.7 + s.energy * 1.2 : listening ? 0.45 : 0.25;
    s.speed += (wantSpeed - s.speed) * Math.min(1, dt * 3);
    s.sweep += ((busy ? 1 : 0) - s.sweep) * Math.min(1, dt * 4);
    s.amber += ((s.state === "tool" ? 1 : 0) - s.amber) * Math.min(1, dt * 4);
    s.listen += ((listening ? 1 : s.state === "awaiting" ? 0.45 : 0) - s.listen) * Math.min(1, dt * 5);
    s.color = mix(s.color, MOODS[s.mood] || MOODS.neutral, Math.min(1, dt * 2));
    if (!still) s.rot += dt * s.speed;

    const c = s.color;
    const css = `${c[0] | 0},${c[1] | 0},${c[2] | 0}`;
    if (css !== cssColor) {
      cssColor = css;
      root.style.setProperty("--hud-rgb", css);
      root.style.setProperty("--hud", `rgb(${css})`);
    }

    draw(still);
  }

  function draw(still) {
    const { w, h, dpr } = s;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    const cx = w / 2, cy = h / 2;
    const R = Math.min(w, h) / 2 * 0.96;
    if (R < 20) return;
    const c = s.color, e = s.energy, rot = s.rot;
    const breathe = still ? 0.5 : 0.5 + 0.5 * Math.sin(s.t * 1.1);
    const tc = mix(c, AMBER, s.amber * 0.85); // tool tint for the working rings

    ctx.lineCap = "round";
    ctx.globalCompositeOperation = "source-over";

    ring(cx,cy,R*.987,"#cad9f0",1);
    ticks(cx,cy,R*.975,180,R*.03,"#9dbbe395",1,-rot*.08,5,R*.054);
    ring(cx,cy,R*.67,"#b2cdf466",1);
    // Core glow: an arc reactor that brightens and swells with the voice.
    const coreR = R * (0.2 + e * 0.07 + breathe * 0.01);
    const g = ctx.createRadialGradient(cx, cy, 0, cx, cy, coreR * 2.6);
    g.addColorStop(0, rgba([255, 255, 255], 0.55 + e * 0.4));
    g.addColorStop(0.18, rgba(c, 0.5 + e * 0.4));
    g.addColorStop(0.45, rgba(c, 0.12 + e * 0.18 + breathe * 0.03));
    g.addColorStop(1, rgba(c, 0));
    ctx.fillStyle = g;
    ctx.beginPath();
    ctx.arc(cx, cy, coreR * 2.6, 0, TAU);
    ctx.fill();

    // Reactor coils: ten segments around the core.
    const n = 10, r0 = R * 0.17, r1 = R * 0.245;
    for (let i = 0; i < n; i++) {
      const a = -rot * 0.6 + (i / n) * TAU;
      const span = TAU / n * 0.62;
      ctx.beginPath();
      ctx.arc(cx, cy, r1, a, a + span);
      ctx.arc(cx, cy, r0, a + span * 0.9, a + span * 0.1, true);
      ctx.closePath();
      ctx.fillStyle = rgba(c, 0.16 + e * 0.35);
      ctx.fill();
      ctx.strokeStyle = rgba([96,130,180], 0.7 + e * 0.3);
      ctx.lineWidth = 1;
      ctx.stroke();
    }
    const lens = ctx.createRadialGradient(cx-coreR*.18,cy-coreR*.25,0,cx,cy,r0*.86);
    lens.addColorStop(0,"white");
    lens.addColorStop(.38,"#e7f0ff");
    lens.addColorStop(.72,rgba(c,.5+e*.35));
    lens.addColorStop(1,"#7e9cc9");
    ctx.fillStyle=lens;
    ctx.beginPath();
    ctx.arc(cx,cy,r0*.84,0,TAU);
    ctx.fill();
    ring(cx, cy, r0 * 0.85, "#ecf4ff", 1);
    ring(cx, cy, r1 * 1.06, rgba(c, 0.35), 1);

    // Ring 1: fine ticks, counter-rotating.
    ticks(cx, cy, R * 0.34, 72, R * 0.018, rgba(c, 0.45), 1, -rot * 0.35, 6, R * 0.04);

    // Ring 2: three partial arcs; the working ring (tints amber while a tool runs).
    const r2 = R * 0.43;
    const arcs = [[0, 1.4], [1.9, 0.7], [3.1, 2.2]];
    for (const [start, len] of arcs) {
      const a = rot * 0.9 + start;
      ring(cx, cy, r2, rgba(tc, 0.6 + s.amber * 0.3), R * 0.012, a, a + len);
    }
    ring(cx, cy, r2 + R * 0.025, rgba(c, 0.18), 1);

    // Thinking sweep: a comet tail racing round ring 2.
    if (s.sweep > 0.01) {
      const head = still ? 0 : s.t * 3.2;
      const steps = 24;
      for (let i = 0; i < steps; i++) {
        const k = i / steps;
        ring(cx, cy, r2 - R * 0.035, rgba(tc, (1 - k) * 0.8 * s.sweep), R * 0.008,
          head - (k + 1 / steps) * 1.6, head - k * 1.6);
      }
    }

    // Ring 3: the long dial, every tenth tick longer, with notches.
    const r3 = R * 0.56;
    ticks(cx, cy, r3, 120, R * 0.012, rgba(c, 0.3), 1, rot * 0.18, 10, R * 0.035);
    ring(cx, cy, r3 + R * 0.012, rgba(c, 0.22), 1);
    for (let i = 0; i < 4; i++) {
      const a = rot * 0.18 + i * TAU / 4 + 0.3;
      ring(cx, cy, r3 + R * 0.03, rgba(c, 0.55), R * 0.008, a, a + 0.35);
    }

    // Ring 4: the voice. Radial bars that follow the audio level, with a little shimmer.
    const r4 = R * 0.66, bars = s.bars, nb = bars.length;
    ctx.beginPath();
    for (let i = 0; i < nb; i++) {
      const wobble = still ? 0.6 : 0.5 + 0.5 * Math.sin(s.t * 7 + i * 1.7) * Math.sin(s.t * 3.1 + i * 0.6);
      const want = 0.06 + e * (0.35 + 0.65 * wobble);
      bars[i] += (want - bars[i]) * 0.3;
      const a = -rot * 0.12 + (i / nb) * TAU;
      const len = R * 0.11 * bars[i];
      const co = Math.cos(a), si = Math.sin(a);
      ctx.moveTo(cx + co * r4, cy + si * r4);
      ctx.lineTo(cx + co * (r4 + len), cy + si * (r4 + len));
    }
    ctx.strokeStyle = rgba(c, 0.45 + e * 0.45);
    ctx.lineWidth = Math.max(1, R * 0.008);
    ctx.stroke();

    // Ring 5: outer frame with four brackets, slowly turning the other way.
    const r5 = R * 0.86;
    ring(cx, cy, r5, rgba(c, 0.16), 1);
    for (let i = 0; i < 4; i++) {
      const a = -rot * 0.08 + i * TAU / 4 - 0.25;
      ring(cx, cy, r5, rgba(c, 0.94), R * 0.016, a, a + 0.5);
      ring(cx, cy, r5 + R * 0.04, rgba(c, 0.3), 1, a + 0.1, a + 0.4);
    }


    // Listening: rings drawing in towards the core, as if gathering your words, and brighter brackets.
    if (s.listen > 0.01) {
      const L = s.listen;
      for (let k = 0; k < 3; k++) {
        const p = still ? 0.5 : ((s.t * (0.45 + e * 0.6) + k / 3) % 1);
        ring(cx, cy, R * (0.9 - p * 0.6), rgba(c, L * (0.12 + e * 0.4) * Math.sin(p * Math.PI)), 1.5);
      }
      for (let i = 0; i < 4; i++) {
        const a = -rot * 0.08 + i * TAU / 4 - 0.25;
        ring(cx, cy, r5, rgba(c, L * 0.5), R * 0.014, a, a + 0.5);
      }
    }

    // Pulse rings expanding outward while speaking loudly.
    if (!still && e > 0.05 && s.listen < 0.5) {
      const p = (s.t * 0.9) % 1;
      ring(cx, cy, R * (0.26 + p * 0.6), rgba(c, (1 - p) * e * 0.5), 1.5);
    }

    ctx.globalCompositeOperation = "source-over";
  }

  window.HUD = {
    setState(state) { s.state = state; },
    setMood(mood) { s.mood = MOODS[mood] ? mood : "neutral"; },
    level(v) {
      // RMS of speech is roughly 0.02..0.25; map it onto 0..1 with a gentle curve.
      const k = Math.min(1, Math.sqrt(Math.max(0, v) * 6));
      s.target = Math.max(s.target, k);
    },
  };

  requestAnimationFrame(frame);
})();
