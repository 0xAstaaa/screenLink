"use strict";
// ScreenLink receiver: shows the host's monitor and (optionally) sends input back.

const $ = (id) => document.getElementById(id);
const els = {
  login: $("login"), form: $("login-form"), pin: $("pin"), loginError: $("login-error"),
  viewer: $("viewer"), canvas: $("screen"), cursor: $("cursor"), toolbar: $("toolbar"),
  status: $("status"), stats: $("stats"), monitorSelect: $("monitor-select"),
  fullscreen: $("fullscreen-btn"), disconnect: $("disconnect-btn"),
};
const ctx = els.canvas.getContext("2d", { alpha: false });

const state = {
  ws: null, pin: null, monitor: null, inputAllowed: false, wantConnected: false,
  retryDelay: 500, frames: 0, bytes: 0, cursor: { visible: false, x: 0, y: 0 },
  wakeLock: null,
};

// ------------------------------------------------------------------ connection
function connect() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  ws.binaryType = "blob";
  state.ws = ws;
  setStatus("Connecting…");

  ws.onopen = () => ws.send(JSON.stringify({ type: "auth", pin: state.pin, monitor: state.monitor }));

  ws.onmessage = async (ev) => {
    if (typeof ev.data !== "string") return drawFrame(ev.data);
    const msg = JSON.parse(ev.data);
    if (msg.type === "hello") onHello(msg);
    else if (msg.type === "cursor") { state.cursor = msg; placeCursor(); }
    else if (msg.type === "error") onAuthError(msg.message);
  };

  ws.onclose = () => {
    if (state.ws !== ws) return;
    state.ws = null;
    if (!state.wantConnected) return;
    setStatus("Reconnecting…", "bad");
    setTimeout(() => state.wantConnected && connect(), state.retryDelay);
    state.retryDelay = Math.min(state.retryDelay * 2, 5000);
  };
}

function onHello(msg) {
  state.retryDelay = 500;
  state.monitor = msg.monitor.index;
  state.inputAllowed = msg.input;
  els.viewer.classList.toggle("input", msg.input);
  els.monitorSelect.replaceChildren(...msg.monitors.map((m) => {
    const o = new Option(`${m.index}: ${m.width}×${m.height}`, m.index);
    o.selected = m.index === msg.monitor.index;
    return o;
  }));
  showViewer();
  setStatus(msg.input ? "Connected · input on" : "Connected", "ok");
  requestWakeLock();
}

function onAuthError(message) {
  state.wantConnected = false;
  if (state.ws) state.ws.close();
  showLogin(message);
}

function start(pin) {
  state.pin = pin;
  state.wantConnected = true;
  els.loginError.textContent = "";
  connect();
}

function stop() {
  state.wantConnected = false;
  if (state.ws) state.ws.close();
  history.replaceState(null, "", location.pathname);
  releaseWakeLock();
  showLogin("");
}

// ------------------------------------------------------------------ drawing
async function drawFrame(blob) {
  try {
    const bmp = await createImageBitmap(blob);
    if (els.canvas.width !== bmp.width || els.canvas.height !== bmp.height) {
      els.canvas.width = bmp.width;
      els.canvas.height = bmp.height;
      fitCanvas();
    }
    ctx.drawImage(bmp, 0, 0);
    bmp.close();
    state.frames += 1;
    state.bytes += blob.size;
  } finally {
    // Tell the host we're ready for more, even if this frame failed to decode.
    if (state.ws && state.ws.readyState === WebSocket.OPEN) state.ws.send('{"type":"ack"}');
  }
}

function fitCanvas() {
  const { width, height } = els.canvas;
  if (!width || !height) return;
  const scale = Math.min(innerWidth / width, innerHeight / height);
  els.canvas.style.width = `${Math.floor(width * scale)}px`;
  els.canvas.style.height = `${Math.floor(height * scale)}px`;
  placeCursor();
}

