/* The first entry is the shared active session. Unsent drafts stay in this tab. */
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const app = $("app"),
    sidebar = $("sidebar"),
    search = $("search"),
    input = $("input");
  const narrow = matchMedia("(max-width: 980px)");
  const drafts = new Map();
  let list = [],
    toastTimer;

  window.notifyUser = (message) => {
    clearTimeout(toastTimer);
    $("toast").textContent = message;
    $("toast").hidden = false;
    toastTimer = setTimeout(() => {
      $("toast").hidden = true;
    }, 4500);
  };

  function toggle(open) {
    app.classList.toggle("drawer", narrow.matches && open);
    app.classList.toggle("collapsed", !narrow.matches && !open);
    $("workspace").inert = narrow.matches && open;
    $("sidebar-toggle").setAttribute("aria-expanded", String(open));
    if (narrow.matches) {
      if (open) $("hide-side").focus();
      else if (sidebar.contains(document.activeElement)) $("sidebar-toggle").focus();
    }
  }
  function closeDrawer() {
    if (narrow.matches) toggle(false);
  }
  narrow.onchange = () => toggle(!narrow.matches);
  narrow.onchange();
  $("sidebar-toggle").onclick = () => toggle(narrow.matches || app.classList.contains("collapsed"));
  $("hide-side").onclick = $("scrim").onclick = () => toggle(false);
  sidebar.querySelector("nav").addEventListener("click", closeDrawer, true);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && app.classList.contains("drawer")) {
      event.preventDefault();
      closeDrawer();
    }
  });

  const title = (s) => s.title || "New conversation";
  const shortcut = /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘" : "Ctrl";
  document.querySelectorAll("kbd").forEach((el) => (el.textContent = el.textContent.replace("⌘", shortcut)));
  document.addEventListener("keydown", (e) => {
    if (!(e.metaKey || e.ctrlKey) || e.altKey || document.querySelector("dialog[open]")) return;
    const key = e.key.toLowerCase();
    if (!["k", ",", "n"].includes(key)) return;
    e.preventDefault();
    if (key === "k") {
      toggle(true);
      search.focus();
      search.select();
    } else $(key === "," ? "mic-more" : "new-session").click();
  });
  function day(updated) {
    const midnight = new Date();
    midnight.setHours(0, 0, 0, 0);
    if (updated * 1000 >= midnight) return "Today";
    midnight.setDate(midnight.getDate() - 1);
    if (updated * 1000 >= midnight) return "Yesterday";
    midnight.setDate(midnight.getDate() - 6);
    return updated * 1000 >= midnight ? "Previous 7 days" : "Older";
  }
  async function change(path, method = "POST") {
    try {
      const r = await fetch("/api/sessions" + path, { method });
      if (!r.ok) throw new Error((await r.json()).detail);
      search.value = "";
      render();
      if (method === "POST") {
        closeDrawer();
        window.dispatchEvent(new CustomEvent("show-transcript", { detail: !!path }));
      }
    } catch (e) {
      notifyUser(e.message);
    }
  }

  function render() {
    const query = search.value.toLowerCase().trim();
    const rows = [];
    let group;
    for (const session of [...list].sort((a, b) => b.updated - a.updated)) {
      if (!session.title) continue;
      if (!title(session).toLowerCase().includes(query)) continue;
      if (group !== day(session.updated)) {
        group = day(session.updated);
        const heading = document.createElement("h2");
        heading.textContent = group;
        rows.push(heading);
      }
      const active = session === list[0];
      const row = document.createElement("div");
      row.className = "history" + (active ? " current" : "");
      const open = document.createElement("button");
      open.setAttribute("aria-current", String(active));
      open.title = title(session);
      const name = document.createElement("strong");
      name.textContent = open.title;
      open.innerHTML =
        '<svg aria-hidden="true"><use href="/static/icons.svg#' +
        (session.voice ? "voices" : "chat") +
        '"/></svg>';
      open.append(name);
      open.onclick = () => {
        if (!active) return change("/" + session.id);
        closeDrawer();
        window.dispatchEvent(new CustomEvent("show-transcript", { detail: true }));
      };
      row.append(open);
      if (session.title) {
        const remove = document.createElement("button");
        remove.className = "icon";
        remove.innerHTML = '<svg aria-hidden="true"><use href="/static/icons.svg#trash"/></svg>';
        remove.title = "Delete session";
        remove.setAttribute("aria-label", "Delete " + title(session));
        remove.onclick = () => {
          if (confirm("Remove “" + title(session) + "” from Juno? This clears its local conversation.")) {
            change("/" + session.id, "DELETE");
          }
        };
        row.append(remove);
      }
      rows.push(row);
    }
    if (!rows.length && query) {
      const empty = document.createElement("p");
      empty.className = "no-match";
      empty.textContent = "No matching conversations";
      rows.push(empty);
    }
    $("sessions").replaceChildren(...rows);
  }

  search.oninput = render;
  $("new-session").onclick = () => change("");
  window.Sessions = {
    get current() {
      return list[0]?.id;
    },
    update(sessions) {
      const current = sessions[0],
        previous = list[0];
      if (previous && previous.id !== current.id) {
        drafts.set(previous.id, input.value);
        input.value = drafts.get(current.id) || "";
        input.dispatchEvent(new Event("input"));
      }
      for (const key of drafts.keys()) {
        if (!sessions.some((s) => s.id === key)) drafts.delete(key);
      }
      list = sessions;
      document.title = current.title ? title(current) + " · Juno" : "Juno · Voice assistant";
      render();
    },
  };
})();
