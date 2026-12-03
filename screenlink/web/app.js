"use strict";
// ScreenLink receiver: draws the host's screen (only the regions that changed),
// supports zoom/pan and touch gestures, and optionally sends input back.

const $ = (id) => document.getElementById(id);
const els = {
  login: $("login"), form: $("login-form"), pin: $("pin"), loginError: $("login-error"), autoFs: $("auto-fs"),
  connectBtn: $("connect-btn"), viewer: $("viewer"), canvas: $("screen"), cursor: $("cursor"), toolbar: $("toolbar"),
  status: $("status"), statusText: $("status-text"), signal: $("signal"), stats: $("stats"),
  monitorSelect: $("monitor-select"), fullscreen: $("fullscreen-btn"), disconnect: $("disconnect-btn"),
  banner: $("banner"), fsPrompt: $("fs-prompt"), waiting: $("waiting"),
  identify: $("identify"), identifyNum: $("identify-num"), identifyText: $("identify-text"),
  zoomReset: $("zoom-reset"), zoomLabel: $("zoom-label"), zoomIn: $("zoom-in"), zoomOut: $("zoom-out"),
  zoomOutLabel: $("zoom-out-label"),
  rtcVideo: $("rtc-video"), transport: $("transport"), transportRow: $("transport-row"),
  settingsBtn: $("settings-btn"), panel: $("panel"), preset: $("preset"), quality: $("quality"),
  qualityOut: $("quality-out"), fps: $("fps"), fpsOut: $("fps-out"), maxWidth: $("max-width"),
  showStats: $("show-stats"), codec: $("codec"), codecHint: $("codec-hint"), typeBox: $("type-box"), typeText: $("type-text"), typeSend: $("type-send"),
  clipBox: $("clip-box"), clipText: $("clip-text"), clipCopy: $("clip-copy"), clipSend: $("clip-send"),
  toast: $("toast"), toastText: $("toast-text"), toastCopy: $("toast-copy"),
};
const ctx = els.canvas.getContext("2d", { alpha: false, desynchronized: true });

const PRESETS = {
  smooth: { fps: 60, quality: 55, maxWidth: 1280 },
  balanced: { fps: 60, quality: 75, maxWidth: 1920 },
  sharp: { fps: 30, quality: 90, maxWidth: 0 },
};
const MAX_ZOOM = 6;
const H264_CODEC = "avc1.42E033";  // must match screenlink/video.py

// Can this browser decode H.264? (WebCodecs only exists on secure pages: https or localhost.)
const codecSupport = (async () => {
  try {
    if (!window.VideoDecoder) return ["jpeg"];
    const r = await VideoDecoder.isConfigSupported({ codec: H264_CODEC, optimizeForLatency: true });
    return r.supported ? ["h264", "jpeg"] : ["jpeg"];
  } catch { return ["jpeg"]; }
})();

// ------------------------------------------------------------------ preferences
const PREF_KEY = "screenlink.prefs";
const prefs = { preset: "balanced", ...PRESETS.balanced, showStats: true, autoFullscreen: true, codec: "auto", transport: "auto" };
try { Object.assign(prefs, JSON.parse(localStorage.getItem(PREF_KEY) || "{}")); } catch { /* storage blocked */ }
function savePrefs() { try { localStorage.setItem(PREF_KEY, JSON.stringify(prefs)); } catch { /* ignore */ } }
function streamSettings() {
  return { fps: prefs.fps, quality: prefs.quality, maxWidth: prefs.maxWidth, codec: prefs.codec };
}

