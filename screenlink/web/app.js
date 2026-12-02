"use strict";
// ScreenLink receiver: draws the host's screen (only the regions that changed)
// and optionally sends mouse/keyboard input back.

const $ = (id) => document.getElementById(id);
const els = {
  login: $("login"), form: $("login-form"), pin: $("pin"), loginError: $("login-error"), autoFs: $("auto-fs"),
  viewer: $("viewer"), canvas: $("screen"), cursor: $("cursor"), toolbar: $("toolbar"),
  status: $("status"), stats: $("stats"), monitorSelect: $("monitor-select"),
  fullscreen: $("fullscreen-btn"), disconnect: $("disconnect-btn"), banner: $("banner"), fsPrompt: $("fs-prompt"),
  settingsBtn: $("settings-btn"), panel: $("panel"), preset: $("preset"), quality: $("quality"),
  qualityOut: $("quality-out"), fps: $("fps"), fpsOut: $("fps-out"), maxWidth: $("max-width"),
  showStats: $("show-stats"), typeBox: $("type-box"), typeText: $("type-text"), typeSend: $("type-send"),
};
const ctx = els.canvas.getContext("2d", { alpha: false, desynchronized: true });

const PRESETS = {
  smooth: { fps: 60, quality: 55, maxWidth: 1280 },
  balanced: { fps: 60, quality: 75, maxWidth: 1920 },
  sharp: { fps: 30, quality: 90, maxWidth: 0 },
};

// ------------------------------------------------------------------ preferences
const PREF_KEY = "screenlink.prefs";
const prefs = { preset: "balanced", ...PRESETS.balanced, showStats: true, autoFullscreen: true };
try { Object.assign(prefs, JSON.parse(localStorage.getItem(PREF_KEY) || "{}")); } catch { /* storage blocked */ }
function savePrefs() { try { localStorage.setItem(PREF_KEY, JSON.stringify(prefs)); } catch { /* ignore */ } }
function streamSettings() { return { fps: prefs.fps, quality: prefs.quality, maxWidth: prefs.maxWidth }; }

const state = {
  ws: null, pin: null, monitor: null, inputAllowed: false, wantConnected: false, everConnected: false,
  retryDelay: 400, updates: 0, bytes: 0, rtt: null, quality: null,
  cursor: { visible: false, x: 0, y: 0 }, cursorDirty: false, lastLocalMove: -1e9, pointerInside: false,
  wakeLock: null, drawChain: Promise.resolve(), fromLink: false,
};

function deviceName() {
  const ua = navigator.userAgent;
  const os = /Windows/.test(ua) ? "Windows" : /Android/.test(ua) ? "Android" : /iPhone|iPad/.test(ua) ? "iOS"
    : /Mac OS X/.test(ua) ? "macOS" : /CrOS/.test(ua) ? "ChromeOS" : /Linux/.test(ua) ? "Linux" : "device";
  const br = /Edg\//.test(ua) ? "Edge" : /Firefox\//.test(ua) ? "Firefox" : /Chrome\//.test(ua) ? "Chrome"
    : /Safari\//.test(ua) ? "Safari" : "Browser";
  return `${br} on ${os}`;
}

// ------------------------------------------------------------------ connection
function send(obj) {
  if (state.ws && state.ws.readyState === WebSocket.OPEN) state.ws.send(JSON.stringify(obj));
}

