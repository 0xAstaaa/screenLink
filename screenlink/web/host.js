"use strict";
// Host dashboard: pairing QR/PIN, a live map of this computer's monitors,
// and the connected receivers.

const $ = (id) => document.getElementById(id);
let lastUrl = "";
let mapKey = "";
const tiles = new Map(); // monitor index -> { el, img, chips }

function controlButton(r, canControl) {
  if (!canControl) return "—";
  const b = el("button", { type: "button", className: r.control ? "tiny" : "secondary tiny" });
  b.textContent = r.control ? "On · revoke" : r.controlRequested ? "✋ Allow" : "Allow";
  if (r.controlRequested && !r.control) b.classList.add("asking");
  b.title = r.control ? "Stop this device controlling the mouse and keyboard" : "Let this device control the mouse and keyboard";
  b.onclick = () => action(`/host/api/control/${r.id}?allow=${r.control ? 0 : 1}`).then(refresh).catch(() => {});
  return b;
}

function fmtKbps(k) { return k >= 1000 ? `${(k / 1000).toFixed(1)} Mb/s` : `${k} kb/s`; }
function fmtAge(s) {
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}

async function action(path) {
  const r = await fetch(path, { method: "POST", headers: { "X-ScreenLink": "1" } });
  if (!r.ok) throw new Error(await r.text());
  return r.json();
}

function el(tag, props = {}, ...children) {
  const e = Object.assign(document.createElement(tag), props);
  e.append(...children);
  return e;
}

// ------------------------------------------------------------------ monitor map
function buildMap(monitors) {
  const map = $("map");
  tiles.clear();
  const minX = Math.min(...monitors.map((m) => m.left));
  const minY = Math.min(...monitors.map((m) => m.top));
  const maxX = Math.max(...monitors.map((m) => m.left + m.width));
  const maxY = Math.max(...monitors.map((m) => m.top + m.height));
  const totalW = maxX - minX;
  const totalH = maxY - minY;
  map.style.aspectRatio = `${totalW} / ${totalH}`;
  map.style.width = `min(100%, ${Math.round((380 * totalW) / totalH)}px)`;

  map.replaceChildren(...monitors.map((m) => {
    const img = el("img", { alt: `Monitor ${m.index} preview`, draggable: false });
    const chips = el("div", { className: "chips" });
    const identify = el("button", { type: "button", className: "secondary tiny", textContent: "Identify" });
    identify.onclick = () => action(`/host/api/identify?monitor=${m.index}`).catch(() => {});
    const tile = el("div", { className: "mon" },
      img,
      el("div", { className: "mon-label" }, el("strong", { textContent: m.index }), ` ${m.width}×${m.height}`),
      chips, identify);
    Object.assign(tile.style, {
      left: `${((m.left - minX) / totalW) * 100}%`, top: `${((m.top - minY) / totalH) * 100}%`,
      width: `${(m.width / totalW) * 100}%`, height: `${(m.height / totalH) * 100}%`,
    });
    tiles.set(m.index, { el: tile, img, chips });
    return tile;
  }));
  refreshThumbs();
}

function refreshThumbs() {
  for (const [index, t] of tiles) {
    const next = new Image();
    next.onload = () => { t.img.src = next.src; t.el.classList.add("live"); };
    next.src = `/host/api/thumb/${index}.jpg?t=${Date.now()}`;
  }
}

function updateChips(receivers) {
  for (const [index, t] of tiles) {
    const here = receivers.filter((r) => r.monitor === index);
    t.chips.replaceChildren(...here.map((r) => el("span", { className: "chip", textContent: r.device })));
    t.el.classList.toggle("watched", here.length > 0);
  }
}