const state = {
  ws: null, pin: null, monitor: null, inputAllowed: false, wantConnected: false, everConnected: false,
  retryDelay: 400, updates: 0, bytes: 0, rtt: null, quality: null, gotPicture: false,
  cursor: { visible: false, x: 0, y: 0 }, cursorDirty: false, lastLocalMove: -1e9, pointerInside: false,
  wakeLock: null, drawChain: Promise.resolve(), fromLink: false,
  view: { s: 1, tx: 0, ty: 0 },
  codec: "jpeg", encoder: "", h264Available: false,
  clipboard: false, hostClip: "", pastePending: null,
};
// H.264 decoder state (one decoder per connection)
const video = { decoder: null, ws: null, pending: 0, waitingKey: true, keyRequested: false, ts: 0 };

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

  ws.onopen = async () => ws.send(JSON.stringify({
    type: "auth", pin: state.pin, monitor: state.monitor, device: deviceName(), settings: streamSettings(),
    codecs: await codecSupport,
  }));

  ws.onmessage = (ev) => {
    if (typeof ev.data !== "string") {
      const buf = ev.data;
      if (new Uint8Array(buf, 0, 1)[0] === 2) { handleVideo(buf, ws); return; }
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
    else if (msg.type === "monitor") { setMonitor(msg.monitor.index); showIdentify(msg.monitor.index, 1200); }
    else if (msg.type === "identify") showIdentify(msg.monitor, 2500);
    else if (msg.type === "codec") setCodec(msg);
    else if (msg.type === "rtc-answer") rtc.pc?.setRemoteDescription({ type: "answer", sdp: msg.sdp }).catch((e) => rtcFallback(e));
    else if (msg.type === "rtc-error") rtcFallback(msg.message);
    else if (msg.type === "clipboard") onHostClipboard(msg.text);
    else if (msg.type === "error") onAuthError(msg.message);
  };

  ws.onclose = () => {
    if (state.ws !== ws) return;
    state.ws = null;
    stopRtc(false);  // the host closes its side with the WebSocket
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
  state.rtt = null;
  els.viewer.classList.toggle("input", msg.input);
  els.viewer.classList.remove("offline");
  els.banner.hidden = true;
  els.typeBox.hidden = !msg.input;
  state.clipboard = !!msg.clipboard;
  els.clipBox.hidden = !state.clipboard;
  setCodec(msg);
  state.hostWebrtc = !!msg.webrtc;
  els.transportRow.hidden = !state.hostWebrtc;
  if (rtcWanted()) startRtc();
  els.monitorSelect.replaceChildren(...msg.monitors.map((m) => new Option(`${m.index}: ${m.width}×${m.height}`, m.index)));
  setMonitor(msg.monitor.index);
  showViewer();
  els.waiting.hidden = state.gotPicture;
  setStatus(msg.input ? "Connected · control on" : "Connected", "ok");
  requestWakeLock();
  if (state.fromLink && prefs.autoFullscreen && !document.fullscreenElement) els.fsPrompt.hidden = false;
}

function setCodec(msg) {
  state.codec = msg.codec;
  state.encoder = msg.encoder || "";
  state.h264Available = !!msg.h264Available || state.h264Available;
  if (state.codec !== "h264") closeDecoder();
  updateCodecHint();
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
  state.gotPicture = false;
  els.loginError.textContent = "";
  els.connectBtn.classList.add("busy");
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
  gotFirstPicture();
}

// ------------------------------------------------------------------ H.264 video
function ackOn(ws) { if (ws && ws.readyState === WebSocket.OPEN) ws.send('{"type":"ack"}'); }

function closeDecoder() {
  if (video.decoder && video.decoder.state !== "closed") { try { video.decoder.close(); } catch { /* closed */ } }
  video.decoder = null;
  video.pending = 0;
}

function newDecoder(ws) {
  closeDecoder();
  video.ws = ws;
  video.waitingKey = true;
  video.keyRequested = false;
  const dec = new VideoDecoder({ output: onVideoFrame, error: decoderFailed });
  dec.configure({ codec: H264_CODEC, optimizeForLatency: true });
  // Ack as soon as the decoder has taken a chunk. Waiting for the decoded frame could
  // stall the host if a decoder holds one frame back until it gets the next.
  if ("ondequeue" in dec) dec.ondequeue = () => {
    while (video.decoder === dec && video.pending > dec.decodeQueueSize) { video.pending--; ackOn(video.ws); }
  };
  video.decoder = dec;
}

function handleVideo(buf, ws) {
  const dv = new DataView(buf);
  const key = (dv.getUint8(1) & 1) === 1;
  if (!video.decoder || video.decoder.state === "closed" || video.ws !== ws) newDecoder(ws);
  if (video.waitingKey && !key) {
    // Can't decode a delta frame without the keyframe before it: skip it and ask for one.
    ackOn(ws);
    if (!video.keyRequested && ws.readyState === WebSocket.OPEN) { ws.send('{"type":"keyframe"}'); video.keyRequested = true; }
    return;
  }
  video.waitingKey = false;
  video.pending++;
  state.bytes += buf.byteLength;
  try {
    video.decoder.decode(new EncodedVideoChunk({
      type: key ? "key" : "delta", timestamp: (video.ts += 16667), data: new Uint8Array(buf, 8),
    }));
  } catch (e) { decoderFailed(e); }
}

function onVideoFrame(frame) {
  const w = frame.displayWidth;
  const h = frame.displayHeight;
  if (els.canvas.width !== w || els.canvas.height !== h) {
    els.canvas.width = w;
    els.canvas.height = h;
    fitCanvas();
  }
  ctx.drawImage(frame, 0, 0, w, h);
  frame.close();
  state.updates += 1;
  state.quality = null;
  gotFirstPicture();
  if (video.decoder && !("ondequeue" in video.decoder) && video.pending > 0) { video.pending--; ackOn(video.ws); }
}

function decoderFailed(e) {
  console.warn("video decoder error", e);
  const ws = video.ws;
  const owed = video.pending;
  closeDecoder();
  for (let i = 0; i < owed; i++) ackOn(ws);
  if (ws && ws.readyState === WebSocket.OPEN) ws.send('{"type":"keyframe"}');
}

function gotFirstPicture() {
  if (state.gotPicture) return;
  state.gotPicture = true;
  els.waiting.hidden = true;
  els.canvas.classList.add("appear");
}

function cssSize() {
  const { width, height } = els.canvas;
  const scale = Math.min(innerWidth / width, innerHeight / height);
  return { w: Math.floor(width * scale), h: Math.floor(height * scale) };
}

function fitCanvas() {
  if (!els.canvas.width || !els.canvas.height) return;
  const { w, h } = cssSize();
  els.canvas.style.width = `${w}px`;
  els.canvas.style.height = `${h}px`;
  applyView();
}

// ------------------------------------------------------------------ zoom & pan
function clampAxis(t, size, view, s) {
  const base = (view - size) / 2;          // where the unzoomed canvas sits
  const scaled = size * s;
  if (scaled <= view) return (view - scaled) / 2 - base;
  return Math.min(-base, Math.max(view - scaled - base, t));
}

function applyView() {
  const v = state.view;
  if (els.canvas.width) {
    const { w, h } = cssSize();
    v.tx = clampAxis(v.tx, w, innerWidth, v.s);
    v.ty = clampAxis(v.ty, h, innerHeight, v.s);
  }
  els.canvas.style.transform = v.s === 1 && !v.tx && !v.ty ? "" : `translate(${v.tx}px, ${v.ty}px) scale(${v.s})`;
  const label = `${Math.round(v.s * 100)}%`;
  els.zoomLabel.textContent = label;
  els.zoomOutLabel.textContent = label;
  els.zoomReset.hidden = v.s <= 1.001;
  state.cursorDirty = true;
}

// Zoom to `s`, keeping the screen point under (cx, cy) in place.
function zoomAt(s, cx, cy) {
  const v = state.view;
  s = Math.min(MAX_ZOOM, Math.max(1, s));
  const r = els.canvas.getBoundingClientRect();
  const lx = (cx - r.left) / v.s;
  const ly = (cy - r.top) / v.s;
  const { w, h } = cssSize();
  const bx = (innerWidth - w) / 2;
  const by = (innerHeight - h) / 2;
  v.tx = cx - bx - s * lx;
  v.ty = cy - by - s * ly;
  v.s = s;
  applyView();
}

function resetZoom() { state.view = { s: 1, tx: 0, ty: 0 }; applyView(); }
els.zoomReset.addEventListener("click", resetZoom);
els.zoomIn.addEventListener("click", () => zoomAt(state.view.s * 1.25, innerWidth / 2, innerHeight / 2));
els.zoomOut.addEventListener("click", () => zoomAt(state.view.s / 1.25, innerWidth / 2, innerHeight / 2));

// ------------------------------------------------------------------ cursor overlay
// Moved every animation frame (GPU transform), independent of screen updates.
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

// ------------------------------------------------------------------ stats & signal
function signalLevel(fps) {
  if (!state.ws) return 0;
  const rtt = state.rtt ?? 0;
  let level = rtt < 30 ? 4 : rtt < 80 ? 3 : rtt < 200 ? 2 : 1;
  if (state.quality && state.quality < prefs.quality - 15) level -= 1; // adaptive quality kicked in
  if (fps > 0 && fps < prefs.fps * 0.4 && state.quality && state.quality < prefs.quality) level -= 1;
  return Math.max(1, level);
}

setInterval(() => {
  if (els.viewer.hidden) return;
  const fps = state.updates;
  const level = signalLevel(fps);
  els.signal.dataset.level = String(level);
  els.signal.title = ["Offline", "Weak connection", "Fair connection", "Good connection", "Excellent connection"][level];
  if (!prefs.showStats || !state.ws) { els.stats.textContent = ""; }
  else {
    const kbps = Math.round((state.bytes * 8) / 1000);
    const parts = [fps === 0 ? "idle" : `${fps} fps`, kbps >= 1000 ? `${(kbps / 1000).toFixed(1)} Mb/s` : `${kbps} kb/s`];
    if (state.rtt != null) parts.push(`${Math.round(state.rtt)} ms`);
    if (rtc.active) parts.push("WebRTC");
    else if (state.codec === "h264") parts.push("H.264");
    else if (state.quality) parts.push(`q${state.quality}`);
    els.stats.textContent = parts.join(" · ");
  }
  state.updates = 0;
  state.bytes = 0;
}, 1000);

// ------------------------------------------------------------------ input
function sendInput(obj) { if (state.inputAllowed) send({ type: "input", ...obj }); }

function norm(x, y) {
  const r = els.canvas.getBoundingClientRect();
  return { x: (x - r.left) / r.width, y: (y - r.top) / r.height };
}

function click(x, y, button) {
  const p = norm(x, y);
  sendInput({ kind: "move", ...p });
  sendInput({ kind: "down", button, ...p });
  sendInput({ kind: "up", button, ...p });
}

// Mouse and pen: direct control.
let pendingMove = null;
els.canvas.addEventListener("pointermove", (e) => {
  if (e.pointerType === "touch") return;
  state.pointerInside = true;
  if (!state.inputAllowed) return;
  state.lastLocalMove = performance.now();
  const first = pendingMove === null;
  pendingMove = norm(e.clientX, e.clientY);
  if (first) requestAnimationFrame(() => { sendInput({ kind: "move", ...pendingMove }); pendingMove = null; });
});
els.canvas.addEventListener("pointerleave", () => { state.pointerInside = false; });
els.canvas.addEventListener("pointerdown", (e) => {
  closePanel();
  if (e.pointerType === "touch" || !state.inputAllowed) return;
  els.canvas.setPointerCapture(e.pointerId);
  state.lastLocalMove = performance.now();
  sendInput({ kind: "down", button: e.button, ...norm(e.clientX, e.clientY) });
});
els.canvas.addEventListener("pointerup", (e) => {
  if (e.pointerType !== "touch") sendInput({ kind: "up", button: e.button, ...norm(e.clientX, e.clientY) });
});
els.canvas.addEventListener("contextmenu", (e) => e.preventDefault());
els.canvas.addEventListener("wheel", (e) => {
  e.preventDefault();
  const k = e.deltaMode === 1 ? 33 : e.deltaMode === 2 ? 400 : 1;
  if (e.ctrlKey || e.metaKey) {  // also what trackpad pinch sends
    zoomAt(state.view.s * Math.exp(-e.deltaY * k * 0.002), e.clientX, e.clientY);
    return;
  }
  sendInput({ kind: "wheel", dx: e.deltaX * k, dy: e.deltaY * k });
}, { passive: false });

// Touch: tap = click, long-press = right-click, drag = mouse drag (or pan when zoomed),
// two fingers = pinch zoom + pan.
const touches = new Map();
let gesture = null;
const dist = (a, b) => Math.hypot(a.x - b.x, a.y - b.y);
const mid = (a, b) => ({ x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 });

els.stage = $("stage");
els.stage.addEventListener("pointerdown", (e) => {
  if (e.pointerType !== "touch") return;
  els.stage.setPointerCapture(e.pointerId);
  touches.set(e.pointerId, { x: e.clientX, y: e.clientY });
  if (touches.size === 1) {
    gesture = { type: "pending", x0: e.clientX, y0: e.clientY, last: { x: e.clientX, y: e.clientY } };
    gesture.timer = setTimeout(() => {
      if (gesture?.type === "pending") { click(gesture.x0, gesture.y0, 2); gesture.type = "done"; navigator.vibrate?.(15); }
    }, 550);
  } else if (touches.size === 2) {
    if (gesture?.type === "drag") sendInput({ kind: "up", button: 0, ...norm(gesture.last.x, gesture.last.y) });
    clearTimeout(gesture?.timer);
    const [a, b] = [...touches.values()];
    gesture = { type: "pinch", d0: dist(a, b), m0: mid(a, b), s0: state.view.s, tx0: state.view.tx, ty0: state.view.ty };
  }
});

els.stage.addEventListener("pointermove", (e) => {
  if (e.pointerType !== "touch" || !touches.has(e.pointerId)) return;
  touches.set(e.pointerId, { x: e.clientX, y: e.clientY });
  if (!gesture) return;
  if (gesture.type === "pinch" && touches.size >= 2) {
    const [a, b] = [...touches.values()];
    const m = mid(a, b);
    const s = Math.min(MAX_ZOOM, Math.max(1, gesture.s0 * dist(a, b) / gesture.d0));
    // Screen position of content point l is base + t + s*l. Keep the point that was
    // under the starting midpoint m0 under the current midpoint m.
    const { w, h } = cssSize();
    const bx = (innerWidth - w) / 2;
    const by = (innerHeight - h) / 2;
    const v = state.view;
    v.tx = m.x - bx - s * (gesture.m0.x - bx - gesture.tx0) / gesture.s0;
    v.ty = m.y - by - s * (gesture.m0.y - by - gesture.ty0) / gesture.s0;
    v.s = s;
    applyView();
    return;
  }
  const p = { x: e.clientX, y: e.clientY };
  if (gesture.type === "pending" && dist(p, { x: gesture.x0, y: gesture.y0 }) > 10) {
    clearTimeout(gesture.timer);
    if (state.view.s > 1.001 || !state.inputAllowed) gesture.type = "pan";
    else {
      gesture.type = "drag";
      sendInput({ kind: "move", ...norm(gesture.x0, gesture.y0) });
      sendInput({ kind: "down", button: 0, ...norm(gesture.x0, gesture.y0) });
    }
  }
  if (gesture.type === "pan") {
    state.view.tx += p.x - gesture.last.x;
    state.view.ty += p.y - gesture.last.y;
    applyView();
  } else if (gesture.type === "drag") {
    sendInput({ kind: "move", ...norm(p.x, p.y) });
  }
  gesture.last = p;
});

function endTouch(e) {
  if (e.pointerType !== "touch" || !touches.has(e.pointerId)) return;
  touches.delete(e.pointerId);
  if (gesture?.type === "pending" && e.type === "pointerup") { clearTimeout(gesture.timer); click(gesture.x0, gesture.y0, 0); }
  if (gesture?.type === "drag") sendInput({ kind: "up", button: 0, ...norm(e.clientX, e.clientY) });
  if (touches.size === 0) gesture = null;
  else if (gesture?.type === "pinch") gesture = { type: "done" };  // lift both fingers before the next gesture
}
els.stage.addEventListener("pointerup", endTouch);
els.stage.addEventListener("pointercancel", endTouch);

function isUiTarget(t) { return t instanceof Element && !!t.closest("#panel, #toolbar, #fs-prompt, #zoom-reset, #toast"); }
for (const type of ["keydown", "keyup"]) {
  window.addEventListener(type, (e) => {
    if (els.viewer.hidden || isUiTarget(e.target)) return;
    if (!state.inputAllowed) {
      if (type === "keydown" && e.key.toLowerCase() === "f") toggleFullscreen();
      return;
    }
    // Ctrl/⌘+V with clipboard sync: let the browser fire "paste" first, so the host
    // gets this device's clipboard before the keystroke that pastes it.
    if (type === "keydown" && state.clipboard && (e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "v") {
      clearTimeout(state.pastePending);
      const key = e.key;
      state.pastePending = setTimeout(() => finishPaste(key), 250);  // no paste event: just send the key
      return;
    }
    e.preventDefault();
    sendInput({ kind: type, key: e.key });
  });
}

function finishPaste(key) {
  if (state.pastePending == null) return;
  clearTimeout(state.pastePending);
  state.pastePending = null;
  sendInput({ kind: "keydown", key });
}

window.addEventListener("paste", (e) => {
  if (els.viewer.hidden || isUiTarget(e.target) || !state.clipboard) return;
  e.preventDefault();
  const text = e.clipboardData?.getData("text/plain") || "";
  if (text) sendClipboard(text, state.pastePending == null);
  if (state.pastePending != null) finishPaste("v");
});

// ------------------------------------------------------------------ clipboard
function sendClipboard(text, announce = true) {
  if (!text || !state.clipboard) return;
  state.hostClip = text;
  els.clipText.value = text;
  send({ type: "clipboard", text });
  if (announce) showToast("Sent to the main laptop's clipboard");
}

async function copyLocal(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(text); return true; }
  } catch { /* not allowed right now: fall back */ }
  // Works on plain http too, but only during a click or key press.
  const ta = Object.assign(document.createElement("textarea"), { value: text, readOnly: true });
  ta.style.cssText = "position:fixed;opacity:0;pointer-events:none";
  document.body.append(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch { ok = false; }
  ta.remove();
  return ok;
}

async function onHostClipboard(text) {
  if (typeof text !== "string") return;
  state.hostClip = text;
  if (document.activeElement !== els.clipText) els.clipText.value = text;
  const copied = document.hasFocus() && navigator.clipboard && window.isSecureContext
    && await navigator.clipboard.writeText(text).then(() => true, () => false);
  showToast(copied ? "Copied from the main laptop" : "Text copied on the main laptop", !copied);
}

let toastTimer;
function showToast(text, offerCopy = false) {
  els.toastText.textContent = text;
  els.toastCopy.hidden = !offerCopy;
  els.toastCopy.textContent = "Copy";
  els.toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { els.toast.hidden = true; }, offerCopy ? 8000 : 2500);
}

