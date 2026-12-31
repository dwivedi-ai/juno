/* Plays Juno's voice in this tab: sharing the tab (with its audio) then shares Juno's voice too, and
   the browser's echo cancellation can keep it out of the mic. The newest tab with sound on plays it.
   Set to "speakers", or until a tab can play, the server plays it on the laptop's speakers instead.
   Browsers only let a page make sound once it has been clicked or typed in.
   Exposes window.Sound: setWhere("tab" | "speakers"), status, on("status", fn).
   Statuses: tab (playing here), locked (needs a click), other (another tab plays it), offline, speakers. */
(function () {
  "use strict";

  const KEY = "juno.sound";
  const LEAD = 0.05; // seconds of headroom when audio starts after a gap
  let where = read() === "speakers" ? "speakers" : "tab";
  let ctx = null, ws = null, retry = null, taken = false, status = "";
  let rate = 24000, playhead = 0;
  const sources = new Set();
  const handlers = [];

  function read() { try { return localStorage.getItem(KEY); } catch (e) { return null; } }
  function save() { try { localStorage.setItem(KEY, where); } catch (e) { /* private mode */ } }

  function update() {
    const s = where === "speakers" ? "speakers" : taken ? "other" : !ctx || ctx.state !== "running" ? "locked"
      : ws && ws.readyState === WebSocket.OPEN ? "tab" : "offline";
    if (s !== status) { status = s; handlers.forEach((fn) => fn(s)); }
  }

  function unlock() {
    if (where !== "tab") return;
    if (!ctx) {
      ctx = new AudioContext();
      ctx.onstatechange = () => { connect(); update(); };
    }
    if (ctx.state !== "running") ctx.resume().catch(() => {});
    connect();
  }

  function connect() {
    update();
    if (where !== "tab" || taken || ws || !ctx || ctx.state !== "running") return;
    clearTimeout(retry);
    const sock = ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/api/sound");
    sock.binaryType = "arraybuffer";
    sock.onopen = update;
    sock.onmessage = (m) => {
      if (typeof m.data !== "string") return play(m.data);
      const ev = JSON.parse(m.data);
      if (ev.type === "begin") rate = ev.rate || rate;
      else if (ev.type === "stop") stopAll();
      else if (ev.type === "taken") { taken = true; stopAll(); sock.close(); } // another tab plays it now
    };
    sock.onclose = () => {
      if (ws !== sock) return;
      ws = null;
      if (!taken && where === "tab") retry = setTimeout(connect, 1500);
      update();
    };
  }

  function play(data) {
    const ints = new Int16Array(data);
    if (!ints.length) return;
    const buf = ctx.createBuffer(1, ints.length, rate);
    const ch = buf.getChannelData(0);
    for (let i = 0; i < ints.length; i++) ch[i] = ints[i] / 32768;
    const src = ctx.createBufferSource();
    src.buffer = buf;
    src.connect(ctx.destination);
    playhead = Math.max(playhead, ctx.currentTime + LEAD); // gapless, unless the audio fell behind
    src.start(playhead);
    playhead += buf.duration;
    sources.add(src);
    src.onended = () => sources.delete(src);
  }

  function stopAll() {
    for (const s of sources) { try { s.stop(); } catch (e) { /* already ended */ } }
    sources.clear();
    playhead = 0;
  }

  function setWhere(w) {
    where = w;
    taken = false;
    save();
    if (w === "speakers") {
      clearTimeout(retry);
      if (ws) { const sock = ws; ws = null; sock.close(); }
      stopAll();
      update();
    } else {
      unlock();
    }
  }

  // A click or key press anywhere lets the page make sound.
  for (const kind of ["pointerdown", "keydown"]) document.addEventListener(kind, unlock);

  window.Sound = {
    setWhere,
    get where() { return where; },
    get status() { return status; },
    on(kind, fn) { if (kind === "status") handlers.push(fn); },
  };
  unlock(); // works straight away if the browser already lets this page play sound
  update();
})();