// ------------------------------------------------------------------ render
function render(st) {
  $("host-status").textContent = st.paused ? "⏸ Paused" : "● Live";
  $("host-status").className = st.paused ? "pill warn" : "pill ok";
  $("pause-btn").textContent = st.paused ? "▶ Resume sharing" : "⏸ Pause sharing";
  $("pause-btn").dataset.paused = st.paused ? "1" : "0";
  if (st.url !== lastUrl) {
    lastUrl = st.url;
    $("url").textContent = st.url;
    $("qr").src = `/host/qr.svg?t=${Date.now()}`;
  }
  $("pin").textContent = st.pin;
  $("local-name-row").hidden = !st.localName;
  $("no-local-name").hidden = !!st.localName;
  if (st.localName) $("local-name").textContent = st.localName;
  $("https-badge").hidden = !st.https;
  if (st.fingerprint) $("https-badge").title = `Certificate SHA-256:\n${st.fingerprint}`;
  $("input-state").textContent = !st.canControl ? "not available on this host"
    : st.input ? "every new device gets it (--allow-input)" : "only devices you allow below";
  $("clip-state").textContent = st.clipboard ? "on" : "off (start with --clipboard to enable)";

  const key = JSON.stringify(st.monitors);
  if (key !== mapKey) { mapKey = key; buildMap(st.monitors); }
  updateChips(st.receivers);

  const rows = st.receivers.map((r) => {
    const b = el("button", { type: "button", className: "secondary tiny", textContent: "Disconnect" });
    b.onclick = () => action(`/host/api/kick/${r.id}`).then(refresh).catch(() => {});
    const actions = el("td", { className: "actions" });
    if (st.files) {
      const f = el("button", { type: "button", className: "secondary tiny", textContent: "Send file" });
      f.onclick = () => pickAndSend(r.id, f);
      actions.append(f);
    }
    actions.append(b);
    return el("tr", {},
      el("td", { textContent: r.trusted ? `✓ ${r.device}` : r.device, title: r.trusted ? "Trusted device" : "" }),
      el("td", { textContent: r.peer }),
      el("td", { textContent: `${r.monitor} (${r.resolution})` }), el("td", { textContent: r.codec }),
      el("td", { textContent: r.fps }),
      el("td", { textContent: fmtKbps(r.kbps) }), el("td", { textContent: r.codec.startsWith("H.264") ? "auto" : r.quality }),
      el("td", { textContent: fmtAge(r.connectedFor) }), el("td", {}, controlButton(r, st.canControl)), actions);
  });
  document.querySelector("#receivers tbody").replaceChildren(...rows);
  renderFiles(st.files);
  renderDevices(st.devices || []);
  $("receivers").hidden = rows.length === 0;
  $("empty").hidden = rows.length > 0;
  $("count").textContent = rows.length;
}

function fmtSize(n) {
  return n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : n >= 1e6 ? `${(n / 1e6).toFixed(1)} MB`
    : n >= 1e3 ? `${Math.round(n / 1e3)} KB` : `${n} B`;
}

function renderFiles(files) {
  $("files-card").hidden = !files;
  if (!files) return;
  $("files-folder").textContent = files.folder;
  $("files-empty").hidden = files.received.length > 0;
  $("files-list").replaceChildren(...files.received.map((f) => el("li", {},
    el("strong", { textContent: f.name }), ` ${fmtSize(f.size)} · from ${f.device} · `,
    new Date(f.at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }))));
}

let sendTarget = null;
function pickAndSend(sid, button) { sendTarget = { sid, button }; $("send-input").click(); }
$("send-input").onchange = async () => {
  const file = $("send-input").files[0];
  $("send-input").value = "";
  if (!file || !sendTarget) return;
  const { sid, button } = sendTarget;
  button.textContent = "Sending…";
  button.disabled = true;
  try {
    const r = await fetch(`/host/api/send-file/${sid}?name=${encodeURIComponent(file.name)}`,
      { method: "POST", headers: { "X-ScreenLink": "1" }, body: file });
    button.textContent = r.ok ? "Sent ✓" : "Failed";
  } catch { button.textContent = "Failed"; }
  setTimeout(refresh, 1500);
};
$("open-downloads").onclick = () => action("/host/api/open-downloads").catch(() => {});

function fmtWhen(t) {
  const d = new Date(t * 1000);
  return d.toDateString() === new Date().toDateString()
    ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
    : d.toLocaleDateString([], { day: "numeric", month: "short" });
}

function renderDevices(devices) {
  const rows = devices.map((d) => {
    const b = el("button", { type: "button", className: "secondary tiny", textContent: "Forget" });
    b.onclick = () => { if (confirm(`Forget "${d.name}"? It will need the PIN again.`)) action(`/host/api/forget/${d.id}`).then(refresh).catch(() => {}); };
    return el("tr", {}, el("td", { textContent: d.name }), el("td", { textContent: fmtWhen(d.created) }),
      el("td", { textContent: fmtWhen(d.lastSeen) }), el("td", {}, b));
  });
  document.querySelector("#devices tbody").replaceChildren(...rows);
  $("devices").hidden = rows.length === 0;
  $("dev-empty").hidden = rows.length > 0;
  $("dev-count").textContent = rows.length;
}

async function refresh() {
  try {
    const r = await fetch("/host/api/state", { cache: "no-store" });
    if (!r.ok) throw new Error(r.status);
    render(await r.json());
  } catch {
    $("host-status").textContent = "Host stopped";
    $("host-status").className = "pill bad";
  }
}

$("copy-btn").onclick = async () => {
  try { await navigator.clipboard.writeText(lastUrl); $("copy-btn").textContent = "Copied ✓"; }
  catch { $("copy-btn").textContent = "Copy failed"; }
  setTimeout(() => ($("copy-btn").textContent = "Copy"), 1500);
};
$("pause-btn").onclick = () => action(`/host/api/pause?on=${$("pause-btn").dataset.paused === "1" ? 0 : 1}`).then(refresh).catch(() => {});
$("new-pin-btn").onclick = () => action("/host/api/new-pin").then(refresh).catch(() => {});
$("identify-all").onclick = () => action("/host/api/identify").catch(() => {});

refresh();
setInterval(refresh, 1000);
setInterval(() => { if (!document.hidden) refreshThumbs(); }, 2000);