els.toastCopy.addEventListener("click", async () => {
  const ok = await copyLocal(state.hostClip);
  els.toastCopy.textContent = ok ? "Copied ✓" : "Use Settings";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { els.toast.hidden = true; }, 1200);
});
els.clipCopy.addEventListener("click", async () => {
  const ok = await copyLocal(els.clipText.value);
  els.clipCopy.textContent = ok ? "Copied ✓" : "Select and copy";
  if (!ok) els.clipText.select();
  setTimeout(() => (els.clipCopy.textContent = "Copy to this device"), 1500);
});
els.clipSend.addEventListener("click", () => sendClipboard(els.clipText.value));

els.typeSend.addEventListener("click", () => {
  const text = els.typeText.value;
  if (text) { sendInput({ kind: "text", text }); els.typeText.value = ""; }
});

// ------------------------------------------------------------------ overlays
let identifyTimer;
function showIdentify(index, ms) {
  els.identifyNum.textContent = index;
  els.identifyText.textContent = `Monitor ${index}`;
  els.identify.hidden = false;
  els.identify.classList.remove("pop");
  void els.identify.offsetWidth; // restart the animation
  els.identify.classList.add("pop");
  clearTimeout(identifyTimer);
  identifyTimer = setTimeout(() => { els.identify.hidden = true; }, ms);
}

