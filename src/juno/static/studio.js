/* Settings are validated and committed by the running server. DOM text is always untrusted. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const dialog = $("studio"),
    note = $("feedback"),
    banner = $("setup-banner");
  const labels = {
    codex: "Codex",
    claude: "Claude",
    ratts: "Ratts · Pocket TTS",
    external: "External service",
  };
  let state,
    category = "voice",
    agent,
    preview,
    poll,
    pending = false,
    voices = [];
  const mb = (n) => Math.ceil(n / 1e6) + " MB";
  const text = (tag, content) => {
    const node = document.createElement(tag);
    node.textContent = content;
    return node;
  };
  const action = (label, cls, click) => {
    const b = text("button", label);
    b.className = cls;
    b.onclick = click;
    return b;
  };
  function feedback(message = "", error = false) {
    if (!dialog.open) {
      if (message) notifyUser(message);
      else $("toast").hidden = true;
      return;
    }
    note.textContent = message;
    note.classList.toggle("error", error);
  }
  async function request(url, method = "GET", body, headers = {}) {
    const r = await fetch(url, { method, body, headers });
    if (!r.ok) {
      const data = await r.json().catch(() => ({}));
      throw new Error(
        typeof data.detail === "string" ? data.detail : data.detail?.[0]?.msg || "Request failed. Try again.",
      );
    }
    return r.headers.get("Content-Type")?.includes("audio/") ? r.blob() : r.json();
  }
  const post = (url, data, method = "POST") =>
    request(url, method, JSON.stringify(data), { "Content-Type": "application/json" });
  async function run(status, work) {
    if (pending) return;
    pending = true;
    feedback(status);
    dialog.setAttribute("aria-busy", "true");
    try {
      await work();
    } catch (e) {
      feedback(e.message, true);
    } finally {
      pending = false;
      dialog.removeAttribute("aria-busy");
    }
  }
  function activeModel() {
    return state?.models.find((m) => m.id === state.preferences.asr);
  }
  function summary() {
    const p = state.preferences,
      selected = activeModel();
    $("summary-agent").textContent = labels[p.agent];
    $("summary-model").textContent = state.active_model;
    $("agent-icon").setAttribute("href", "/static/icons.svg#" + p.agent);
    $("pick-agent").title = agentSummary();
    $("pick-agent").setAttribute("aria-label", agentSummary() + ", change agent");

    const missing = !state.agents[p.agent];
    const noMic = state.enabled && (!selected.installed || state.ears_error);
    window.dispatchEvent(new CustomEvent("juno-recognition", { detail: { ready: !noMic } }));
    banner.hidden = !(missing || noMic || state.audio_error);
    banner.textContent = missing
      ? "Connect Claude or Codex to start →"
      : noMic
        ? "Set up speech recognition to use the microphone →"
        : "Check speech output →";
    banner.onclick = () => open(missing ? "agent" : noMic ? "recognition" : "voice");
  }
  function icon(id) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    const use = document.createElementNS(svg.namespaceURI, "use");
    use.setAttribute("href", "/static/icons.svg#" + id);
    svg.setAttribute("aria-hidden", "true");
    svg.append(use);
    return svg;
  }
  function row(title, detail, active, tag = "div") {
    const el = document.createElement(tag),
      info = document.createElement("div");
    el.className = "entry" + (active ? " active" : "");
    info.append(text("strong", title), text("small", detail));
    el.append(info);
    return el;
  }
  function renderModels() {
    const job = state.job,
      downloading = job?.status === "downloading";
    $("models").replaceChildren();
    for (const m of state.models) {
      const active = m.id === state.preferences.asr && m.installed;
      const el = row(
        m.name,
        active ? "Selected for transcription" : m.installed ? "Installed on this device" : "Not installed",
        active,
      );
      el.title = m.detail;
      el.prepend(icon("models"));
      const install = () =>
        run("Starting download…", async () => {
          await request("/api/models/" + m.id, "POST");
          feedback();
          await refresh();
        });
      if (job?.id === m.id && downloading) {
        el.append(
          action("Cancel", "secondary", () =>
            run("Cancelling…", async () => {
              await request("/api/cancel-download", "POST");
              feedback();
            }),
          ),
        );
      } else if (!m.installed || (active && state.ears_error)) {
        const button = action(m.installed ? "Repair" : "Get " + mb(m.missing), "secondary", install);
        button.disabled = downloading;
        el.append(button);
      } else if (active) el.append(text("span", "✓  In use"));
      else {
        if (m.id !== "compact")
          el.append(
            action("Remove", "danger", () =>
              run("", async () => {
                if (!confirm("Remove " + m.name + " from this device?")) return;
                await request("/api/models/" + m.id, "DELETE");
                await refresh();
              }),
            ),
          );
        el.append(action("Use model", "secondary", () => apply({ asr: m.id }, m.name + " is ready.")));
      }
      $("models").append(el);
    }
    const panel = $("installation");
    panel.replaceChildren();
    if (downloading) {
      const bar = document.createElement("progress");
      if (job.total) {
        bar.max = job.total;
        bar.value = job.received;
      }
      panel.append(
        bar,
        text("span", job.total ? mb(job.received) + " of " + mb(job.total) : "Checking files…"),
      );
    } else if (state.ears_error) panel.textContent = state.ears_error;
    else if (job)
      panel.textContent =
        job.error || (job.status === "installed" ? "Download verified." : "Download cancelled.");
  }
  function agentSummary() {
    return [labels[state.preferences.agent], state.active_model, state.preferences.effort + " effort"].join(
      " · ",
    );
  }
  function showCustomModel() {
    $("custom-model-field").hidden = $("model").value !== "@custom";
  }
  function updateAgent() {
    showCustomModel();
    const effort = $("effort-level").value;
    const p = state.preferences;
    for (const b of $("effort").children) b.setAttribute("aria-pressed", String(b.value === effort));
    $("apply-agent").hidden = p.agent === agent && p.model === modelValue() && p.effort === effort;
  }
  function modelValue() {
    return $("model").value === "@custom" ? $("custom-model").value.trim() : $("model").value;
  }
  $("model").onchange = $("effort-level").onchange = $("custom-model").oninput = updateAgent;
  for (const b of $("effort").children)
    b.onclick = () => {
      $("effort-level").value = b.value;
      updateAgent();
    };
  function renderAgents() {
    const saved = agent === state.preferences.agent;
    const model = saved ? state.preferences.model : "";
    const models = state.agent_models[agent];
    const custom = model && !models.includes(model);
    const defaultLabel = agent === "claude" ? "Default (Haiku)" : "CLI default";
    $("model").replaceChildren(
      new Option(defaultLabel, ""),
      ...models.map((id) => new Option(id, id)),
      new Option("Custom model…", "@custom"),
    );
    $("model").value = custom ? "@custom" : model;
    $("custom-model").value = custom ? model : "";
    showCustomModel();
    $("effort-level").value = saved ? state.preferences.effort : "low";
    $("advanced-effort").open = ["xhigh", "max"].includes($("effort-level").value);
    updateAgent();
    $("agent-list").replaceChildren();
    for (const key of ["claude", "codex"]) {
      const selected = agent === key;
      const desc = state.agents[key]
        ? "CLI installed"
        : "Install " + (key === "claude" ? "Claude Code" : "Codex CLI") + " to use this agent";
      const el = row(labels[key], desc, selected, "button");
      el.setAttribute("aria-pressed", String(selected));
      el.prepend(icon(key));
      el.disabled = !state.agents[key];
      el.title = desc;
      if (selected) el.append(icon("check"));
      el.onclick = () => {
        if (agent !== key) {
          agent = key;
          renderAgents();
        }
      };
      $("agent-list").append(el);
    }
    $("agent-note").textContent =
      (agent === "claude"
        ? "Sign in with claude auth login. Tools " + (state.tools || "disabled")
        : "Sign in with codex login. " +
          (state.codex_write ? "Workspace writes enabled" : "Read-only sandbox")) + ".";
    $("apply-agent").disabled = !state.agents[agent];
  }
  function renderVoice() {
    const local = $("provider").value === "ratts";
    $("enroll").hidden = $("preview").hidden = !local;
    $("erase").hidden = !local || $("voice-name").value === state.builtin_voice;
    $("apply-voice").disabled = !$("voice-name").value;
    $("clone").disabled = state.cloning === false;
    $("voice-note").textContent = !local
      ? "Spoken replies will be sent to the configured endpoint."
      : state.audio_error ||
        (state.cloning === false
          ? "To clone, accept the model terms at huggingface.co/kyutai/pocket-tts, run hf auth login and restart Juno."
          : "");
  }
  async function voiceOptions(selected) {
    voices = $("provider").value === "ratts" ? state.voices : await request("/api/external-voices");
    $("voice-name").replaceChildren(
      ...voices.map((name) => new Option(name, name, false, selected === name)),
    );
    renderVoice();
  }
  async function refresh() {
    clearTimeout(poll);
    state = await request("/api/settings");
    summary();
    renderModels();
    if (state.job?.status === "downloading") poll = setTimeout(() => refresh().catch(showError), 500);
    if (dialog.open && category === "voice") renderVoice();
  }
  function showError(e) {
    feedback(e.message, true);
  }
  async function open(section) {
    stopAudio();
    category = section;
    dialog.dataset.panel = section;
    $("studio-title").textContent =
      section === "agent" ? "Agent" : section === "voice" ? "Voice library" : "Settings";
    for (const panel of dialog.querySelectorAll(".panes > section")) panel.hidden = panel.id !== section;
    for (const b of dialog.querySelectorAll("nav button"))
      b.setAttribute("aria-pressed", String(b.dataset.panel === section));
    if (section === "agent") {
      const rect = $("pick-agent").getBoundingClientRect();
      dialog.style.setProperty("--anchor", Math.max(8, Math.min(rect.left, innerWidth - 312)) + "px");
    }
    if (section === "audio") Mic.listDevices().catch(showError);
    if (!dialog.open) dialog.showModal();
    dialog.querySelector(".panes").scrollTop = 0;
    if (!pending) feedback();
    try {
      await refresh();
      if (category !== section || !dialog.open) return;
      const p = state.preferences;
      if (section === "agent") {
        agent = p.agent;
        renderAgents();
      } else if (section === "voice") {
        $("provider").replaceChildren(
          ...state.providers.map((k) => new Option(labels[k], k, false, k === p.tts)),
        );
        await voiceOptions(p.voice);
      }
    } catch (e) {
      showError(e);
    }
  }
  function apply(changes, success) {
    run("Applying settings…", async () => {
      stopAudio();
      state = await post("/api/settings", { ...state.preferences, ...changes }, "PUT");
      summary();
      renderModels();
      if (changes.agent && category === "agent") dialog.close();
      feedback(success);
    });
  }
  const choices = $("choices"),
    quick = $("quick-preview");
  let previewId = 0;
  const more = $("more");
  function menu(open) {
    choices.hidden = !open;
    more.setAttribute("aria-expanded", String(open));
    if (open) choices.querySelector("button").focus();
  }
  $("new-menu").onclick = () => $("new-session").click();
  more.onclick = () => menu(choices.hidden);
  choices.addEventListener("click", () => menu(false), true);
  document.addEventListener("pointerdown", (e) => {
    if (!more.contains(e.target) && !choices.contains(e.target)) menu(false);
  });
  document.addEventListener("focusin", (e) => {
    if (!more.contains(e.target) && !choices.contains(e.target)) menu(false);
  });
  document.addEventListener("keydown", (e) => {
    if (!choices.hidden && e.key === "Escape") {
      menu(false);
      more.focus();
    }
  });
  dialog.addEventListener("click", (e) => {
    const r = dialog.getBoundingClientRect();
    if (
      e.target === dialog &&
      (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)
    )
      dialog.close();
  });
  function sampleState(active) {
    $("preview").textContent = active ? "Stop sample" : "Play sample";
  }
  function stopAudio() {
    previewId++;
    if (preview) {
      preview.pause();
      URL.revokeObjectURL(preview.src);
      preview = null;
    }
    sampleState(false);
  }
  function playSample(voice) {
    if (preview) return stopAudio();
    if (Mic.status === "on" || Mic.status === "starting") {
      feedback("Mute the microphone before playing a sample.", true);
      return;
    }
    run("Generating sample…", async () => {
      const id = ++previewId;
      const blob = await post("/v1/audio/speech", {
        voice,
        input: "Hello. I’m Juno. How can I help you today?",
        response_format: "wav",
      });
      if (previewId !== id) return;
      preview = new Audio(URL.createObjectURL(blob));
      preview.onended = stopAudio;
      try {
        await preview.play();
      } catch (err) {
        stopAudio();
        throw err;
      }
      sampleState(true);
      feedback();
    });
  }
  $("preview").onclick = () => playSample($("voice-name").value);
  quick.onclick = () => {
    if (Sound.where === "tab" && Sound.status !== "tab") {
      Sound.setWhere("tab");
      feedback("Connecting tab audio. Try again in a moment.");
      return;
    }
    run("Playing test sound…", async () => {
      await request("/api/test-sound?output=" + Sound.where, "POST");
      feedback();
    });
  };
  window.addEventListener("juno-turn", stopAudio);
  Mic.on("status", (e) => {
    if (e.status === "starting") stopAudio();
  });
  $("provider").onchange = () => {
    stopAudio();
    $("voice-name").replaceChildren();
    renderVoice();
    voiceOptions().catch(showError);
  };
  $("voice-name").onchange = () => {
    stopAudio();
    renderVoice();
  };
  $("apply-voice").onclick = () =>
    apply({ tts: $("provider").value, voice: $("voice-name").value }, "Voice saved.");
  $("apply-agent").onclick = () => {
    const custom = $("model").value === "@custom";
    const model = modelValue();
    if (custom && !model) return feedback("Enter a model ID.", true);
    const effort = $("effort-level").value;
    if (
      (state.preferences.model !== model ||
        state.preferences.agent !== agent ||
        state.preferences.effort !== effort) &&
      $("log").children.length &&
      !confirm("Switching starts a new conversation. Continue?")
    )
      return;
    apply({ agent, model, effort }, "Agent preferences saved.");
  };
  $("erase").onclick = () =>
    run("", async () => {
      const voice = $("voice-name").value;
      if (!confirm("Permanently delete the local voice profile “" + voice + "”?")) return;
      stopAudio();
      await request("/api/voices/" + encodeURIComponent(voice), "DELETE");
      await refresh();
      await voiceOptions(state.preferences.voice);
      feedback("Voice removed.");
    });
  const clip = $("clip");
  clip.onchange = () => {
    const f = clip.files[0];
    $("file-label").textContent = f?.name || "Drop a clip or browse files";
    if (f && !$("new-name").value)
      $("new-name").value = f.name
        .replace(/\.[^.]+$/, "")
        .toLowerCase()
        .replace(/[^a-z0-9_-]+/g, "-")
        .slice(0, 40);
  };
  for (const type of ["dragenter", "dragleave", "drop"])
    $("drop").addEventListener(type, () => $("drop").classList.toggle("over", type === "dragenter"));
  $("enroll").onsubmit = (e) => {
    e.preventDefault();
    run("Creating voice on this device…", async () => {
      const name = $("new-name").value;
      const file = clip.files[0];
      if (file.size > 16 * 1024 * 1024) throw new Error("Choose a clip smaller than 16 MiB.");
      await request("/api/voices/" + encodeURIComponent(name), "POST", file, { "X-Voice-Consent": "yes" });
      $("enroll").reset();
      clip.onchange();
      await refresh();
      await voiceOptions(name);
      dialog.querySelector(".panes").scrollTop = 0;
      feedback("Voice created. Play a sample or select Use voice.");
    });
  };
  dialog.onclose = () => {
    stopAudio();
    $("enroll").reset();
    clip.onchange();
  };
  $("studio-close").onclick = () => dialog.close();

  for (const b of document.querySelectorAll("[data-panel]")) b.onclick = () => open(b.dataset.panel);
  window.needsModel = () => {
    if (activeModel()?.installed && !state.ears_error) return false;
    open("recognition");
    return true;
  };
  window.addEventListener("juno-settings", () => refresh().catch(showError));
  refresh().catch(showError);
})();