function placeCursor() {
  const c = state.cursor;
  els.cursor.hidden = !c.visible;
  if (!c.visible) return;
  const r = els.canvas.getBoundingClientRect();
  els.cursor.style.left = `${r.left + c.x * r.width}px`;
  els.cursor.style.top = `${r.top + c.y * r.height}px`;
}

setInterval(() => {
  if (els.viewer.hidden) return;
  const kbps = Math.round((state.bytes * 8) / 1000);
  els.stats.textContent = state.frames === 0
    ? "idle (screen unchanged)"
    : `${state.frames} fps · ${kbps >= 1000 ? (kbps / 1000).toFixed(1) + " Mb/s" : kbps + " kb/s"}`;
  state.frames = 0;
  state.bytes = 0;
}, 1000);

// ------------------------------------------------------------------ input
function send(obj) {
  if (state.inputAllowed && state.ws && state.ws.readyState === WebSocket.OPEN) {
    state.ws.send(JSON.stringify({ type: "input", ...obj }));
  }
}

function norm(e) {
  const r = els.canvas.getBoundingClientRect();
  return { x: (e.clientX - r.left) / r.width, y: (e.clientY - r.top) / r.height };
}

let pendingMove = null;
els.canvas.addEventListener("pointermove", (e) => {
  if (!state.inputAllowed) return;
  const first = pendingMove === null;
  pendingMove = norm(e);
  if (first) requestAnimationFrame(() => { send({ kind: "move", ...pendingMove }); pendingMove = null; });
});
els.canvas.addEventListener("pointerdown", (e) => {
  els.canvas.setPointerCapture(e.pointerId);
  send({ kind: "down", button: e.button, ...norm(e) });
});
els.canvas.addEventListener("pointerup", (e) => send({ kind: "up", button: e.button, ...norm(e) }));
els.canvas.addEventListener("contextmenu", (e) => state.inputAllowed && e.preventDefault());
els.canvas.addEventListener("wheel", (e) => {
  if (!state.inputAllowed) return;
  e.preventDefault();
  const k = e.deltaMode === 1 ? 33 : e.deltaMode === 2 ? 400 : 1;
  send({ kind: "wheel", dx: e.deltaX * k, dy: e.deltaY * k });
}, { passive: false });

for (const type of ["keydown", "keyup"]) {
  window.addEventListener(type, (e) => {
    if (els.viewer.hidden || !state.inputAllowed || e.target === els.monitorSelect) return;
    e.preventDefault();
    send({ kind: type, key: e.key });
  });
}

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
  els.login.hidden = false;
  els.loginError.textContent = message || "";
  els.pin.value = "";
  els.pin.focus();
}

let idleTimer;
function poke() {
  els.toolbar.classList.remove("idle");
  clearTimeout(idleTimer);
  idleTimer = setTimeout(() => els.toolbar.classList.add("idle"), 2500);
}
window.addEventListener("pointermove", poke);
els.toolbar.addEventListener("pointerenter", () => clearTimeout(idleTimer));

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
  if (/^\d{6}$/.test(pin)) start(pin);
  else els.loginError.textContent = "The PIN has 6 digits.";
});
els.monitorSelect.addEventListener("change", () => {
  state.monitor = Number(els.monitorSelect.value);
  if (state.ws) state.ws.close(); // onclose reconnects with the new monitor
});
els.fullscreen.addEventListener("click", () => {
  if (document.fullscreenElement) document.exitFullscreen();
  else els.viewer.requestFullscreen().catch(() => {});
});
els.disconnect.addEventListener("click", stop);
window.addEventListener("resize", fitCanvas);

// A QR code / link carries the PIN in the URL fragment (#pin=123456), which
// browsers never send to the server, so scanning it logs straight in.
const fromHash = new URLSearchParams(location.hash.slice(1)).get("pin");
if (fromHash && /^\d{6}$/.test(fromHash)) start(fromHash);
else showLogin("");
