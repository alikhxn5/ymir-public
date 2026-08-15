/* YMIR web app: vanilla JS, offline, matches the shared web.py contract.
   One screen: chat + live monitors. Extra rites (task grid, machine control)
   live behind the overflow button as full-screen layers. Degrades cleanly
   when the API is out of reach (off tailnet / daemon down): the shell still
   renders, the strip reads SEVERED, and nothing prompts or spams. */
(() => {
  "use strict";

  // ------------------------------------------------------- identity / auth
  function getSession() {
    let s = localStorage.getItem("ymir_session");
    if (!s) {
      s = (crypto.randomUUID && crypto.randomUUID()) ||
        "xxxxxxxxyxxx".replace(/[xy]/g, () => (Math.random() * 16 | 0).toString(16));
      localStorage.setItem("ymir_session", s);
    }
    return s;
  }
  // Prompt for the token only when the server is reachable and rejects us,
  // never at boot: an off-tailnet open should not open with a prompt.
  let promptDeclined = false;
  function getToken(force) {
    let t = localStorage.getItem("ymir_token");
    if ((!t || force) && !promptDeclined) {
      t = (prompt("Ymir access token:") || "").trim();
      if (t) { localStorage.setItem("ymir_token", t); promptDeclined = false; apiSealed = false; }
      else promptDeclined = true;
    }
    return t || "";
  }
  const SESSION = getSession();
  let TOKEN = localStorage.getItem("ymir_token") || "";
  // All fetch() calls authenticate via the Authorization header (never the
  // URL, so the token stays out of history/logs). withToken is ONLY for the
  // places a header is impossible: media element src/href (/api/file) and
  // the WebSocket URL. The server keeps ?token= as a deprecated fallback.
  const withToken = (u) => u + (u.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(TOKEN);
  const authHeaders = () => ({ Authorization: "Bearer " + TOKEN });

  // ------------------------------------------------------------- DOM utils
  const $ = (id) => document.getElementById(id);
  const el = (tag, cls) => { const e = document.createElement(tag); if (cls) e.className = cls; return e; };
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"]/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

  const chatLog = $("chat-log");
  const input = $("msg-input");
  const sendBtn = $("send-btn");
  const connDot = $("conn-dot");

  let pending = [];        // staged uploads: {name, path, kind}
  let typingEl = null;     // "on it" indicator element
  let lastTime = 0;        // for timestamp separators

  // ------------------------------------------------------ layers (rites)
  // The extra surfaces live behind one overflow button, not a tab bar.
  const layers = { do: $("panel-do"), control: $("panel-control") };
  let activeLayer = null;
  function openLayer(name) {
    closeLayer();
    const lay = layers[name];
    if (!lay) return;
    activeLayer = name;
    lay.classList.remove("hidden");
    lay.setAttribute("aria-hidden", "false");
    if (name === "do") loadCapabilities();
    if (name === "control") setTimeout(() => controlInput && controlInput.focus(), 60);
  }
  function closeLayer() {
    if (!activeLayer) return;
    const lay = layers[activeLayer];
    lay.classList.add("hidden");
    lay.setAttribute("aria-hidden", "true");
    if (activeLayer === "control") stopScreen();
    activeLayer = null;
  }
  document.querySelectorAll(".layer-close").forEach((b) => b.addEventListener("click", closeLayer));
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { closeAllSheets(); closeLayer(); }
  });

  // overflow sheet
  function openOverflow() { $("sheet-scrim").classList.remove("hidden"); $("overflow-sheet").classList.remove("hidden"); }
  function closeAllSheets() {
    ["overflow-sheet", "attach-sheet", "param-sheet"].forEach((id) => $(id).classList.add("hidden"));
    $("sheet-scrim").classList.add("hidden");
    paramCtx = null;
  }
  $("overflow-btn").addEventListener("click", openOverflow);
  document.querySelectorAll("#overflow-sheet [data-open]").forEach((b) => {
    b.addEventListener("click", () => { closeAllSheets(); openLayer(b.dataset.open); });
  });
  document.querySelector("#overflow-sheet .sheet-cancel").addEventListener("click", closeAllSheets);

  // --------------------------------------------------------- message render
  function scrollChat() { chatLog.scrollTop = chatLog.scrollHeight; }

  // iOS on-screen keyboard: the layout viewport does not shrink, the keyboard
  // just covers it. Track the visual viewport and expose the overlap as
  // --kb; the CSS lifts the composer/sheets by that amount.
  if (window.visualViewport) {
    const vv = window.visualViewport;
    let kbLast = -1;
    const onVV = () => {
      const kb = Math.max(0, Math.round(window.innerHeight - vv.height - vv.offsetTop));
      if (kb === kbLast) return;
      kbLast = kb;
      document.documentElement.style.setProperty("--kb", kb + "px");
      if (kb > 0) requestAnimationFrame(scrollChat);
    };
    vv.addEventListener("resize", onVV);
    vv.addEventListener("scroll", onVV);
  }
  const HHMM = (d) => d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });

  function maybeTimeSep(ts) {
    const t = ts || Date.now();
    if (t - lastTime > 5 * 60 * 1000) {
      const d = new Date(t);
      const s = el("div", "time-sep");
      s.textContent = HHMM(d);
      chatLog.appendChild(s);
    }
    lastTime = t;
  }

  // renders one message; mine=true is right/bone. files: [{name,url}]. atts: staged uploads.
  function addMessage(mine, text, files, atts) {
    maybeTimeSep(Date.now());
    const row = el("div", "row " + (mine ? "mine" : "theirs"));

    (atts || []).forEach((a) => appendMedia(row, mine, a.kind, a.path, a.name));
    (files || []).forEach((f) => {
      const kind = guessKind(f.name);
      appendMedia(row, mine, kind, f.url, f.name, true);
    });

    if (text && text.trim()) {
      const b = el("div", "bubble");
      b.innerHTML = linkify(esc(text));
      row.appendChild(b);
    }
    chatLog.appendChild(row);
    scrollChat();
    return row;
  }

  function addNote(text, cls) {
    const n = el("div", "sys-note" + (cls ? " " + cls : ""));
    n.textContent = text;
    chatLog.appendChild(n);
    scrollChat();
    return n;
  }

  function guessKind(name) {
    const n = (name || "").toLowerCase();
    if (/\.(png|jpe?g|gif|webp|heic|bmp)$/.test(n)) return "image";
    if (/\.(m4a|mp3|wav|ogg|aac|caf|webm)$/.test(n)) return "audio";
    return "file";
  }

  // url may be a server "/api/file?path=" url OR a raw server path we must wrap
  function fileHref(url) {
    if (/^https?:|^\/api\//.test(url)) return withToken(url);
    return withToken("/api/file?path=" + encodeURIComponent(url));
  }

  function appendMedia(row, mine, kind, url, name, isServerFile) {
    const href = fileHref(url);
    if (kind === "image") {
      const img = el("img", "msg-photo");
      img.src = href; img.alt = name || "photo";
      row.appendChild(img);
    } else if (kind === "audio") {
      row.appendChild(audioBubble(mine, href));
    } else {
      const a = el("a", "file-chip");
      a.href = href; a.setAttribute("download", name || "file");
      const fi = el("span", "fi"); fi.textContent = "\u{1F4C4}";
      const meta = el("span");
      const fn = el("span", "fname"); fn.textContent = name || "file";
      const fs = el("span", "fsub"); fs.textContent = "tap to download";
      meta.appendChild(fn); meta.appendChild(fs);
      a.appendChild(fi); a.appendChild(meta);
      row.appendChild(a);
    }
  }

  function audioBubble(mine, href) {
    const b = el("div", "bubble audio-bubble");
    const audio = new Audio(href);
    const play = el("button", "play");
    play.innerHTML = '<svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>';
    const wave = el("div", "wave");
    for (let i = 0; i < 22; i++) { const bar = el("i"); bar.style.height = (20 + Math.abs(Math.sin(i * 1.7)) * 70) + "%"; wave.appendChild(bar); }
    const dur = el("span", "dur"); dur.textContent = "0:00";
    audio.addEventListener("loadedmetadata", () => { if (isFinite(audio.duration)) dur.textContent = fmtDur(audio.duration); });
    audio.addEventListener("ended", () => { b.classList.remove("playing"); play.innerHTML = '<svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>'; });
    play.addEventListener("click", () => {
      if (audio.paused) { audio.play(); b.classList.add("playing"); play.innerHTML = '<svg viewBox="0 0 24 24"><path d="M7 5h4v14H7zM13 5h4v14h-4z"/></svg>'; }
      else { audio.pause(); b.classList.remove("playing"); play.innerHTML = '<svg viewBox="0 0 24 24"><path d="M8 5v14l11-7z"/></svg>'; }
    });
    b.appendChild(play); b.appendChild(wave); b.appendChild(dur);
    return b;
  }
  const fmtDur = (s) => { s = Math.round(s); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); };

  function linkify(html) {
    return html.replace(/(https?:\/\/[^\s<]+)/g, '<a href="$1" target="_blank" rel="noopener">$1</a>');
  }

  function showTyping(text) {
    clearTyping();
    const row = el("div", "row theirs");
    const b = el("div", "bubble typing");
    if (text) { b.className = "bubble"; b.textContent = text; }
    else b.innerHTML = "<i></i><i></i><i></i>";
    row.appendChild(b);
    chatLog.appendChild(row);
    typingEl = row;
    scrollChat();
  }
  function clearTyping() { if (typingEl) { typingEl.remove(); typingEl = null; } }

  // ------------------------------------------------------------ WebSocket
  let ws = null, backoff = 1000, redial = null;
  let offlineNote = null;      // single offline pill in the chat, never spammed
  function markOffline() {
    if (!offlineNote) offlineNote = addNote("severed · rebinding", "offline");
  }
  function markOnline() {
    if (offlineNote) { offlineNote.remove(); offlineNote = null; }
  }
  function wsUrl() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    return proto + "//" + location.host + "/ws?session=" +
      encodeURIComponent(SESSION) + "&token=" + encodeURIComponent(TOKEN);
  }
  function connect() {
    // A shard tap can dial while an outage close still has a redial queued
    // (up to 15s out). Orphan it, or both dial and every reply renders twice.
    clearTimeout(redial); redial = null;
    ws = new WebSocket(wsUrl());
    ws.onopen = () => { backoff = 1000; connDot.classList.add("up"); markOnline(); };
    ws.onmessage = (ev) => {
      let f; try { f = JSON.parse(ev.data); } catch { return; }
      if (f.type === "interim") { showTyping(f.text || "on it"); return; }
      // Proactive: an approval prompt, a scheduler job, an agent report. It
      // RENDERS but never resolves anything — a pending Control command is
      // still waiting for its own answer. Routing it to the panel keeps the
      // approval gate visible while CONTROL is open (the overlay hides the
      // main chat entirely), without spending the command's pending slot.
      if (f.type === "notice") {
        if (controlPending.length) controlAppend("ymir", f.text || "");
        else addMessage(false, f.text, f.files);
        return;
      }
      if (f.type === "reply") {
        clearTyping();
        // the terminal frame, and the only kind that closes a Control command
        if (controlResolve(f.text)) return;
        addMessage(false, f.text, f.files);
      }
    };
    ws.onclose = (ev) => {
      connDot.classList.remove("up"); ws = null;
      if (ev.code === 4401) {
        // reachable but rejected: this is the one moment a prompt makes sense
        localStorage.removeItem("ymir_token");
        TOKEN = getToken(true);
        // Declined (or suppressed in a background tab): STOP. Redialing
        // cannot succeed without a token; it only writes an auth-failure
        // line to the server log every 15s, forever. The conn shard is the
        // way back in; until then the strip says why the socket is shut.
        if (!TOKEN) { setStripWord("sealed"); return; }
        backoff = 1000;   // fresh token: retry now, not on an outage's clock
      } else {
        markOffline();
      }
      redial = setTimeout(connect, backoff);
      backoff = Math.min(backoff * 2, 15000);
    };
    ws.onerror = () => { try { ws.close(); } catch {} };
  }
  const wsReady = () => ws && ws.readyState === WebSocket.OPEN;

  // tapping the conn shard re-opens the token prompt after a declined one,
  // and revives the socket (and the api polls) a declined prompt sealed shut
  connDot.addEventListener("click", () => {
    promptDeclined = false;
    if (!TOKEN) TOKEN = getToken(true);
    if (TOKEN) apiSealed = false;
    if (TOKEN && !ws) connect();
  });

  // send {type:"msg", text, attachments:[paths]}
  function sendMessage(text, atts) {
    const attPaths = (atts || []).map((a) => a.path);
    addMessage(true, text, null, atts);
    if (!wsReady()) { markOffline(); return; }
    ws.send(JSON.stringify({ type: "msg", text: text || "", attachments: attPaths }));
    showTyping();
  }

  // ------------------------------------------------------------- composer
  input.addEventListener("input", () => {
    sendBtn.disabled = !input.value.trim() && pending.length === 0;
  });
  function submit() {
    const text = input.value.trim();
    if (!text && pending.length === 0) return;
    const atts = pending.slice();
    input.value = ""; pending = []; renderTray(); sendBtn.disabled = true;
    sendMessage(text, atts);
  }
  sendBtn.addEventListener("click", submit);
  input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); submit(); } });

  // ------------------------------------------------------------ attachments
  const filePhoto = $("file-photo");
  const fileAny = $("file-any");
  const tray = $("attach-tray");

  $("plus-btn").addEventListener("click", openAttachSheet);
  document.querySelectorAll("#attach-sheet .sheet-item, #attach-sheet .sheet-cancel").forEach((b) => {
    b.addEventListener("click", () => {
      const act = b.dataset.act;
      closeAllSheets();
      if (act === "photo") filePhoto.click();
      else if (act === "file") fileAny.click();
      else if (act === "record") startRecording();
    });
  });
  $("sheet-scrim").addEventListener("click", closeAllSheets);

  filePhoto.addEventListener("change", () => handlePicked(filePhoto));
  fileAny.addEventListener("change", () => handlePicked(fileAny));

  async function handlePicked(inputEl) {
    const file = inputEl.files && inputEl.files[0];
    inputEl.value = "";
    if (!file) return;
    await uploadAndStage(file);
  }

  // POST /api/upload  (multipart field "file", Bearer auth) -> {name, path, kind}
  async function uploadFile(file) {
    const fd = new FormData();
    fd.append("file", file, file.name || "upload");
    const res = await fetch("/api/upload", { method: "POST", body: fd, headers: authHeaders() });
    if (res.status === 401) { localStorage.removeItem("ymir_token"); TOKEN = getToken(true); throw new Error("unauthorized"); }
    if (!res.ok) throw new Error("upload HTTP " + res.status);
    return res.json();
  }
  async function uploadAndStage(file) {
    const ph = addTrayPlaceholder(file);
    try {
      const meta = await uploadFile(file);         // {name, path, kind}
      pending.push(meta);
      ph.dataset.path = meta.path;
      fillTrayThumb(ph, meta, file);
      sendBtn.disabled = false;
    } catch (e) {
      ph.remove();
      addNote("upload failed: " + e.message);
    }
  }

  function renderTray() {
    tray.innerHTML = "";
    tray.classList.toggle("hidden", pending.length === 0);
    pending.forEach((meta) => {
      const t = el("div", "thumb");
      thumbContent(t, meta);
      const x = el("button", "x"); x.textContent = "×";
      x.addEventListener("click", () => { pending = pending.filter((p) => p.path !== meta.path); renderTray(); sendBtn.disabled = !input.value.trim() && !pending.length; });
      t.appendChild(x);
      tray.appendChild(t);
    });
  }
  function thumbContent(t, meta) {
    if (meta.kind === "image") { const img = el("img"); img.src = fileHref("/api/file?path=" + encodeURIComponent(meta.path)); t.appendChild(img); }
    else if (meta.kind === "audio") t.insertAdjacentText("afterbegin", "\u{1F3A4} audio");
    else t.insertAdjacentText("afterbegin", "\u{1F4C4} " + (meta.name || "file"));
  }
  function addTrayPlaceholder(file) {
    tray.classList.remove("hidden");
    const t = el("div", "thumb"); t.textContent = "…";
    tray.appendChild(t); return t;
  }
  function fillTrayThumb(t, meta) {
    t.textContent = ""; thumbContent(t, meta);
    const x = el("button", "x"); x.textContent = "×";
    x.addEventListener("click", () => { pending = pending.filter((p) => p.path !== meta.path); t.remove(); if (!pending.length) tray.classList.add("hidden"); sendBtn.disabled = !input.value.trim() && !pending.length; });
    t.appendChild(x);
  }

  function openAttachSheet() { $("sheet-scrim").classList.remove("hidden"); $("attach-sheet").classList.remove("hidden"); }

  // --------------------------------------------------- voice recording
  let mediaRec = null, recStream = null, recChunks = [], recTimer = null, recStart = 0;
  const recOverlay = $("rec-overlay");
  async function startRecording() {
    if (mediaRec) return;
    if (!navigator.mediaDevices || !window.MediaRecorder) { addNote("recording not supported on this browser."); return; }
    try { recStream = await navigator.mediaDevices.getUserMedia({ audio: true }); }
    catch { addNote("microphone permission denied."); return; }
    recChunks = [];
    const mime = MediaRecorder.isTypeSupported("audio/mp4") ? "audio/mp4"
      : MediaRecorder.isTypeSupported("audio/webm") ? "audio/webm" : "";
    mediaRec = new MediaRecorder(recStream, mime ? { mimeType: mime } : undefined);
    mediaRec.ondataavailable = (e) => { if (e.data && e.data.size) recChunks.push(e.data); };
    mediaRec.start();
    recStart = Date.now();
    recOverlay.classList.remove("hidden");
    document.querySelector(".composer-row").classList.add("hidden");
    recTimer = setInterval(() => { $("rec-time").textContent = fmtDur((Date.now() - recStart) / 1000); }, 250);
  }
  function endRecording(send) {
    if (!mediaRec) return;
    clearInterval(recTimer);
    recOverlay.classList.add("hidden");
    document.querySelector(".composer-row").classList.remove("hidden");
    const rec = mediaRec, stream = recStream; mediaRec = null; recStream = null;
    rec.onstop = () => {
      stream && stream.getTracks().forEach((t) => t.stop());
      if (!send || !recChunks.length) return;
      const ext = (rec.mimeType || "").includes("mp4") ? "m4a" : "webm";
      const blob = new Blob(recChunks, { type: rec.mimeType || "audio/webm" });
      const file = new File([blob], "voice-" + Date.now() + "." + ext, { type: blob.type });
      uploadFile(file).then((meta) => sendMessage("", [meta])).catch((e) => addNote("voice upload failed: " + e.message));
    };
    try { rec.stop(); } catch { stream && stream.getTracks().forEach((t) => t.stop()); }
  }
  $("rec-stop").addEventListener("click", () => endRecording(true));
  $("rec-cancel").addEventListener("click", () => endRecording(false));
  $("record-btn").addEventListener("click", startRecording);

  // ------------------------------------------------------------ REST helpers
  async function api(path) {
    const res = await fetch(path, { headers: authHeaders() });
    if (res.status === 401) { localStorage.removeItem("ymir_token"); TOKEN = getToken(true); throw new Error("unauthorized"); }
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  }
  // quiet variant for background polls: never prompts, null on any failure.
  // Mirror of the /ws seal in onclose: a tokenless call the server answered
  // 401 cannot start succeeding on its own, and the 12s strip poll would
  // write an auth-failure line to the server log forever. The seal engages
  // only after a real 401 (token-optional deployments keep polling) and
  // lifts wherever a token is (re)entered: getToken success, conn shard tap.
  let apiSealed = false;
  async function apiQuiet(path) {
    if (apiSealed && !TOKEN) return null;
    try {
      const res = await fetch(path, { headers: authHeaders() });
      if (res.status === 401 && !TOKEN) apiSealed = true;
      if (!res.ok) return null;
      return await res.json();
    } catch { return null; }
  }

  // ------------------------------------------------------------- history
  async function loadHistory() {
    let hist = null;
    try {
      if (TOKEN) hist = await api("/api/history?session=" + encodeURIComponent(SESSION) + "&limit=50");
    } catch {}
    (hist || []).forEach((m) => addMessage(m.role === "user", m.content));
    if (!hist || !hist.length) addNote("channel open. speak.");
  }

  // -------------------------------------------------------- monitor strip
  // Always-on slow poll: heartbeat, agents, plugins, uptime. The app's pulse
  // and the first thing that says SEVERED when out of reach.
  const strip = $("strip");
  const stripWord = $("strip-word");
  const fmtUp = (s) => {
    s = Math.max(0, Math.round(s || 0));
    const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
    if (d) return d + "d" + h + "h";
    if (h) return h + "h" + String(m).padStart(2, "0") + "m";
    if (m) return m + "m";
    return s + "s";
  };
  function setStripWord(word) {
    if (stripWord.textContent === word) return;
    stripWord.textContent = word;
    // glyph flicker on state change
    stripWord.classList.remove("flick");
    void stripWord.offsetWidth;
    stripWord.classList.add("flick");
  }
  function updateStrip(st) {
    if (!st) {
      strip.classList.remove("live"); strip.classList.add("down");
      setStripWord(TOKEN ? "severed" : "sealed");
      $("strip-plugins").textContent = "";
      $("strip-uptime").textContent = "";
      $("strip-ver").textContent = "";
      return;
    }
    const alive = st.heartbeat_age !== null && st.heartbeat_age < 45;
    strip.classList.toggle("live", alive);
    strip.classList.toggle("down", !alive);
    setStripWord(alive ? "live" : "stale");
    $("strip-plugins").textContent = st.plugins_count ?? (st.plugins || []).length;
    $("strip-uptime").textContent = st.uptime != null ? fmtUp(st.uptime) : "";
    $("strip-ver").textContent = st.version ? "v" + st.version : "";
  }
  function updateStripAgents(agents) {
    const n = agents == null ? "" :
      agents.filter((a) => ["running", "spawned", "queued"].includes(a.state)).length;
    $("strip-agents").textContent = n === "" ? "" : n;
  }
  async function pollStrip() {
    updateStrip(await apiQuiet("/api/status"));
    const d = await apiQuiet("/api/agents");
    updateStripAgents(d ? (d.agents || []) : null);
  }
  setInterval(() => { if (document.visibilityState === "visible") pollStrip(); }, 12000);
  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible") pollStrip(); });

  // ------------------------------------------------- monitors panel wiring
  // Phone: the strip toggles the kernel/system drawer. Desktop (>=900px):
  // both panels are always on screen and the fast polls run continuously.
  const monitors = $("monitors");
  const mqDesktop = matchMedia("(min-width: 900px)");
  let monOpen = false;
  const monitorsVisible = () => mqDesktop.matches || monOpen;
  function syncMonitorPolls() {
    if (monitorsVisible()) {
      pollStatus(); pollAgents();
      startStatusPoll(); startAgentsPoll();
    } else {
      stopStatusPoll(); stopAgentsPoll();
    }
  }
  function setMonitors(open) {
    monOpen = open;
    monitors.classList.toggle("open", open);
    strip.setAttribute("aria-expanded", open ? "true" : "false");
    syncMonitorPolls();
  }
  strip.addEventListener("click", () => { if (!mqDesktop.matches) setMonitors(!monOpen); });
  if (mqDesktop.addEventListener) mqDesktop.addEventListener("change", syncMonitorPolls);

  // ------------------------------------------------------ rites / capabilities
  let capsLoaded = false;
  let capsItems = [];   // flat catalog cache; the plugins panel renders from it
  async function loadCapabilities(force) {
    if (capsLoaded && !force) return;
    const wrap = $("do-groups");
    try {
      const data = await api("/api/capabilities");
      capsItems = (data.categories || []).flatMap((c) => c.items || []);
      wrap.innerHTML = "";
      (data.categories || []).forEach((cat) => {
        const g = el("div", "do-group");
        const h = el("div", "do-group-title"); h.textContent = cat.name; g.appendChild(h);
        const grid = el("div", "do-grid");
        (cat.items || []).forEach((item) => grid.appendChild(doCard(item)));
        g.appendChild(grid); wrap.appendChild(g);
      });
      capsLoaded = true;
    } catch (e) {
      wrap.innerHTML = '<div class="sys-note">out of reach. rites load when the daemon answers.</div>';
    }
  }
  function doCard(item) {
    const c = el("button", "do-card");
    const ico = el("div", "do-ico"); ico.textContent = (item.label || item.intent || "?").trim().charAt(0).toUpperCase();
    const lbl = el("div", "lbl"); lbl.textContent = item.label || item.intent;
    const desc = el("div", "desc"); desc.textContent = item.description || "";
    c.appendChild(ico); c.appendChild(lbl); c.appendChild(desc);
    c.addEventListener("click", () => activateCard(item));
    return c;
  }
  // heuristics: needs a file -> file param sheet. hint has a placeholder -> param sheet. else prefill.
  function activateCard(item) {
    const intent = (item.intent || "").toLowerCase();
    const label = (item.label || "").toLowerCase();
    const wantsFile = /convert|upload|transcrib|file|image|audio|resize|compress/.test(intent + " " + label);
    if (wantsFile) return openParamSheet(item, true);
    const hint = item.hint || "";
    if (/\{|\.\.\.|\[|<|:/.test(hint)) return openParamSheet(item, false);
    closeLayer();
    input.value = hint || item.label || item.intent;
    sendBtn.disabled = !input.value.trim();
    input.focus();
  }

  // param sheet ---------------------------------------------------------
  let paramCtx = null;
  const paramSheet = $("param-sheet");
  function openParamSheet(item, needsFile) {
    paramCtx = { item, needsFile, file: null };
    $("param-title").textContent = item.label || item.intent;
    $("param-sub").textContent = item.description || "";
    const pin = $("param-input");
    pin.placeholder = item.hint || (needsFile ? "target format (e.g. mp3), optional" : "…");
    pin.value = "";
    $("param-filerow").classList.toggle("hidden", !needsFile);
    $("param-filename").textContent = "no file";
    $("sheet-scrim").classList.remove("hidden");
    paramSheet.classList.remove("hidden");
    if (!needsFile) pin.focus();
  }
  $("param-pick").addEventListener("click", () => $("param-file").click());
  $("param-file").addEventListener("change", () => {
    const f = $("param-file").files[0];
    if (f && paramCtx) { paramCtx.file = f; $("param-filename").textContent = f.name; }
  });
  paramSheet.querySelector('[data-act="cancel"]').addEventListener("click", closeAllSheets);
  $("param-go").addEventListener("click", async () => {
    if (!paramCtx) return;
    const { item, needsFile, file } = paramCtx;
    const val = $("param-input").value.trim();
    let atts = [];
    if (needsFile && file) {
      try { atts = [await uploadFile(file)]; }
      catch (e) { addNote("upload failed: " + e.message); return; }
    }
    let text;
    if (item.hint && val) text = item.hint.includes("{") ? item.hint.replace(/\{[^}]*\}/, val) : item.hint + " " + val;
    else if (item.hint && !val) text = item.hint;
    else text = (item.label || item.intent) + (val ? ": " + val : "");
    closeAllSheets();
    closeLayer();
    sendMessage(text, atts);
  });

  // ---------------------------------------------------------------- system
  const fmtNum = (n) => (n >= 1e6 ? (n / 1e6).toFixed(2) + "M" : n >= 1e3 ? (n / 1e3).toFixed(1) + "k" : String(n));
  const kv = (k, v) => '<div class="kv"><span class="k">' + esc(k) + '</span><span class="v">' + v + "</span></div>";
  const fmtAgo = (seconds) => {
    seconds = Math.max(0, Math.round(seconds || 0));
    if (seconds < 60) return seconds + "s ago";
    if (seconds < 3600) return Math.floor(seconds / 60) + "m ago";
    if (seconds < 86400) return Math.floor(seconds / 3600) + "h ago";
    return Math.floor(seconds / 86400) + "d ago";
  };
  let statusTimer = null;
  let lastUptime = null;   // a drop in st.uptime means the daemon restarted
  function startStatusPoll() { stopStatusPoll(); statusTimer = setInterval(() => { if (document.visibilityState === "visible") pollStatus(); }, 5000); }
  function stopStatusPoll() { if (statusTimer) { clearInterval(statusTimer); statusTimer = null; } }

  async function pollStatus() {
    const st = await apiQuiet("/api/status");
    if (!st) {
      updateStrip(null);
      $("hb-dot").classList.remove("up");
      $("provider-dot").classList.remove("up", "warn");
      $("health-body").textContent = "out of reach. on the tailnet?";
      $("provider-body").textContent = "dependency state unavailable";
      return;
    }
    updateStrip(st);

    const age = st.heartbeat_age;
    const alive = age !== null && age < 45;
    $("hb-dot").classList.toggle("up", alive);
    $("health-body").innerHTML =
      kv("heartbeat", age === null ? "missing" : Math.round(age) + "s ago") +
      kv("uptime", st.uptime != null ? fmtUp(st.uptime) : "?") +
      kv("version", esc(st.version || "?"));

    const provider = st.provider || {};
    const providerState = provider.status || "unknown";
    $("provider-dot").classList.toggle("up", providerState === "healthy");
    $("provider-dot").classList.toggle("warn", providerState === "degraded");
    let providerHtml = kv("state", esc(providerState));
    if (provider.failures) providerHtml += kv("failures", fmtNum(provider.failures));
    if (provider.retry_after && provider.retry_after * 1000 > Date.now()) {
      providerHtml += kv("retry", fmtUp(provider.retry_after - Date.now() / 1000));
    } else if (provider.last_success) {
      providerHtml += kv("last success", fmtAgo(Date.now() / 1000 - provider.last_success));
    }
    if (provider.category) providerHtml += kv("signal", esc(provider.category));
    $("provider-body").innerHTML = providerHtml;

    $("running-badge").textContent = (st.running || 0) + " running";
    const tb = $("tasks-body"); tb.innerHTML = "";
    if (!st.tasks || !st.tasks.length) tb.textContent = "no tasks yet";
    (st.tasks || []).slice(0, 12).forEach((t) => {
      const row = el("div", "task-row");
      const name = el("span", "task-name"); name.textContent = t.name;
      const state = el("span", "task-state " + t.state); state.textContent = t.state + " · " + t.elapsed + "s";
      row.appendChild(name); row.appendChild(state);
      if (t.state === "running") {
        const btn = el("button", "cancel-btn"); btn.textContent = "kill";
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          try { await fetch("/api/tasks/" + t.id + "/cancel", { method: "POST", headers: authHeaders() }); } catch {}
          pollStatus();
        });
        row.appendChild(btn);
      }
      tb.appendChild(row);
    });

    const u = st.usage;
    $("usage-body").innerHTML = !u ? "n/a" :
      kv("tokens", fmtNum(u.total) + " / " + fmtNum(u.cap)) +
      kv("input", fmtNum(u.input)) + kv("output", fmtNum(u.output)) +
      kv("est. cost", "$" + (u.est_cost_usd || 0).toFixed(2));

    const m = st.memory || {};
    $("memory-body").innerHTML =
      kv("messages", fmtNum(m.total_messages ?? 0)) +
      kv("last 24h", fmtNum(m.last_24h ?? 0)) +
      kv("facts", fmtNum(m.facts ?? 0)) +
      kv("lessons", fmtNum(m.learnings ?? 0)) +
      kv("pinned", fmtNum(m.pinned_learnings ?? 0));

    // plugin list comes from the cached /api/capabilities catalog. Re-fetch
    // only when uptime goes backwards (daemon restart, catalog may change).
    if (lastUptime != null && st.uptime != null && st.uptime < lastUptime) capsLoaded = false;
    lastUptime = st.uptime;
    await loadCapabilities();
    $("plugins-body").innerHTML = capsItems.map((p) =>
      '<div class="plugin-line"><b>' + esc(p.intent) + "</b><span class='desc'>" + esc(p.description || "") + "</span></div>").join("") || "none";
  }

  // ------------------------------------------------ live screen (read-only)
  let screenTimer = null;
  const screenPanel = $("screen-panel");
  const screenImg = $("screen-img");
  const screenStatus = $("screen-status");
  const screenToggle = $("screen-toggle");

  async function pollScreen() {
    if (document.visibilityState !== "visible") return;
    try {
      const d = await api("/api/remote/screenshot");   // {img, w, h}
      screenImg.src = d.img;
      screenImg.style.display = "block";
      screenStatus.style.display = "none";
    } catch (e) {
      screenStatus.textContent = "screen unavailable (" + (e.message || "error") + ")";
      screenStatus.style.display = "block";
    }
  }
  function startScreen() {
    screenPanel.classList.remove("hidden");
    screenToggle.classList.add("on");
    screenToggle.setAttribute("aria-pressed", "true");
    $("screen-toggle-label").textContent = "live screen · on";
    pollScreen();
    if (!screenTimer) screenTimer = setInterval(pollScreen, 1500);
  }
  function stopScreen() {
    if (screenTimer) { clearInterval(screenTimer); screenTimer = null; }
    screenPanel.classList.add("hidden");
    screenToggle.classList.remove("on");
    screenToggle.setAttribute("aria-pressed", "false");
    $("screen-toggle-label").textContent = "live screen";
  }
  screenToggle.addEventListener("click", () => {
    if (screenTimer) stopScreen(); else startScreen();
  });
  // Each tick spawns a server-side screencapture, so a hidden tab shuts the
  // stream off entirely instead of ticking in the background.
  document.addEventListener("visibilitychange", () => { if (document.visibilityState !== "visible" && screenTimer) stopScreen(); });

  // --------------------------------------------------------------- control
  const controlLog = $("control-log");
  const controlInput = $("control-input");
  const controlPending = [];   // queue of {el} awaiting a reply

  // .control-log has no overflow — the CONTROL layer scrolls in .control-scroll
  function controlSnap() {
    const sc = document.querySelector(".control-scroll");
    if (sc) sc.scrollTop = sc.scrollHeight;
  }
  function controlAppend(who, text) {
    const row = document.createElement("div");
    row.className = "ctl-row ctl-" + who;
    row.textContent = text;
    controlLog.appendChild(row);
    controlSnap();
    return row;
  }
  function controlThinking() {
    const row = document.createElement("div");
    row.className = "ctl-row ctl-ymir ctl-thinking";
    row.innerHTML = '<span class="dots"><i></i><i></i><i></i></span>';
    controlLog.appendChild(row);
    controlSnap();
    return row;
  }
  // called by the WS reply handler; returns true if it claimed the reply
  function controlResolve(text) {
    const pend = controlPending.shift();
    if (!pend) return false;
    pend.el.classList.remove("ctl-thinking");
    pend.el.innerHTML = "";
    pend.el.textContent = text || "done.";
    controlSnap();
    return true;
  }
  function sendControl(text) {
    text = (text || "").trim();
    if (!text) return;
    $("control-suggests").style.display = "none";
    controlAppend("you", text);
    controlInput.value = "";
    controlInput.style.height = "auto";
    if (!wsReady()) { controlAppend("ymir", "severed. it sends once the link is back."); return; }
    const el = controlThinking();
    controlPending.push({ el });
    ws.send(JSON.stringify({ type: "msg", text: "mac: " + text, attachments: [] }));
  }
  $("control-send").addEventListener("click", () => sendControl(controlInput.value));
  controlInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendControl(controlInput.value); }
  });
  controlInput.addEventListener("input", () => {
    controlInput.style.height = "auto";
    controlInput.style.height = Math.min(controlInput.scrollHeight, 120) + "px";
  });
  document.querySelectorAll("#control-suggests .suggest").forEach((b) => {
    b.addEventListener("click", () => sendControl(b.textContent));
  });

  // ----------------------------------------------------------------- kernel
  // The live process table for the agent kernel: running and queued agents
  // with their MLFQ level (Q0 interactive / Q1 batch / Q2 background), state,
  // and elapsed time. Data: GET /api/agents (kernel.list).
  const agentsList = $("agents-list");
  const agentGoal = $("agent-goal");
  const agentSpawn = $("agent-spawn");
  let agentsTimer = null;
  const expandedAgents = new Set();   // agent ids whose detail is open

  function startAgentsPoll() {
    stopAgentsPoll();
    agentsTimer = setInterval(() => { if (document.visibilityState === "visible") pollAgents(); }, 4000);
  }
  function stopAgentsPoll() { if (agentsTimer) { clearInterval(agentsTimer); agentsTimer = null; } }

  const agentState = (s) => ({ queued: "queued", running: "running", spawned: "running", done: "done", failed: "failed", killed: "killed" }[s] || s);

  // The audit state of a finished result (ymir/kernel/grounding.py STATUS_*).
  // This is a SEPARATE axis from a.state: a process can be perfectly "done"
  // and still have had nothing check what it produced. Unknown strings render
  // as themselves rather than as "undefined".
  const verifyLabel = (v) => ({
    passed: "checked", revised: "revised", revision_rejected: "flagged",
    unavailable: "unchecked", skipped: "not checked", disabled: "check off",
  }[v] || v);
  // Only the two states that mean "do not lean on this" get screen weight.
  // Badging a clean pass would make the badge wallpaper.
  const VERIFY_LOUD = {
    unavailable: "nothing checked this result",
    revision_rejected: "the audit flagged claims it could not safely rewrite",
  };
  // Reuses .agent-meta .st-failed, which is the existing oxblood chip. No new
  // style is invented here: oxblood already means "something is wrong", and an
  // answer nobody checked is the same kind of wrong as a failed run.
  function verifyMeta(v) {
    if (!VERIFY_LOUD[v]) return "";
    return " · <span class='st-failed' title='" + esc(VERIFY_LOUD[v]) + "'>" +
      esc(verifyLabel(v)) + "</span>";
  }
  const fmtElapsed = (s) => {
    s = Math.round(s || 0);
    if (s < 60) return s + "s";
    const m = Math.floor(s / 60);
    return m + "m " + (s % 60) + "s";
  };

  async function pollAgents() {
    let data;
    try { data = await api("/api/agents"); }
    catch (e) {
      if ((e.message || "").indexOf("503") >= 0) agentsList.innerHTML = '<div class="sys-note">kernel offline.</div>';
      else agentsList.innerHTML = '<div class="sys-note">out of reach.</div>';
      return;
    }
    renderAgents(data.agents || []);
    updateStripAgents(data.agents || []);
  }

  function renderAgents(agents) {
    const run = agents.filter((a) => agentState(a.state) === "running").length;
    const q = agents.filter((a) => a.state === "queued").length;
    const done = agents.filter((a) => a.state === "done").length;
    $("kern-run").textContent = run;
    $("kern-queued").textContent = q;
    $("kern-done").textContent = done;
    document.querySelector(".chip.run").classList.toggle("hot", run > 0);
    document.querySelector(".chip.queued").classList.toggle("hot", q > 0);

    agentsList.innerHTML = "";
    if (!agents.length) {
      agentsList.innerHTML = '<div class="sys-note">process table clear. set a goal above.</div>';
      return;
    }
    const rank = { running: 0, spawned: 0, queued: 1, failed: 2, done: 3, killed: 4 };
    agents.slice().sort((a, b) =>
      (rank[a.state] ?? 5) - (rank[b.state] ?? 5) || (b.elapsed || 0) - (a.elapsed || 0)
    ).forEach((a) => agentsList.appendChild(agentCard(a)));
  }

  function qBadge(a, st) {
    const lvl = Math.max(0, Math.min(2, a.level ?? 0));
    const b = el("span", "q-badge q" + lvl);
    if (st === "done" || st === "failed" || st === "killed") b.classList.add("ended");
    b.textContent = "Q" + lvl;
    b.title = ["interactive", "batch", "background"][lvl] + " queue";
    return b;
  }

  function agentCard(a) {
    const st = agentState(a.state);
    const running = st === "running";
    const card = el("div", "agent-card");
    if (running) card.classList.add("is-running");
    if (st === "queued") card.classList.add("is-queued");
    card.dataset.id = a.id;

    const head = el("div", "agent-head");
    const dot = el("span", "agent-dot " + st);
    const info = el("div", "agent-info");
    const name = el("div", "agent-name"); name.textContent = a.name || a.goal || a.id;
    const meta = el("div", "agent-meta");
    const stLabel = st === "queued" ? "waiting" : st;
    meta.innerHTML = "#" + esc(a.id) + " · <span class='st-" + st + "'>" + stLabel + "</span> · " + fmtElapsed(a.elapsed) + verifyMeta(a.verification);
    info.appendChild(name); info.appendChild(meta);
    head.appendChild(dot); head.appendChild(info);
    head.appendChild(qBadge(a, st));

    if (running || st === "queued") {
      const kill = el("button", "agent-kill"); kill.textContent = "kill";
      kill.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        kill.disabled = true;
        try {
          await fetch("/api/agents/" + encodeURIComponent(a.id) + "/kill",
            { method: "POST", headers: authHeaders() });
        } catch {}
        pollAgents();
      });
      head.appendChild(kill);
    }
    card.appendChild(head);

    const detail = el("div", "agent-detail");
    if (expandedAgents.has(a.id)) { detail.classList.add("open"); loadAgentDetail(a.id, detail); }
    card.appendChild(detail);

    head.addEventListener("click", () => {
      if (expandedAgents.has(a.id)) { expandedAgents.delete(a.id); detail.classList.remove("open"); detail.innerHTML = ""; }
      else { expandedAgents.add(a.id); detail.classList.add("open"); loadAgentDetail(a.id, detail); }
    });
    return card;
  }

  async function loadAgentDetail(id, detail) {
    detail.innerHTML = '<div class="agent-loading">loading…</div>';
    let d;
    try { d = await api("/api/agents/" + encodeURIComponent(id)); }
    catch (e) { detail.innerHTML = '<div class="agent-loading">could not load (' + esc(e.message) + ')</div>'; return; }
    detail.innerHTML = "";

    const goal = el("div", "agent-goal-line");
    goal.innerHTML = '<span class="k">goal</span> ' + esc(d.goal || "");
    detail.appendChild(goal);

    // scheduling record: queue level plus the queued -> dispatched latency
    if (d.queued != null) {
      const sch = el("div", "agent-goal-line");
      const wait = d.dispatched != null ? (d.dispatched - d.queued) : null;
      sch.innerHTML = '<span class="k">sched</span> Q' + Math.max(0, Math.min(2, d.level ?? 0)) +
        (wait != null ? " · waited " + (wait < 1 ? "&lt;1s" : fmtElapsed(wait)) : " · still waiting");
      detail.appendChild(sch);
    }

    // The audit line sits ABOVE the result on purpose. "Nothing checked this"
    // has to be read before the text it applies to, not after scrolling past it.
    if (d.verification) {
      const vr = el("div", "agent-goal-line");
      vr.innerHTML = '<span class="k">check</span> ' + esc(verifyLabel(d.verification));
      detail.appendChild(vr);
    }

    if (d.result) {
      const res = el("div", "agent-result");
      res.innerHTML = '<span class="k">result</span>';
      const body = el("div", "agent-result-body"); body.textContent = d.result;
      res.appendChild(body); detail.appendChild(res);
    } else if (d.detail) {
      const dt = el("div", "agent-result");
      dt.innerHTML = '<span class="k">detail</span>';
      const body = el("div", "agent-result-body"); body.textContent = d.detail;
      dt.appendChild(body); detail.appendChild(dt);
    }

    const logs = d.logs || [];
    if (logs.length) {
      const lw = el("div", "agent-logs");
      logs.forEach((l) => { const line = el("div", "agent-log-line"); line.textContent = l.msg; lw.appendChild(line); });
      detail.appendChild(lw);
    }
  }

  async function spawnAgent() {
    const goal = agentGoal.value.trim();
    if (goal.length < 4) return;
    agentSpawn.disabled = true;
    try {
      const res = await fetch("/api/agents", {
        method: "POST",
        headers: { ...authHeaders(), "Content-Type": "application/json" },
        body: JSON.stringify({ goal, session: SESSION }),
      });
      if (res.status === 401) { localStorage.removeItem("ymir_token"); TOKEN = getToken(true); throw new Error("unauthorized"); }
      if (!res.ok) throw new Error("HTTP " + res.status);
      agentGoal.value = "";
      pollAgents();
    } catch (e) {
      agentsList.insertAdjacentHTML("afterbegin", '<div class="sys-note">spawn failed: ' + esc(e.message) + "</div>");
    } finally {
      agentSpawn.disabled = false;
    }
  }
  agentSpawn.addEventListener("click", spawnAgent);
  agentGoal.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); spawnAgent(); } });

  // ----------------------------------------------------------------- boot
  loadHistory();
  connect();
  pollStrip();
  syncMonitorPolls();
})();