// ------------------------------------------------------------------ settings panel
function syncPanel() {
  els.preset.value = prefs.preset;
  els.quality.value = prefs.quality; els.qualityOut.textContent = prefs.quality;
  els.fps.value = prefs.fps; els.fpsOut.textContent = prefs.fps;
  els.maxWidth.value = String(prefs.maxWidth);
  els.showStats.checked = prefs.showStats;
  els.autoFs.checked = prefs.autoFullscreen;
  els.codec.value = prefs.codec;
  els.transport.value = prefs.transport;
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
els.codec.addEventListener("change", () => { prefs.codec = els.codec.value; settingsChanged(); updateCodecHint(); });
els.showStats.addEventListener("change", () => { prefs.showStats = els.showStats.checked; settingsChanged(); });
els.autoFs.addEventListener("change", () => { prefs.autoFullscreen = els.autoFs.checked; savePrefs(); });

async function updateCodecHint() {
  const canDecode = (await codecSupport).includes("h264");
  let hint = "";
  if (state.codec === "h264") hint = `Using H.264 with ${state.encoder}.`;
  else if (prefs.codec === "jpeg") hint = "";
  else if (!window.isSecureContext) hint = "H.264 needs a secure page: start the host with --https.";
  else if (!canDecode) hint = "This browser can't decode H.264, so JPEG tiles are used.";
  else if (!state.h264Available) hint = "The host can't encode H.264 (install PyAV there), so JPEG tiles are used.";
  els.codecHint.textContent = hint;
  els.codecHint.hidden = !hint;
}

// ------------------------------------------------------------------ WebRTC
// The host can send the picture over WebRTC (UDP): on lossy Wi-Fi a lost packet then
// costs a glitch instead of stalling everything behind it, as TCP does. Frames from the
// hidden <video> are drawn onto the same canvas, so zoom, cursor and input work unchanged.
const rtc = { pc: null, active: false, timer: null, bytes: 0 };

// WebRTC bytes don't pass through the WebSocket, so count them from the connection's stats.
setInterval(async () => {
  if (!rtc.active || !rtc.pc) return;
  try {
    let total = 0;
    (await rtc.pc.getStats()).forEach((r) => { if (r.type === "inbound-rtp" && r.kind === "video") total += r.bytesReceived; });
    if (rtc.bytes) state.bytes += Math.max(0, total - rtc.bytes);
    rtc.bytes = total;
  } catch { /* closed meanwhile */ }
}, 1000);

function rtcWanted() { return state.hostWebrtc && prefs.transport !== "ws" && !!window.RTCPeerConnection; }

function waitIce(pc, ms) {
  if (pc.iceGatheringState === "complete") return Promise.resolve();
  return new Promise((resolve) => {
    const t = setTimeout(resolve, ms);
    pc.addEventListener("icegatheringstatechange", () => {
      if (pc.iceGatheringState === "complete") { clearTimeout(t); resolve(); }
    });
  });
}

async function startRtc() {
  stopRtc(false);
  const pc = new RTCPeerConnection({ iceServers: [] });  // same network: no STUN needed
  rtc.pc = pc;
  const tr = pc.addTransceiver("video", { direction: "recvonly" });
  try {  // prefer H.264: hardware-decoded almost everywhere
    const codecs = RTCRtpReceiver.getCapabilities?.("video")?.codecs || [];
    const h264 = codecs.filter((c) => /h264/i.test(c.mimeType));
    if (h264.length && tr.setCodecPreferences) tr.setCodecPreferences([...h264, ...codecs.filter((c) => !h264.includes(c))]);
  } catch { /* keep the browser's order */ }
  pc.ontrack = (e) => {
    els.rtcVideo.srcObject = e.streams[0] || new MediaStream([e.track]);
    els.rtcVideo.play().catch(() => {});
    drawRtcFrames(pc);
  };
  pc.onconnectionstatechange = () => {
    if (rtc.pc === pc && ["failed", "closed"].includes(pc.connectionState)) rtcFallback(`connection ${pc.connectionState}`);
  };
  try {
    await pc.setLocalDescription(await pc.createOffer());
    await waitIce(pc, 2000);
    if (rtc.pc !== pc) return;
    send({ type: "rtc-offer", sdp: pc.localDescription.sdp });
  } catch (e) { rtcFallback(e); return; }
  rtc.timer = setTimeout(() => { if (rtc.pc === pc && !rtc.active) rtcFallback("no video within 8 s"); }, 8000);
}

function drawRtcFrames(pc) {
  const v = els.rtcVideo;
  const draw = () => {
    if (rtc.pc !== pc) return;
    const w = v.videoWidth, h = v.videoHeight;
    if (w && h) {
      if (els.canvas.width !== w || els.canvas.height !== h) { els.canvas.width = w; els.canvas.height = h; fitCanvas(); }
      ctx.drawImage(v, 0, 0, w, h);
      state.updates += 1;
      gotFirstPicture();
      if (!rtc.active) {  // video flows: tell the host to stop sending frames on the WebSocket
        rtc.active = true;
        clearTimeout(rtc.timer);
        send({ type: "transport", value: "webrtc" });
      }
    }
    if (v.requestVideoFrameCallback) v.requestVideoFrameCallback(draw); else requestAnimationFrame(draw);
  };
  if (v.requestVideoFrameCallback) v.requestVideoFrameCallback(draw); else requestAnimationFrame(draw);
}

function stopRtc(tellHost) {
  clearTimeout(rtc.timer);
  const wasActive = rtc.active;
  rtc.active = false;
  rtc.bytes = 0;
  if (rtc.pc) { rtc.pc.close(); rtc.pc = null; }
  els.rtcVideo.srcObject = null;
  if (tellHost && (wasActive || tellHost === "always")) send({ type: "transport", value: "ws" });
}

function rtcFallback(reason) {
  if (!rtc.pc) return;
  console.warn("WebRTC unavailable, using the WebSocket:", reason);
  stopRtc("always");
}

els.transport.addEventListener("change", () => {
  prefs.transport = els.transport.value;
  savePrefs();
  if (rtcWanted()) startRtc(); else stopRtc("always");
});

function closePanel() { els.panel.hidden = true; els.settingsBtn.setAttribute("aria-expanded", "false"); }
els.settingsBtn.addEventListener("click", () => {
  els.panel.hidden = !els.panel.hidden;
  els.settingsBtn.setAttribute("aria-expanded", String(!els.panel.hidden));
  poke();
});

// ------------------------------------------------------------------ UI
function setStatus(text, kind = "") {
  els.statusText.textContent = text;
  els.status.className = `pill ${kind}`;
}

function showViewer() {
  els.login.hidden = true;
  els.viewer.hidden = false;
  els.connectBtn.classList.remove("busy");
  fitCanvas();
  poke();
}

function showLogin(message) {
  els.viewer.hidden = true;
  els.fsPrompt.hidden = true;
  els.waiting.hidden = true;
  els.connectBtn.classList.remove("busy");
  closePanel();
  resetZoom();
  els.login.hidden = false;
  els.loginError.textContent = message || "";
  if (message) { els.form.classList.remove("shake"); void els.form.offsetWidth; els.form.classList.add("shake"); }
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

els.pin.addEventListener("input", () => {
  els.pin.value = els.pin.value.replace(/\D/g, "").slice(0, 6);
  if (els.pin.value.length === 6) els.form.requestSubmit();
});
els.form.addEventListener("submit", (e) => {
  e.preventDefault();
  const pin = els.pin.value.trim();
  if (!/^\d{6}$/.test(pin)) { els.loginError.textContent = "The PIN has 6 digits."; return; }
  state.fromLink = false;
  // Submitting counts as a user gesture, so full screen is allowed right now.
  if (prefs.autoFullscreen) { showViewer(); els.waiting.hidden = false; els.viewer.requestFullscreen?.().catch(() => {}); }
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