function connect() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  ws.binaryType = "arraybuffer";
  state.ws = ws;
  if (!state.everConnected) setStatus("Connecting…");

  ws.onopen = () => ws.send(JSON.stringify({
    type: "auth", pin: state.pin, monitor: state.monitor, device: deviceName(), settings: streamSettings(),
  }));

  ws.onmessage = (ev) => {
    if (typeof ev.data !== "string") {
      const buf = ev.data;
      // Draw strictly in order; ack each update (to this socket only) once drawn.
      state.drawChain = state.drawChain
        .then(() => drawUpdate(buf))
        .catch((e) => console.warn("bad update", e))
        .then(() => { if (ws.readyState === WebSocket.OPEN) ws.send('{"type":"ack"}'); });
      return;
    }
    const msg = JSON.parse(ev.data);
    if (msg.type === "hello") onHello(msg);
    else if (msg.type === "cursor") { state.cursor = msg; state.cursorDirty = true; }
    else if (msg.type === "pong") state.rtt = state.rtt == null ? performance.now() - msg.t
      : state.rtt * 0.7 + (performance.now() - msg.t) * 0.3;
    else if (msg.type === "monitor") setMonitor(msg.monitor.index);
    else if (msg.type === "error") onAuthError(msg.message);
  };

  ws.onclose = () => {
    if (state.ws !== ws) return;
    state.ws = null;
    if (!state.wantConnected) return;
    // Keep the last picture on screen (dimmed) while we reconnect.
    els.viewer.classList.add("offline");
    els.banner.hidden = false;
    setStatus("Reconnecting…", "bad");
    setTimeout(() => state.wantConnected && connect(), state.retryDelay);
    state.retryDelay = Math.min(state.retryDelay * 2, 4000);
  };
}

function onHello(msg) {
  state.retryDelay = 400;
  state.everConnected = true;
  state.inputAllowed = msg.input;
  els.viewer.classList.toggle("input", msg.input);
  els.viewer.classList.remove("offline");
  els.banner.hidden = true;
  els.typeBox.hidden = !msg.input;
  els.monitorSelect.replaceChildren(...msg.monitors.map((m) => new Option(`${m.index}: ${m.width}×${m.height}`, m.index)));
  setMonitor(msg.monitor.index);
  showViewer();
  setStatus(msg.input ? "Connected · control on" : "Connected", "ok");
  requestWakeLock();
  if (state.fromLink && prefs.autoFullscreen && !document.fullscreenElement) els.fsPrompt.hidden = false;
}

function setMonitor(index) {
  state.monitor = index;
  els.monitorSelect.value = String(index);
}

function onAuthError(message) {
  state.wantConnected = false;
  if (state.ws) state.ws.close();
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  showLogin(message);
}

function start(pin) {
  state.pin = pin;
  state.wantConnected = true;
  state.everConnected = false;
  els.loginError.textContent = "";
  connect();
}

function stop() {
  state.wantConnected = false;
  if (state.ws) state.ws.close();
  history.replaceState(null, "", location.pathname);
  releaseWakeLock();
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  showLogin("");
}

setInterval(() => send({ type: "ping", t: performance.now() }), 2000);

// ------------------------------------------------------------------ drawing
async function drawUpdate(buf) {
  const dv = new DataView(buf);
  const flags = dv.getUint8(1);
  const quality = dv.getUint8(2);
  const width = dv.getUint16(4, true);
  const height = dv.getUint16(6, true);
  const count = dv.getUint16(8, true);
  let off = 10;
  const rects = [];
  for (let i = 0; i < count; i++, off += 12) {
    rects.push({ x: dv.getUint16(off, true), y: dv.getUint16(off + 2, true), len: dv.getUint32(off + 8, true) });
  }
  const bitmaps = await Promise.all(rects.map((r) => {
    const blob = new Blob([new Uint8Array(buf, off, r.len)], { type: "image/jpeg" });
    off += r.len;
    return createImageBitmap(blob);
  }));

  if ((flags & 1) && (els.canvas.width !== width || els.canvas.height !== height)) {
    els.canvas.width = width;
    els.canvas.height = height;
    fitCanvas();
  }
  bitmaps.forEach((bmp, i) => { ctx.drawImage(bmp, rects[i].x, rects[i].y); bmp.close(); });
  state.updates += 1;
  state.bytes += buf.byteLength;
  state.quality = quality;
}

function fitCanvas() {
  const { width, height } = els.canvas;
  if (!width || !height) return;
  const scale = Math.min(innerWidth / width, innerHeight / height);
  els.canvas.style.width = `${Math.floor(width * scale)}px`;
  els.canvas.style.height = `${Math.floor(height * scale)}px`;
  state.cursorDirty = true;
}

