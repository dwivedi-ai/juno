/* Streamed conversation, call controls and the shared audio-reactive HUD. */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const app = $("app"),
    log = $("log"),
    scroll = $("scroll"),
    input = $("input"),
    send = $("send");
  const micPanel = $("studio"),
    micNote = $("mic-note"),
    micLevel = $("mic-level");
  const micDiag = $("mic-diag"),
    deviceSel = $("mic-device"),
    micToggle = $("mic-toggle");
  const st = {
    busy: false,
    speaking: false,
    tool: null,
    gotText: false,
    mood: "neutral",
    live: null,
    hearing: null,
    reply: null,
    ears: "off",
    earsMode: Mic.settings.mode,
    enabled: true,
    connected: false,
    needsModel: false,
    sentence: "",
  };
  const call = { started: null, muted: false, timer: null };
  let typing = false,
    resumeAfterTyping = false;
  const reply = $("reply"),
    transcript = $("transcript"),
    query = $("search-transcript");
  const hour = new Date().getHours();
  $("greeting").textContent = "Good " + (hour < 12 ? "morning" : hour < 18 ? "afternoon" : "evening");
  const nearBottom = () => scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 80;
  let pinned = true;
  function follow(stick) {
    if (!stick) return;
    pinned = true;
    scroll.scrollTop = scroll.scrollHeight;
  }
  scroll.addEventListener("scroll", () => {
    pinned = nearBottom();
  });
  const resize = new ResizeObserver(() => follow(pinned));
  resize.observe(scroll);
  resize.observe(log);
  function node(tag, cls, text) {
    const el = document.createElement(tag);
    el.className = cls;
    if (text) el.textContent = text;
    return el;
  }
  function add(cls, text) {
    const li = node("li", cls, text);
    log.append(li);
    return li;
  }

  function showTranscript(open) {
    transcript.hidden = !open;
    $("transcript-toggle").setAttribute("aria-expanded", String(open));
    app.classList.toggle("with-transcript", open);
    $("stage").inert = open && matchMedia("(max-width:740px)").matches;
    if (open) {
      autosize();
      filterTranscript();
      follow(true);
      $("close-transcript").focus();
    } else $("transcript-toggle").focus();
  }
  matchMedia("(max-width:740px)").onchange = (e) => ($("stage").inert = e.matches && !transcript.hidden);
  window.addEventListener("show-transcript", (e) => showTranscript(e.detail));
  $("transcript-toggle").onclick = $("caption").onclick = () => showTranscript(true);
  $("back-call").onclick = $("close-transcript").onclick = () => showTranscript(false);
  function filterTranscript() {
    const term = query.value.trim().toLowerCase();
    for (const li of log.children)
      li.hidden = !!term && !(li.querySelector(".bubble") || li).textContent.toLowerCase().includes(term);
    $("no-results").textContent = log.querySelector("li:not([hidden])")
      ? ""
      : term
        ? "No matching messages"
        : "Your conversation will appear here.";
  }
  query.oninput = filterTranscript;
  new MutationObserver(() => {
    if (!transcript.hidden) filterTranscript();
  }).observe(log, { childList: true, subtree: true, characterData: true });
  $("copy-transcript").onclick = $("copy-menu").onclick = async () => {
    const lines = Array.from(
      log.querySelectorAll(".message"),
      (li) => (li.classList.contains("user") ? "You: " : "Juno: ") + li.querySelector(".bubble").textContent,
    );
    if (!lines.length) return notifyUser("No messages to copy yet.");
    try {
      await navigator.clipboard.writeText(lines.join("\n\n"));
      notifyUser("Transcript copied.");
    } catch {
      notifyUser("Couldn’t copy the transcript. Check clipboard access.");
    }
  };
  function detail(meta, icon, label, title) {
    const span = node("span", "", label);
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    const use = document.createElementNS(svg.namespaceURI, "use");
    use.setAttribute("href", "/static/icons.svg#" + icon);
    svg.setAttribute("aria-hidden", "true");
    svg.append(use);
    span.prepend(svg);
    if (title) span.title = title;
    meta.append(span);
  }
  function timing(bubble, metrics) {
    if (!bubble || !metrics) return;
    const meta = bubble.nextElementSibling;
    meta.replaceChildren();
    const voice = metrics.audio_ms != null;
    const delay = metrics.audio_ms ?? metrics.text_ms;
    detail(meta, voice ? "voices" : "chat", voice ? "Voice" : "Text");
    if (delay != null)
      detail(meta, "gauge", delay + " ms", voice ? "Time to first audio" : "Time to first text");
  }
  function message(item) {
    if (item.time) {
      const stamp = new Date(item.time * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      if (stamp !== log.dataset.stamp) {
        add("stamp", stamp);
        log.dataset.stamp = stamp;
      }
    }
    const li = add("message " + item.role);
    const block = node("div", "block"),
      bubble = node("div", "bubble", item.text.trimEnd());
    const meta = node("div", "meta");
    if (item.role === "juno") {
      li.append(node("div", "pearl"));
    } else {
      detail(meta, item.voice ? "mic" : "chat", item.voice ? "Voice" : "Text");
    }
    block.append(bubble, meta);
    li.append(block);
    timing(bubble, item.metrics);
    return bubble;
  }
  function renderItem(item) {
    if (item.role === "user" || item.role === "juno") return message(item);
    if (item.role === "tool") return add("m-tool", "Using " + item.name);
    return add("m-" + item.role, item.text);
  }
  function liveText(text) {
    if (!st.live) {
      st.reply = st.live = message({ role: "juno", text: "" });
      st.live.classList.add("live");
    }
    st.live.append(text);
  }
  function endLive() {
    if (!st.live) return;
    st.live.textContent = st.live.textContent.trimEnd();
    st.live.classList.remove("live");
    if (!st.live.textContent) st.live.closest("li").remove();
    st.live = null;
  }
  function endHearing() {
    st.hearing?.remove();
    st.hearing = null;
  }
  function sync(data) {
    if (Sessions.current !== data.sessions[0].id) query.value = "";
    Sessions.update(data.sessions);
    st.sentence = "";
    delete log.dataset.stamp;
    log.replaceChildren();
    st.hearing = st.live = st.reply = st.tool = null;
    st.busy = data.busy;
    st.speaking = data.speaking;
    st.gotText = false;
    st.mood = data.mood;
    st.enabled = data.ears.enabled;
    st.ears = data.ears.state;
    st.earsMode = Mic.settings.mode;
    if (data.ears.error) micNote.textContent = data.ears.error;
    for (const item of data.transcript) {
      const el = renderItem(item);
      if (item.role === "user") st.reply = null;
      if (item.role === "juno") st.reply = el;
    }
    if (data.busy && st.reply) {
      st.gotText = true;
      if (data.transcript.at(-1).role === "juno") {
        st.live = st.reply;
        st.live.textContent = data.transcript.at(-1).text;
        st.live.classList.add("live");
      }
    }
    follow(true);
  }

  function view() {
    const on = Mic.status === "on",
      inCall = call.started !== null || Mic.status === "starting";
    let state = "idle",
      status = "Ready to talk";
    if (!st.connected) status = "Connecting…";
    else if (on && st.ears === "hearing") {
      state = "listening";
      status = "Listening";
    } else if (st.speaking) {
      state = "speaking";
      status = "Speaking";
    } else if (st.busy && st.tool) {
      state = "tool";
      status = "Using " + st.tool;
    } else if (st.busy && !st.gotText) {
      state = "thinking";
      status = "Thinking";
    } else if (st.busy) {
      state = "speaking";
      status = "Responding";
    } else if (call.muted) status = "Muted";
    else if (Mic.status === "starting" || (on && st.ears === "off")) status = "Starting mic…";
    else if (on && st.earsMode === "dictate") {
      state = "listening";
      status = "Dictating";
    } else if (on) {
      state = "awaiting";
      status = "Listening";
    } else if (!st.enabled) status = "Text only";
    else if (st.needsModel) status = "Set up microphone";
    app.dataset.state = state;
    app.dataset.mood = st.mood;
    HUD.setState(state);
    HUD.setMood(st.mood);

    const dictating = st.earsMode === "dictate" && inCall;
    const ready = !inCall && !st.busy && !log.children.length && st.connected;
    $("empty").hidden = !ready;
    $("activity").hidden = ready;
    $("timer").hidden = !inCall;
    $("back-call").hidden = !inCall;
    $("back-call").textContent = call.muted ? "Muted · Back to call" : "Mic on · Back to call";
    $("dock").classList.toggle("calling", inCall);

    app.classList.toggle("typing", typing || dictating);
    $("type-toggle").setAttribute("aria-pressed", String(typing || dictating));
    $("type-toggle").disabled = Mic.status === "starting";
    $("interrupt").hidden = !(on && st.speaking && !dictating);
    if (typing && !st.busy) status = "Typing";
    const last = log.lastElementChild;
    const recent = last?.querySelector(".bubble")?.textContent || last?.textContent || "";
    let caption = st.speaking && st.sentence ? st.sentence : recent;
    if (st.ears === "hearing" && caption.length > 100) caption = "…" + caption.slice(-100);
    if (!st.busy && call.muted) caption = "Your microphone is muted.";
    else if (!st.busy && dictating) caption = "Dictate a draft, then press Send.";
    else if (!st.connected) caption = "";
    else if (!st.busy && inCall && !recent) caption = "Go ahead, I’m listening.";
    if (!inCall && st.connected && !st.busy && recent)
      status = last.classList.contains("juno") ? "Juno" : "Conversation";
    if ($("caption").textContent !== caption) $("caption").textContent = caption;
    if ($("status-text").textContent !== status) $("status-text").textContent = status;
    $("call-bar").hidden = !st.enabled;
    $("call").classList.toggle("active", inCall);
    $("call-label").textContent = inCall ? "End" : st.needsModel ? "Set up" : "Start call";
    $("call").setAttribute("aria-label", inCall ? "End call" : $("call-label").textContent);
    $("call").disabled = !inCall && !st.connected;
    micToggle.classList.toggle("muted", call.muted);
    micToggle.title = !inCall ? "Microphone settings" : call.muted ? "Unmute microphone" : "Mute microphone";
    micToggle.setAttribute("aria-label", micToggle.title);
    micToggle.disabled = Mic.status === "starting";
    const stop = st.busy && !input.value.trim();
    send.classList.toggle("is-stop", stop);
    send.setAttribute("aria-label", stop ? "Stop" : "Send");
    $("chat-send").classList.toggle("is-stop", stop);
    $("chat-send").setAttribute("aria-label", stop ? "Stop" : "Send message");
    $("chat-send").disabled = send.disabled =
      !stop && (!st.connected || !input.value.trim() || input.value.length > input.maxLength);
  }

  function onEvent(ev) {
    if (ev.type === "level") {
      level(ev.v);
      return;
    }
    if (ev.type === "settings") {
      window.dispatchEvent(new Event("juno-settings"));
      return;
    }
    if (ev.type === "sessions") {
      Sessions.update(ev.sessions);
      return;
    }
    const stick = pinned;
    switch (ev.type) {
      case "hello":
      case "reset":
        st.connected = true;
        sync(ev.state);
        break;
      case "turn_start":
        Sessions.update(ev.sessions);
        st.busy = true;
        st.gotText = false;
        st.sentence = "";
        st.tool = st.reply = null;
        st.mood = "neutral";
        endHearing();
        message({ ...ev, role: "user" });
        window.dispatchEvent(new Event("juno-turn"));
        follow(true);
        break;
      case "text":
        st.gotText = true;
        st.tool = null;
        liveText(ev.text);
        break;
      case "tool":
        endLive();
        st.tool = ev.name;
        renderItem({ ...ev, role: "tool" });
        break;
      case "mood":
        st.mood = ev.mood;
        break;
      case "saying":
        st.sentence = ev.text;
        break;
      case "speaking":
        st.speaking = ev.on;
        if (ev.on) st.tool = null;
        else clearMeter();
        break;
      case "reply_done":
        endLive();
        break;
      case "error":
        endLive();
        add("m-error", ev.text);
        break;
      case "interrupted":
        endLive();
        add("m-note", "Interrupted");
        st.speaking = false;
        break;
      case "turn_end":
        endLive();
        timing(st.reply, ev.metrics);
        st.busy = false;
        st.tool = null;
        st.speaking = false;
        st.mood = "neutral";
        clearMeter();
        break;
      case "ears_state":
        if (ev.mode) st.earsMode = ev.mode;
        if (ev.state !== "hearing") endHearing();
        st.ears = ev.state;
        break;
      case "ears_text":
        if (!st.hearing) st.hearing = add("hearing");
        st.hearing.replaceChildren(
          ev.committed ? ev.committed + " " : "",
          node("span", "tentative", ev.tentative),
        );
        break;
      case "ears_turn":
        endHearing();
        Mic.chime("done");
        break;
      case "ears_called":
        Mic.chime("wake");
        micDiag.textContent = "Heard “Juno”. Go ahead.";
        break;
      case "ears_dismissed":
        Mic.chime("cancel");
        micDiag.textContent = "Stopped.";
        break;
      case "ears_barge_in":
        micDiag.textContent = "You cut in.";
        break;
      case "ears_ready":
        micNote.textContent = "";
        break;
      case "ears_error":
        micNote.textContent = ev.text;
        notifyUser(ev.text);
        break;
    }
    view();
    follow(stick);
  }

  async function post(path, body) {
    const r = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: body && JSON.stringify(body),
    });
    if (!r.ok) throw new Error((await r.json()).detail || "Couldn’t reach Juno.");
  }
  function stop() {
    post("/api/stop").catch((e) => notifyUser(e.message));
  }
  function autosize() {
    if (reply.value !== input.value) reply.value = input.value;
    for (const el of [input, reply]) {
      el.style.height = "auto";
      if (el.scrollHeight) el.style.height = el.scrollHeight + "px";
    }
    view();
  }
  $("composer").onsubmit = async (e) => {
    e.preventDefault();
    const text = input.value.trim();
    if (send.classList.contains("is-stop")) return stop();
    if (!text || send.disabled) return;
    input.value = "";
    autosize();
    const session_id = Sessions.current;
    try {
      await post("/api/say", { text, session_id });
      if (call.started === null && transcript.hidden && Sessions.current === session_id) {
        showTranscript(true);
        reply.focus();
      }
    } catch (err) {
      if (Sessions.current === session_id && !input.value) input.value = text;
      autosize();
      notifyUser(err.message);
    }
  };
  reply.oninput = () => {
    input.value = reply.value;
    input.dispatchEvent(new Event("input"));
  };
  $("chat").onsubmit = (e) => {
    e.preventDefault();
    $("composer").requestSubmit();
  };
  input.onkeydown = reply.onkeydown = (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      if (input.value.trim()) $("composer").requestSubmit();
    }
  };
  input.addEventListener("input", autosize);
  document.addEventListener("keydown", (e) => {
    if (e.defaultPrevented || document.querySelector("dialog[open]") || !$("choices").hidden) return;
    if (e.key === "Escape") {
      if (st.busy) stop();
      else if (!transcript.hidden) showTranscript(false);
      else if (typing) $("type-toggle").click();
    }
  });

  // Each pair of bars shows a successive sample of the actual input or playback envelope.
  const meter = Array.from({ length: 5 }, () => node("i", ""));
  $("meter").append(...meter);
  const envelope = new Float32Array(3);
  let lastLevel = 0;
  function level(rms) {
    HUD.level(rms);
    const now = performance.now();
    if (now - lastLevel < 45) return;
    lastLevel = now;
    envelope.copyWithin(1, 0);
    envelope[0] = Math.min(1, Math.sqrt(rms * 7));
    meter.forEach((bar, i) => {
      const distance = Math.abs(i - 2);
      const v = envelope[distance] * (1 - distance / 10);
      bar.style.height = 4 + v * 18 + "px";
    });
  }
  function clearMeter() {
    envelope.fill(0);
    for (const bar of meter) bar.removeAttribute("style");
    micLevel.style.width = "0";
  }
  function tick() {
    const t = call.started == null ? 0 : Math.floor((performance.now() - call.started) / 1000);
    $("timer").textContent =
      String(Math.floor(t / 60)).padStart(2, "0") + ":" + String(t % 60).padStart(2, "0");
  }
  function resetCall() {
    clearInterval(call.timer);
    typing = resumeAfterTyping = false;
    call.started = null;
    call.muted = false;
    tick();
  }
  function audioSettings() {
    $("mic-more").click();
  }
  $("type-toggle").onclick = () => {
    if (st.earsMode === "dictate") {
      input.focus();
      return;
    }
    typing = !typing;
    if (typing) {
      resumeAfterTyping = !call.muted;
      if (resumeAfterTyping) {
        call.muted = true;
        Mic.stop();
      }
      view();
      autosize();
      input.focus();
    } else {
      if (resumeAfterTyping) {
        call.muted = false;
        Mic.start();
      }
      resumeAfterTyping = false;
      view();
    }
  };
  $("call").onclick = () => {
    if (call.started !== null || Mic.status === "starting") {
      resetCall();
      Mic.stop();
      view();
      if (st.busy) stop();
    } else if (!window.needsModel()) {
      Mic.start();
    }
  };
  micToggle.onclick = () => {
    if (call.started === null) return audioSettings();
    typing = resumeAfterTyping = false;
    call.muted = !call.muted;
    if (call.muted) Mic.stop();
    else Mic.start();
  };
  Mic.on("status", ({ status, note }) => {
    micNote.textContent = note;
    if (status === "error") {
      resetCall();
      audioSettings();
    }
    if (status === "off" || status === "error") {
      if (!call.muted) resetCall();
      st.ears = "off";
      endHearing();
      clearMeter();
    }
    if (status === "on") {
      if (call.started === null) {
        call.started = performance.now();
        call.timer = setInterval(tick, 1000);
      }
      st.earsMode = Mic.settings.mode;
    }
    view();
  });
  Mic.on("level", (rms) => {
    if (micPanel.open) micLevel.style.width = Math.min(100, Math.sqrt(rms * 8) * 100) + "%";
    if (Mic.status === "on" && (!st.speaking || st.ears === "hearing")) level(rms);
  });
  Mic.on("draft", (text) => {
    const next = [input.value.trimEnd(), text.trim()].filter(Boolean).join(" ");
    input.value = next;
    autosize();
    if (next.length > input.maxLength) {
      add("m-error", "This draft is too long to send. Shorten it first.");
    }
    (transcript.hidden ? input : reply).focus();
  });
  Mic.on("devices", (devices) => {
    const current = Mic.settings.deviceId;
    deviceSel.textContent = "";
    deviceSel.append(new Option("System default", ""));
    devices.forEach((d, i) => deviceSel.append(new Option(d.label || `Microphone ${i + 1}`, d.deviceId)));
    deviceSel.value = devices.some((d) => d.deviceId === current) ? current : "";
  });
  deviceSel.addEventListener("change", () => Mic.set("deviceId", deviceSel.value));

  function slider(id, name, fmt) {
    const el = $(id),
      out = $(id + "-v");
    el.value = Mic.settings[name];
    out.textContent = fmt(+el.value);
    el.addEventListener("input", () => {
      out.textContent = fmt(+el.value);
      Mic.set(name, +el.value);
    });
  }
  slider("mic-gain", "gain", (v) => Math.round(v * 100) + "%");
  const pause = $("mic-pat");
  pause.value = String(Mic.settings.patience);
  if (!pause.value) pause.add(new Option(Mic.settings.patience + "×", Mic.settings.patience, true, true));
  pause.onchange = () => Mic.set("patience", +pause.value);
  const modeSel = $("mic-mode"),
    modeHelp = $("mic-mode-help");
  function showMode() {
    modeHelp.textContent =
      modeSel.value === "dictate"
        ? "Speech goes into the message box. Check the text and press Send when ready."
        : "Juno replies when you pause. Mute the mic to keep nearby conversations private.";
  }
  modeSel.value = Mic.settings.mode;
  showMode();
  modeSel.addEventListener("change", () => {
    Mic.set("mode", modeSel.value);
    st.earsMode = modeSel.value;
    showMode();
    view();
  });
  for (const [id, name] of [
    ["mic-ns", "noiseSuppression"],
    ["mic-ec", "echoCancellation"],
    ["mic-agc", "autoGainControl"],
    ["mic-sounds", "sounds"],
  ]) {
    const el = $(id);
    el.checked = Mic.settings[name];
    el.addEventListener("change", () => Mic.set(name, el.checked));
  }
  // ── where Juno's voice plays ──
  const sound = $("sound");
  sound.value = Sound.where;
  sound.onchange = () => Sound.setWhere(sound.value);
  Sound.on("status", (status) => {
    sound.options[0].textContent =
      status === "other"
        ? "Other tab · take over"
        : status === "offline"
          ? "Reconnecting…"
          : "This browser tab";
    if (status === "other") sound.selectedIndex = -1;
    else sound.value = Sound.where;
  });

  // ── presence: while this page is visible, the server keeps Juno's next turn warm ──
  const isVisible = () => document.visibilityState === "visible";
  function reportPresence() {
    if (isVisible()) post("/api/warm").catch(() => {});
  }
  document.addEventListener("visibilitychange", reportPresence);
  setInterval(() => {
    if (isVisible()) reportPresence();
  }, 60000);

  let lastTypingHint = 0;
  input.addEventListener("input", () => {
    // about to send something
    const now = Date.now();
    if (input.value.trim() && now - lastTypingHint > 20000) {
      lastTypingHint = now;
      post("/api/warm").catch(() => {});
    }
  });

  window.addEventListener("juno-recognition", (e) => {
    st.needsModel = !e.detail.ready;
    view();
  });
  const stream = new EventSource("/api/events");
  stream.onmessage = (m) => onEvent(JSON.parse(m.data));
  stream.onerror = () => {
    st.connected = false;
    view();
  };
  view();
  reportPresence();
})();
