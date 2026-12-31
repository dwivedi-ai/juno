/* The browser microphone for Juno's ears: device choice, gain, filters, a level meter, and a
   WebSocket that streams 16 kHz s16le frames to /api/ears. Settings persist in localStorage.
   Exposes window.Mic: start(), stop(), on(event, fn) for "level", "status", "devices". */
(function () {
  "use strict";

  const KEY = "juno.mic";
  const OLD_KEY = "jarvis.mic"; // settings saved before the rename carry over
  const DEFAULTS = {
    on: false,
    deviceId: "",
    gain: 1,
    patience: 1,
    mode: "all",
    noiseSuppression: true,
    echoCancellation: true,
    autoGainControl: true,
    sounds: true,
  };
  const settings = Object.assign({}, DEFAULTS, read());
  if (settings.mode !== "dictate") settings.mode = "all";
  delete settings.window;
  const handlers = { draft: [], level: [], status: [], devices: [] };
  let ctx = null,
    stream = null,
    source = null,
    gainNode = null,
    tap = null,
    ws = null;
  let wanted = false,
    retry = null,
    status = "off",
    workletLoaded = false,
    generation = 0;

  function read() {
    try {
      return JSON.parse(localStorage.getItem(KEY) || localStorage.getItem(OLD_KEY)) || {};
    } catch (e) {
      return {};
    }
  }
  function save() {
    try {
      localStorage.setItem(KEY, JSON.stringify(settings));
    } catch (e) {
      /* private mode */
    }
  }
  function fire(kind, value) {
    for (const fn of handlers[kind]) fn(value);
  }
  function setStatus(s, note) {
    status = s;
    fire("status", { status: s, note: note || "" });
  }

  async function listDevices() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) return;
    const all = await navigator.mediaDevices.enumerateDevices();
    fire(
      "devices",
      all.filter((d) => d.kind === "audioinput"),
    );
  }

  async function start() {
    wanted = true;
    settings.on = true;
    save();
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      stop();
      setStatus("error", "This browser can't use the microphone here.");
      return;
    }
    setStatus("starting");
    const audio = openAudio();
    const request = generation;
    try {
      if (!(await audio)) return;
      openSocket();
      listDevices();
    } catch (e) {
      if (request !== generation) return;
      stopAudio();
      const denied = e && (e.name === "NotAllowedError" || e.name === "SecurityError");
      setStatus(
        "error",
        denied ? "Microphone permission was denied." : "Couldn't open the microphone: " + (e.message || e.name),
      );
      wanted = false;
      settings.on = false;
      save();
    }
  }

  function stop() {
    wanted = false;
    settings.on = false;
    save();
    clearTimeout(retry);
    if (ws) {
      ws.onclose = null;
      ws.close();
      ws = null;
    }
    stopAudio();
    setStatus("off");
  }

  async function openAudio() {
    stopAudio();
    const request = generation;
    const selected = await navigator.mediaDevices.getUserMedia({
      audio: {
        deviceId: settings.deviceId ? { exact: settings.deviceId } : undefined,
        channelCount: 1,
        noiseSuppression: settings.noiseSuppression,
        echoCancellation: settings.echoCancellation,
        autoGainControl: settings.autoGainControl,
      },
    });
    if (request !== generation) {
      for (const track of selected.getTracks()) track.stop();
      return false;
    }
    stream = selected;
    // The mic's own rate (Firefox refuses to mix rates in one graph); the worklet resamples to 16 kHz.
    ctx = ctx || new AudioContext();
    if (ctx.state === "suspended") await ctx.resume().catch(() => {});
    if (!workletLoaded) {
      await ctx.audioWorklet.addModule("/static/mic-worklet.js");
      workletLoaded = true;
    }
    if (request !== generation) return false;
    source = ctx.createMediaStreamSource(stream);
    gainNode = ctx.createGain();
    gainNode.gain.value = settings.gain;
    // Two low-pass stages under 8 kHz stop aliasing when the worklet drops to 16 kHz.
    const lp1 = ctx.createBiquadFilter(),
      lp2 = ctx.createBiquadFilter();
    for (const lp of [lp1, lp2]) {
      lp.type = "lowpass";
      lp.frequency.value = 7200;
      lp.Q.value = 0.707;
    }
    tap = new AudioWorkletNode(ctx, "mic-tap", {
      numberOfInputs: 1,
      numberOfOutputs: 1,
      outputChannelCount: [1],
    });
    const mute = ctx.createGain();
    mute.gain.value = 0; // the tap must be pulled by the graph; nothing is played back
    source.connect(gainNode).connect(lp1).connect(lp2).connect(tap).connect(mute).connect(ctx.destination);
    tap.port.onmessage = (m) => {
      fire("level", m.data.rms);
      if (status === "on" && ws && ws.readyState === WebSocket.OPEN && ws.bufferedAmount < 64000)
        ws.send(m.data.pcm);
    };
    const track = stream.getAudioTracks()[0];
    if (track) {
      track.onended = () => {
        if (wanted) {
          stop();
          setStatus("error", "The microphone was disconnected.");
        }
      };
      const chosen = track.getSettings().deviceId;
      if (chosen && !settings.deviceId) settings.deviceId = chosen;
    }
    return true;
  }

  function stopAudio() {
    generation++;
    if (tap) {
      tap.port.onmessage = null;
      tap.disconnect();
      tap = null;
    }
    if (source) {
      source.disconnect();
      source = null;
    }
    if (stream) {
      for (const t of stream.getTracks()) t.stop();
      stream = null;
    }
  }

  function openSocket() {
    if (ws) {
      ws.onclose = null;
      ws.close();
    }
    const url = (location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/api/ears";
    const sock = (ws = new WebSocket(url));
    sock.binaryType = "arraybuffer";
    sock.onopen = () => {
      if (ws === sock) sendSettings();
    };
    sock.onmessage = (event) => {
      if (ws !== sock) return;
      const message = JSON.parse(event.data);
      if (message.type === "ready") setStatus("on");
      if (settings.mode === "dictate" && message.type === "draft") fire("draft", message.text);
    };
    sock.onclose = (e) => {
      if (ws !== sock) return;
      ws = null;
      if (!wanted) return;
      if (e.code === 4000 || e.code === 4001) {
        // another tab took it / the server has no ears
        stop();
        setStatus("error", e.reason || "The microphone is in use elsewhere.");
        return;
      }
      setStatus("starting", "Reconnecting to Juno…");
      retry = setTimeout(() => {
        if (wanted) openSocket();
      }, 1500);
    };
  }

  function sendSettings() {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ patience: settings.patience, mode: settings.mode }));
    }
  }

  function set(name, value) {
    settings[name] = value;
    save();
    if (name === "gain" && gainNode) gainNode.gain.value = value;
    else if (["patience", "mode"].includes(name)) sendSettings();
    else if (["deviceId", "noiseSuppression", "echoCancellation", "autoGainControl"].includes(name) && wanted) {
      if (status === "starting") return;
      const audio = openAudio();
      const request = generation;
      audio.catch((e) => {
        if (request !== generation) return;
        stop();
        setStatus("error", "Couldn't switch microphone. " + (e.message || e.name));
      });
    }
  }

  // A short tone for wake / done / dismissed, played on this page.
  function chime(kind) {
    if (!settings.sounds) return;
    ctx = ctx || new AudioContext();
    const notes = { wake: [660, 990], done: [880], cancel: [660, 440] }[kind] || [880];
    const t0 = ctx.currentTime + 0.01;
    notes.forEach((f, i) => {
      const o = ctx.createOscillator(),
        g = ctx.createGain();
      o.type = "sine";
      o.frequency.value = f;
      const t = t0 + i * 0.09;
      g.gain.setValueAtTime(0, t);
      g.gain.linearRampToValueAtTime(0.12, t + 0.012);
      g.gain.exponentialRampToValueAtTime(0.0001, t + 0.16);
      o.connect(g).connect(ctx.destination);
      o.start(t);
      o.stop(t + 0.18);
    });
  }

  // Autoplay rules can leave the audio graph suspended until the page is touched.
  document.addEventListener("pointerdown", () => {
    if (ctx && ctx.state === "suspended") ctx.resume();
  });
  if (navigator.mediaDevices && navigator.mediaDevices.addEventListener) {
    navigator.mediaDevices.addEventListener("devicechange", listDevices);
  }

  window.Mic = {
    settings,
    start,
    stop,
    set,
    chime,
    listDevices,
    get status() {
      return status;
    },
    on(kind, fn) {
      handlers[kind].push(fn);
    },
  };
})();