// Cursor overlay is moved every animation frame (GPU transform), independent of screen updates.
function cursorFrame() {
  const localActive = state.inputAllowed && state.pointerInside && performance.now() - state.lastLocalMove < 600;
  const c = state.cursor;
  const show = c.visible && !localActive && !els.viewer.hidden;
  els.cursor.hidden = !show;
  if (show && state.cursorDirty) {
    const r = els.canvas.getBoundingClientRect();
    els.cursor.style.transform = `translate(${r.left + c.x * r.width}px, ${r.top + c.y * r.height}px)`;
    state.cursorDirty = false;
  }
  requestAnimationFrame(cursorFrame);
}
requestAnimationFrame(cursorFrame);

setInterval(() => {
  if (els.viewer.hidden) return;
  if (!prefs.showStats || !state.ws) { els.stats.textContent = ""; return; }
  const kbps = Math.round((state.bytes * 8) / 1000);
  const parts = [state.updates === 0 ? "idle" : `${state.updates} fps`,
    kbps >= 1000 ? `${(kbps / 1000).toFixed(1)} Mb/s` : `${kbps} kb/s`];
  if (state.rtt != null) parts.push(`${Math.round(state.rtt)} ms`);
  if (state.quality) parts.push(`q${state.quality}`);
  els.stats.textContent = parts.join(" · ");
  state.updates = 0;
  state.bytes = 0;
}, 1000);

// ------------------------------------------------------------------ input
function sendInput(obj) { if (state.inputAllowed) send({ type: "input", ...obj }); }

function norm(e) {
  const r = els.canvas.getBoundingClientRect();
  return { x: (e.clientX - r.left) / r.width, y: (e.clientY - r.top) / r.height };
}

let pendingMove = null;
els.canvas.addEventListener("pointermove", (e) => {
  state.pointerInside = true;
  if (!state.inputAllowed) return;
  state.lastLocalMove = performance.now();
  const first = pendingMove === null;
  pendingMove = norm(e);
  if (first) requestAnimationFrame(() => { sendInput({ kind: "move", ...pendingMove }); pendingMove = null; });
});
els.canvas.addEventListener("pointerleave", () => { state.pointerInside = false; });
els.canvas.addEventListener("pointerdown", (e) => {
  closePanel();
  if (!state.inputAllowed) return;
  els.canvas.setPointerCapture(e.pointerId);
  state.lastLocalMove = performance.now();
  sendInput({ kind: "down", button: e.button, ...norm(e) });
});
els.canvas.addEventListener("pointerup", (e) => sendInput({ kind: "up", button: e.button, ...norm(e) }));
els.canvas.addEventListener("contextmenu", (e) => state.inputAllowed && e.preventDefault());
els.canvas.addEventListener("wheel", (e) => {
  if (!state.inputAllowed) return;
  e.preventDefault();
  const k = e.deltaMode === 1 ? 33 : e.deltaMode === 2 ? 400 : 1;
  sendInput({ kind: "wheel", dx: e.deltaX * k, dy: e.deltaY * k });
}, { passive: false });

function isUiTarget(t) { return t instanceof Element && !!t.closest("#panel, #toolbar, #fs-prompt"); }
for (const type of ["keydown", "keyup"]) {
  window.addEventListener(type, (e) => {
    if (els.viewer.hidden || isUiTarget(e.target)) return;
    if (!state.inputAllowed) {
      if (type === "keydown" && e.key.toLowerCase() === "f") toggleFullscreen();
      return;
    }
    e.preventDefault();
    sendInput({ kind: type, key: e.key });
  });
}

els.typeSend.addEventListener("click", () => {
  const text = els.typeText.value;
  if (text) { sendInput({ kind: "text", text }); els.typeText.value = ""; }
});

// ------------------------------------------------------------------ settings panel
function syncPanel() {
  els.preset.value = prefs.preset;
  els.quality.value = prefs.quality; els.qualityOut.textContent = prefs.quality;
  els.fps.value = prefs.fps; els.fpsOut.textContent = prefs.fps;
  els.maxWidth.value = String(prefs.maxWidth);
  els.showStats.checked = prefs.showStats;
  els.autoFs.checked = prefs.autoFullscreen;
}

function settingsChanged() {
  savePrefs();
  syncPanel();
  send({ type: "settings", ...streamSettings() });
}

