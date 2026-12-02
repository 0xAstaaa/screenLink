"use strict";
// Host dashboard: shows the pairing QR/PIN and the connected receivers.

const $ = (id) => document.getElementById(id);
let lastUrl = "";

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

function cell(text) { const td = document.createElement("td"); td.textContent = text; return td; }

function render(st) {
  $("host-status").textContent = "Running";
  $("host-status").className = "pill ok";
  if (st.url !== lastUrl) {
    lastUrl = st.url;
    $("url").textContent = st.url;
    $("qr").src = `/host/qr.svg?t=${Date.now()}`;
  }
  $("pin").textContent = st.pin;
  $("input-state").textContent = st.input ? "allowed" : "off (start with --allow-input to enable)";
  $("monitors").replaceChildren(...st.monitors.map((m) => {
    const li = document.createElement("li");
    li.textContent = `Monitor ${m.index}: ${m.width}×${m.height} at (${m.left}, ${m.top})`;
    return li;
  }));

  const rows = st.receivers.map((r) => {
    const tr = document.createElement("tr");
    tr.append(cell(r.device), cell(r.peer), cell(`${r.monitor} (${r.resolution})`),
      cell(r.fps), cell(fmtKbps(r.kbps)), cell(r.quality), cell(fmtAge(r.connectedFor)));
    const td = document.createElement("td");
    const b = document.createElement("button");
    b.type = "button"; b.className = "secondary"; b.textContent = "Disconnect";
    b.onclick = () => action(`/host/api/kick/${r.id}`).then(refresh).catch(() => {});
    td.append(b); tr.append(td);
    return tr;
  });
  document.querySelector("#receivers tbody").replaceChildren(...rows);
  $("receivers").hidden = rows.length === 0;
  $("empty").hidden = rows.length > 0;
  $("count").textContent = rows.length;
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
  try { await navigator.clipboard.writeText(lastUrl); $("copy-btn").textContent = "Copied"; }
  catch { $("copy-btn").textContent = "Copy failed"; }
  setTimeout(() => ($("copy-btn").textContent = "Copy"), 1500);
};
$("new-pin-btn").onclick = () => action("/host/api/new-pin").then(refresh).catch(() => {});

refresh();
setInterval(refresh, 1000);