els.preset.addEventListener("change", () => {
  prefs.preset = els.preset.value;
  if (PRESETS[prefs.preset]) Object.assign(prefs, PRESETS[prefs.preset]);
  settingsChanged();
});
for (const [el, key] of [[els.quality, "quality"], [els.fps, "fps"], [els.maxWidth, "maxWidth"]]) {
  el.addEventListener(el.type === "range" ? "input" : "change", () => {
    prefs[key] = Number(el.value);
    prefs.preset = "custom";
    if (el.type === "range") { savePrefs(); syncPanel(); }  // live label; send on release
    else settingsChanged();
  });
  if (el.type === "range") el.addEventListener("change", settingsChanged);
}
els.showStats.addEventListener("change", () => { prefs.showStats = els.showStats.checked; settingsChanged(); });
els.autoFs.addEventListener("change", () => { prefs.autoFullscreen = els.autoFs.checked; savePrefs(); });

function closePanel() { els.panel.hidden = true; els.settingsBtn.setAttribute("aria-expanded", "false"); }
els.settingsBtn.addEventListener("click", () => {
  els.panel.hidden = !els.panel.hidden;
  els.settingsBtn.setAttribute("aria-expanded", String(!els.panel.hidden));
  poke();
});

// ------------------------------------------------------------------ UI
function setStatus(text, kind = "") {
  els.status.textContent = text;
  els.status.className = `pill ${kind}`;
}

function showViewer() {
  els.login.hidden = true;
  els.viewer.hidden = false;
  fitCanvas();
  poke();
}

function showLogin(message) {
  els.viewer.hidden = true;
  els.fsPrompt.hidden = true;
  closePanel();
  els.login.hidden = false;
  els.loginError.textContent = message || "";
  els.pin.value = "";
  els.pin.focus();
}

let idleTimer;
function poke() {
  els.toolbar.classList.remove("idle");
  clearTimeout(idleTimer);
  idleTimer = setTimeout(() => { if (els.panel.hidden) els.toolbar.classList.add("idle"); }, 2500);
}
window.addEventListener("pointermove", (e) => { if (e.clientY < 90 || !els.panel.hidden) poke(); });
window.addEventListener("pointerdown", poke);
els.toolbar.addEventListener("pointerenter", () => clearTimeout(idleTimer));

function toggleFullscreen() {
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  else els.viewer.requestFullscreen?.().catch(() => {});
}
document.addEventListener("fullscreenchange", () => {
  if (document.fullscreenElement) els.fsPrompt.hidden = true;
  setTimeout(fitCanvas, 50);
});

async function requestWakeLock() {
  try { state.wakeLock = await navigator.wakeLock?.request("screen"); } catch { /* optional */ }
}
function releaseWakeLock() { state.wakeLock?.release().catch(() => {}); state.wakeLock = null; }
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && state.wantConnected) requestWakeLock();
});

els.form.addEventListener("submit", (e) => {
  e.preventDefault();
  const pin = els.pin.value.trim();
  if (!/^\d{6}$/.test(pin)) { els.loginError.textContent = "The PIN has 6 digits."; return; }
  state.fromLink = false;
  // Clicking Connect counts as a user gesture, so full screen is allowed right now.
  if (prefs.autoFullscreen) { showViewer(); els.viewer.requestFullscreen?.().catch(() => {}); }
  start(pin);
});
els.monitorSelect.addEventListener("change", () => send({ type: "monitor", index: Number(els.monitorSelect.value) }));
els.fullscreen.addEventListener("click", toggleFullscreen);
els.fsPrompt.addEventListener("click", () => { els.fsPrompt.hidden = true; toggleFullscreen(); });
els.disconnect.addEventListener("click", stop);
window.addEventListener("resize", fitCanvas);

syncPanel();

// A QR code / link carries the PIN in the URL fragment (#pin=123456), which
// browsers never send to the server, so scanning it logs straight in.
const fromHash = new URLSearchParams(location.hash.slice(1)).get("pin");
if (fromHash && /^\d{6}$/.test(fromHash)) { state.fromLink = true; start(fromHash); }
else showLogin("");
