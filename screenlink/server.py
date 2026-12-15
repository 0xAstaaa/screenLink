"""HTTP + WebSocket server that streams a monitor to paired receivers.

Protocol (one WebSocket per receiver, at /ws). Text messages are JSON:

  receiver -> {"type": "auth", "pin": "123456", "monitor": 2, "device": "Firefox on Linux",
                "remember": true}                  or "token": "..." instead of the PIN
  host     -> {"type": "hello", "monitor": {...}, "monitors": [...], "input": bool, "settings": {...}}
           |  {"type": "error", "message": "...", "code": "pin"|"untrusted"|...}  (then closes)
  hello also has "trusted": bool and, right after a PIN login with "remember", a new "token".
  host     -> binary update (see protocol.py): JPEG tiles that changed, or one H.264 frame
  receiver -> {"type": "ack"}                         after drawing an update (flow control)
  host     -> {"type": "cursor", "x": 0..1, "y": 0..1, "visible": bool}   (up to 100 Hz)
  receiver -> {"type": "input", "kind": "move"|"down"|"up"|"wheel"|"keydown"|"keyup"|"text", ...}
  receiver -> {"type": "settings", "fps": 60, "quality": 75, "maxWidth": 1920}
  receiver -> {"type": "monitor", "index": 2}         switch monitor without reconnecting
  host     -> {"type": "monitor", "monitor": {...}}
  receiver -> {"type": "ping", "t": 123.4}   host -> {"type": "pong", "t": 123.4}
  WebRTC (optional, see webrtc.py): rtc-offer / rtc-answer / transport messages
  receiver -> {"type": "audio", "on": bool, "codec": "opus"|"pcm"}   start/stop sound (see audio.py)
  host     -> binary audio packets (kind 3, see protocol.py) while sound is on
  host     -> {"type": "audio-error", "message": str}   the host couldn't capture sound
  host     -> {"type": "paused", "paused": bool}     sharing paused/resumed on the host (also in hello)
  host     -> {"type": "control", "allowed": bool}   the host granted or took back control
  receiver -> {"type": "request-control"}            ask the host for control
  both     -> {"type": "clipboard", "text": "..."}   (only with clipboard sync on; see hello)
  host     -> {"type": "file", "id": "...", "name": "...", "size": 123}   the host offers a file

With file transfer on, hello has "files": true and a per-connection "key". The receiver
uploads with POST /api/upload?name=... (header X-ScreenLink-Key) and downloads offers
from GET /api/files/<id>?key=...

Video codec: the receiver lists what it can decode in auth ("codecs": ["h264", "jpeg"])
and may ask for one in settings ("codec": "auto" | "h264" | "jpeg"). The host answers
with "codec" in hello, and with {"type": "codec", ...} when it changes. A receiver whose
H.264 decoder lost its place sends {"type": "keyframe"}.
"""

from __future__ import annotations

import asyncio
import io
import itertools
import json
import logging
import mimetypes
import secrets
import sys
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from aiohttp import WSMsgType, web
from PIL import Image

from .audio import AudioHub
from .capture import Monitor, Source
from .clipboard import MAX_TEXT as MAX_CLIP_TEXT
from .clipboard import Clipboard
from .devices import TrustedDevices
from .encoder import FrameEncoder
from .files import CHUNK, FileStore
from .input_control import InputController
from .pairing import Pairing
from .protocol import VideoFrame, pack, pack_video
from .video import EncoderSpec, H264Encoder

mimetypes.add_type("application/manifest+json", ".webmanifest")
log = logging.getLogger(__name__)
WEB_DIR = Path(__file__).parent / "web"

MAX_IN_FLIGHT = 2          # updates sent but not yet drawn by the receiver
AUTH_TIMEOUT = 30.0
CURSOR_HZ = 100
REFINE_AFTER = 0.35        # seconds of stillness before sending a sharp frame
REFINE_QUALITY = 90
MIN_QUALITY = 30
FPS_RANGE = (5, 60)
QUALITY_RANGE = (20, 95)
CLIP_POLL = 0.5            # seconds between host clipboard checks


@dataclass
class StreamSettings:
    fps: int = 60
    quality: int = 75
    max_width: int | None = 1920
    default_monitor: int | None = None  # None = last monitor (usually the virtual one)
    allow_input: bool = False
    adaptive: bool = True
    codec: str = "auto"   # auto (H.264 when possible) | h264 | jpeg


class FlowControl:
    """Limits how many updates can be on the wire before the receiver draws them.

    On a slow link the host waits (and captures a fresher frame) instead of
    queueing stale frames, so lag never builds up.
    """

    def __init__(self, limit: int = MAX_IN_FLIGHT):
        self.limit = limit
        self.in_flight = 0
        self._ready = asyncio.Event()
        self._ready.set()

    @property
    def full(self) -> bool:
        return self.in_flight >= self.limit

    def sent(self) -> None:
        self.in_flight += 1
        if self.full:
            self._ready.clear()

    def acked(self) -> None:
        self.in_flight = max(0, self.in_flight - 1)
        if not self.full:
            self._ready.set()

    async def wait(self) -> None:
        await self._ready.wait()


def host_os() -> str:
    """"windows", "mac" or "linux": lets the receiver translate shortcuts (⌘C <-> Ctrl+C)."""
    return "windows" if sys.platform == "win32" else "mac" if sys.platform == "darwin" else "linux"


def _clamp(value, lo, hi, default):
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


@dataclass
class Session:
    """State for one connected receiver."""

    id: int
    ws: web.WebSocketResponse
    peer: str
    device: str
    monitor: Monitor
    fps: int
    target_quality: int
    max_width: int | None
    connected_at: float = field(default_factory=time.time)
    key: str = field(default_factory=lambda: secrets.token_urlsafe(18))  # authorizes HTTP file transfers
    encoder: FrameEncoder = field(default_factory=FrameEncoder)
    flow: FlowControl = field(default_factory=FlowControl)
    quality: int = 0
    force_key: bool = True
    last_change: float = field(default_factory=time.monotonic)
    refined: bool = False
    last_quality_raise: float = field(default_factory=time.monotonic)
    # video codec
    client_codecs: frozenset = frozenset({"jpeg"})
    codec_pref: str = "auto"
    codec: str = "jpeg"
    video: H264Encoder | None = None
    video_sig: int | None = None
    video_reset: bool = False      # set from the event loop, applied by the encode thread
    video_label: str = ""
    transport: str = "ws"            # "webrtc" once the receiver gets video over WebRTC
    pc: object | None = None         # aiortc RTCPeerConnection
    audio_task: asyncio.Task | None = None
    control: bool = False            # may this receiver send mouse/keyboard input?
    control_requested: bool = False
    device_id: str | None = None   # set when this is a trusted device
    # stats, refreshed every second
    _count_updates: int = 0
    _count_bytes: int = 0
    _stats_since: float = field(default_factory=time.monotonic)
    stat_fps: float = 0.0
    stat_kbps: float = 0.0

    def __post_init__(self):
        self.quality = self.target_quality

    def apply_settings(self, data: dict) -> None:
        self.fps = _clamp(data.get("fps"), *FPS_RANGE, self.fps)
        self.target_quality = _clamp(data.get("quality"), *QUALITY_RANGE, self.target_quality)
        self.quality = self.target_quality  # a user choice applies at once; congestion lowers it again
        if "maxWidth" in data:
            mw = _clamp(data.get("maxWidth"), 0, 7680, 0)
            self.max_width = mw if mw >= 640 else None
        if data.get("codec") in ("auto", "h264", "jpeg"):
            self.codec_pref = data["codec"]
        self.force_key = True
        self.video_reset = True   # new fps/quality/size: start a fresh H.264 stream

    def settings_dict(self) -> dict:
        return {"fps": self.fps, "quality": self.target_quality, "maxWidth": self.max_width or 0,
                "codec": self.codec_pref}

    def record(self, nbytes: int) -> None:
        self._count_updates += 1
        self._count_bytes += nbytes
        self._roll()

    def _roll(self) -> None:
        now = time.monotonic()
        if now - self._stats_since >= 1.0:
            dt = now - self._stats_since
            self.stat_fps = self._count_updates / dt
            self.stat_kbps = self._count_bytes * 8 / 1000 / dt
            self._count_updates = self._count_bytes = 0
            self._stats_since = now

    def to_dict(self) -> dict:
        self._roll()
        return {
            "id": self.id, "peer": self.peer, "device": self.device,
            "monitor": self.monitor.index,
            "resolution": f"{self.monitor.width}x{self.monitor.height}",
            "fps": round(self.stat_fps, 1), "kbps": round(self.stat_kbps),
            "quality": self.quality, "connectedFor": round(time.time() - self.connected_at),
            "codec": "WebRTC (UDP)" if self.transport == "webrtc"
            else f"H.264 · {self.video_label}" if self.codec == "h264" else "JPEG tiles",
            "control": self.control, "controlRequested": self.control_requested,
            "trusted": self.device_id is not None,
        }


class ScreenLinkServer:
    def __init__(self, source: Source, pairing: Pairing, settings: StreamSettings,
                 controller: InputController | None = None, video_spec: EncoderSpec | None = None,
                 clipboard: Clipboard | None = None,
                 webrtc: bool = False,
                 audio: AudioHub | None = None,
                 files: FileStore | None = None,
                 devices: TrustedDevices | None = None):
        self.source = source
        self.pairing = pairing
        self.settings = settings
        self.controller = controller  # cursor position and (optionally) input
        self.video_spec = video_spec  # working H.264 encoder, or None for JPEG tiles only
        self.sessions: dict[int, Session] = {}
        self._ids = itertools.count(1)
        self.port: int | None = None
        self.scheme = "http"
        self.fingerprint: str | None = None   # set in --https mode
        self.advertiser = None                 # discovery.Advertiser, if announcing NAME.local
        self.clipboard = clipboard             # host clipboard backend when sync is on
        self.webrtc = webrtc                   # offer the WebRTC transport
        self.audio = audio                     # sound streaming, when enabled
        self.paused = False                    # host paused sharing: receivers keep the last picture
        self.listeners: list = []              # callables(event: str, session) for the tray app
        self.files = files                     # file transfer, when enabled
        self.devices = devices or TrustedDevices()  # in memory unless given a file
        self.clip_poll = CLIP_POLL
        self._clip_text: str | None = None     # last text seen on (or written to) the host clipboard
        self._clip_task: asyncio.Task | None = None

    # ---------------------------------------------------------------- app
    def build_app(self) -> web.Application:
        from .dashboard import add_dashboard_routes

        app = web.Application()
        app.router.add_get("/", self._index)
        app.router.add_get("/ws", self._ws)
        app.router.add_static("/static/", WEB_DIR)
        add_dashboard_routes(app, self)
        app.on_shutdown.append(self._on_shutdown)
        if self.files:
            app.router.add_post("/api/upload", self._upload)
            app.router.add_get("/api/files/{oid}", self._download)
            app.on_cleanup.append(lambda _app: asyncio.to_thread(self.files.close))
        if self.clipboard:
            app.on_startup.append(self._start_clipboard)
            app.on_cleanup.append(self._stop_clipboard)
        return app

    async def _index(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-store"})

    async def _on_shutdown(self, app: web.Application) -> None:
        for s in list(self.sessions.values()):
            await s.ws.close(code=1001, message=b"host shutting down")

    # ---------------------------------------------------------------- clipboard
    async def _start_clipboard(self, app: web.Application) -> None:
        self._clip_text = await self._read_clipboard()  # don't push what was already there
        self._clip_task = asyncio.create_task(self._clipboard_loop())

    async def _stop_clipboard(self, app: web.Application) -> None:
        if self._clip_task:
            self._clip_task.cancel()

    async def _read_clipboard(self) -> str | None:
        try:
            text = await asyncio.to_thread(self.clipboard.get)
        except Exception as e:  # a busy or broken clipboard must not stop the stream
            log.debug("Clipboard read failed: %s", e)
            return None
        return text[:MAX_CLIP_TEXT] if text else text

    async def _clipboard_loop(self) -> None:
        """Watch the host clipboard and send new text to every receiver."""
        while True:
            await asyncio.sleep(self.clip_poll)
            if not self.sessions:
                continue
            text = await self._read_clipboard()
            if not text or text == self._clip_text:
                continue
            self._clip_text = text
            await self._broadcast_clipboard(text, origin=None)

    async def _broadcast_clipboard(self, text: str, origin: Session | None) -> None:
        for s in list(self.sessions.values()):
            if s is origin:
                continue
            try:
                await s.ws.send_json({"type": "clipboard", "text": text})
            except (ConnectionError, RuntimeError):
                pass

    async def _receive_clipboard(self, s: Session, text) -> None:
        if not isinstance(text, str) or not text or text == self._clip_text:
            return
        text = text[:MAX_CLIP_TEXT]
        previous, self._clip_text = self._clip_text, text  # before the write, so the watcher won't echo it
        try:
            await asyncio.to_thread(self.clipboard.set, text)
        except Exception as e:
            self._clip_text = previous
            log.warning("Could not write the clipboard: %s", e)
            return
        log.info("Clipboard from receiver #%d (%d characters)", s.id, len(text))
        await self._broadcast_clipboard(text, origin=s)

    # ---------------------------------------------------------------- WebRTC
    async def _rtc_offer(self, s: Session, sdp: str) -> None:
        from . import webrtc
        await self._close_rtc(s)
        try:
            s.pc, answer = await webrtc.answer(self, s, sdp)
        except Exception as e:
            log.warning("WebRTC setup failed for receiver #%d: %s", s.id, e)
            await s.ws.send_json({"type": "rtc-error", "message": str(e)})
            return
        await s.ws.send_json({"type": "rtc-answer", "sdp": answer})

    async def _set_transport(self, s: Session, value) -> None:
        if value == "webrtc" and s.pc is not None and s.pc.connectionState == "connected":
            s.transport = "webrtc"
            log.info("Receiver #%d now gets video over WebRTC", s.id)
        elif value == "ws":
            await self._close_rtc(s)

    async def _close_rtc(self, s: Session) -> None:
        if s.transport == "webrtc":
            s.transport = "ws"
            s.force_key = True
            s.encoder.reset()
            s.video_reset = True
        if s.pc is not None:
            pc, s.pc = s.pc, None
            await pc.close()

    # ---------------------------------------------------------------- audio
    async def _set_audio(self, s: Session, on: bool, codec: str) -> None:
        if s.audio_task:
            s.audio_task.cancel()
            s.audio_task = None
            self.audio.unsubscribe(s.id)
        if on:
            queue = self.audio.subscribe(s.id, codec)
            s.audio_task = asyncio.create_task(self._audio_loop(s, queue))
            log.info("Receiver #%d turned sound on (%s)", s.id, codec)

    async def _audio_loop(self, s: Session, queue: asyncio.Queue) -> None:
        try:
            while not s.ws.closed:
                data = await queue.get()
                if isinstance(data, str):  # capture failed: tell the receiver and stop listening
                    self.audio.unsubscribe(s.id)
                    s.audio_task = None
                    await s.ws.send_json({"type": "audio-error", "message": data})
                    return
                await s.ws.send_bytes(data)
                s._count_bytes += len(data)  # bandwidth only; not a picture update
        except (ConnectionError, RuntimeError):
            pass

    # ---------------------------------------------------------------- files
    def _session_by_key(self, key: str | None) -> Session | None:
        if not key:
            return None
        for s in self.sessions.values():
            if secrets.compare_digest(s.key, key):
                return s
        return None

    async def _upload(self, request: web.Request) -> web.Response:
        s = self._session_by_key(request.headers.get("X-ScreenLink-Key"))
        if s is None:
            raise web.HTTPForbidden(text="Not connected.")
        name = request.query.get("name", "file")
        try:
            item = await self.files.save_upload(name, request.content.iter_chunked(CHUNK), s.device)
        except ValueError as e:
            raise web.HTTPRequestEntityTooLarge(max_size=0, actual_size=0, text=str(e)) from e
        log.info("Received %s (%d bytes) from receiver #%d", item.name, item.size, s.id)
        return web.json_response({"name": item.name, "size": item.size})

    async def _download(self, request: web.Request) -> web.StreamResponse:
        s = self._session_by_key(request.query.get("key"))
        offer = self.files.get_offer(request.match_info["oid"], s.id) if s else None
        if offer is None:
            raise web.HTTPNotFound(text="This file is no longer available.")
        quoted = urllib.parse.quote(offer.name)
        return web.FileResponse(offer.path, headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quoted}",
            "Content-Type": "application/octet-stream", "Cache-Control": "no-store"})

    async def offer_file(self, session_id: int, name: str, chunks) -> bool:
        """Dashboard upload: offer a file to one receiver."""
        s = self.sessions.get(session_id)
        if s is None or self.files is None:
            return False
        offer = await self.files.add_offer(name, chunks, s.id)
        await s.ws.send_json({"type": "file", "id": offer.id, "name": offer.name, "size": offer.size})
        log.info("Offered %s (%d bytes) to receiver #%d", offer.name, offer.size, s.id)
        return True

    def _find_monitor(self, requested) -> Monitor | None:
        mons = self.source.monitors()
        if not mons:
            return None
        wanted = requested if requested is not None else self.settings.default_monitor
        for m in mons:
            try:
                if wanted is not None and m.index == int(wanted):
                    return m
            except (TypeError, ValueError):
                break
        return mons[-1]

    async def identify(self, monitor_index: int | None = None) -> int:
        """Flash the monitor number on receivers (all, or those showing one monitor)."""
        count = 0
        for s in list(self.sessions.values()):
            if monitor_index is None or s.monitor.index == monitor_index:
                try:
                    await s.ws.send_json({"type": "identify", "monitor": s.monitor.index})
                    count += 1
                except ConnectionResetError:
                    pass
        return count

    def thumbnail(self, monitor_index: int, width: int = 360) -> bytes | None:
        """Small JPEG preview of a monitor for the dashboard."""
        mon = next((m for m in self.source.monitors() if m.index == monitor_index), None)
        if mon is None:
            return None
        frame = self.source.grab(mon)
        arr = np.ascontiguousarray(frame.pixels)
        img = Image.frombuffer("RGB", (arr.shape[1], arr.shape[0]), arr, "raw", frame.mode, 0, 1)
        img.thumbnail((width, width), Image.Resampling.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=60)
        return buf.getvalue()

    async def set_paused(self, paused: bool) -> None:
        if paused == self.paused:
            return
        self.paused = paused
        log.info("Sharing %s", "paused" if paused else "resumed")
        for s in list(self.sessions.values()):
            s.force_key = True  # resume with a full picture
            try:
                await s.ws.send_json({"type": "paused", "paused": paused})
            except (ConnectionError, RuntimeError):
                pass

    def _emit(self, event: str, session: Session) -> None:
        for listener in list(self.listeners):
            try:
                listener(event, session)
            except Exception:  # a listener must never break streaming
                log.debug("listener failed", exc_info=True)

    async def set_control(self, session_id: int, allowed: bool) -> bool:
        """Give or take back mouse/keyboard control for one receiver."""
        s = self.sessions.get(session_id)
        if not s or (allowed and not self.controller):
            return False
        s.control = allowed
        s.control_requested = False
        try:
            await s.ws.send_json({"type": "control", "allowed": allowed})
        except (ConnectionError, RuntimeError):
            pass
        log.info("Receiver #%d control %s", s.id, "allowed" if allowed else "revoked")
        return True

    def forget_device(self, device_id: str) -> bool:
        """Stop trusting a device and disconnect it if it's connected."""
        found = self.devices.forget(device_id)
        for s in list(self.sessions.values()):
            if s.device_id == device_id:
                asyncio.ensure_future(s.ws.close(code=4001, message=b"device forgotten"))
        return found

    def kick(self, session_id: int) -> bool:
        s = self.sessions.get(session_id)
        if not s:
            return False
        asyncio.ensure_future(s.ws.close(code=4000, message=b"disconnected by host"))
        return True

    # ---------------------------------------------------------------- websocket
    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=10, max_msg_size=512 * 1024)
        await ws.prepare(request)
        peer = request.remote or "unknown"

        try:
            msg = await ws.receive(timeout=AUTH_TIMEOUT)
            data = json.loads(msg.data) if msg.type == WSMsgType.TEXT else {}
        except (asyncio.TimeoutError, ValueError):
            await ws.close()
            return ws

        if data.get("type") != "auth":
            await ws.close()
            return ws
        if self.pairing.is_locked(peer):
            await self._fail(ws, "Too many wrong PINs. Wait 30 seconds and try again.", "locked")
            return ws
        device_name = str(data.get("device", ""))[:60] or "Browser"
        device = self.devices.check(data["token"]) if data.get("token") else None
        new_token = None
        if device is None:
            pin = str(data.get("pin", ""))
            if not self.pairing.check(pin, peer):  # a bad token also counts as a failed try
                if data.get("token") and not pin:
                    log.warning("Rejected receiver %s: unknown device token", peer)
                    await self._fail(ws, "This device is no longer trusted. Enter the PIN.", "untrusted")
                else:
                    log.warning("Rejected receiver %s: wrong PIN", peer)
                    await self._fail(ws, "Wrong PIN.", "pin")
                return ws
            if data.get("remember"):
                device, new_token = self.devices.issue(device_name)

        monitor = await asyncio.to_thread(self._find_monitor, data.get("monitor"))
        if monitor is None:
            await self._fail(ws, "Host has no monitors to share.")
            return ws

        st = self.settings
        session = Session(id=next(self._ids), ws=ws, peer=peer, device=device_name,
                          monitor=monitor, fps=st.fps, target_quality=st.quality,
                          max_width=st.max_width, device_id=device.id if device else None)
        if isinstance(data.get("settings"), dict):
            session.apply_settings(data["settings"])
        if isinstance(data.get("codecs"), list):
            session.client_codecs = frozenset(str(c) for c in data["codecs"][:8])
        session.codec = self._choose_codec(session)
        # --allow-input gives control to every new receiver; the dashboard can change it per device
        session.control = bool(st.allow_input and self.controller)

        await ws.send_json({
            "type": "hello",
            "monitor": monitor.to_dict(),
            "monitors": [m.to_dict() for m in await asyncio.to_thread(self.source.monitors)],
            "paused": self.paused,
            "hostOs": host_os(),
            "input": session.control,
            "canControl": self.controller is not None,
            "clipboard": self.clipboard is not None,
            "webrtc": self.webrtc,
            "audio": self.audio.codecs() if self.audio else [],
            "files": self.files is not None,
            **({"key": session.key} if self.files else {}),
            "trusted": device is not None,
            **({"token": new_token} if new_token else {}),
            "settings": session.settings_dict(),
            **self._codec_info(session),
        })
        log.info("Receiver #%d %s (%s) connected, showing monitor %d (%dx%d)", session.id,
                 peer, session.device, monitor.index, monitor.width, monitor.height)

        self.sessions[session.id] = session
        self._emit("connected", session)
        tasks = [asyncio.create_task(self._send_loop(session))]
        if self.controller and not self.source.cursor_in_picture:
            tasks.append(asyncio.create_task(self._cursor_loop(session)))
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    ev = json.loads(msg.data)
                except ValueError:
                    continue
                await self._handle(session, ev)
        finally:
            for t in tasks:
                t.cancel()
            self.sessions.pop(session.id, None)
            await self._close_rtc(session)
            if session.audio_task:
                await self._set_audio(session, False, "")
            if self.files:
                self.files.drop_session(session.id)
            if session.video is not None:
                session.video.close()
            log.info("Receiver #%d %s disconnected", session.id, peer)
            self._emit("disconnected", session)
        return ws

    async def _handle(self, s: Session, ev: dict) -> None:
        kind = ev.get("type")
        if kind == "ack":
            s.flow.acked()
        elif kind == "input" and s.control and self.controller:
            await asyncio.to_thread(self.controller.handle, s.monitor, ev)
        elif kind == "ping":
            await s.ws.send_json({"type": "pong", "t": ev.get("t")})
        elif kind == "settings":
            s.apply_settings(ev)
            await self._renegotiate(s)
        elif kind == "clipboard" and self.clipboard:
            await self._receive_clipboard(s, ev.get("text"))
        elif kind == "rtc-offer" and self.webrtc:
            await self._rtc_offer(s, str(ev.get("sdp", "")))
        elif kind == "transport":
            await self._set_transport(s, ev.get("value"))
        elif kind == "audio" and self.audio:
            await self._set_audio(s, bool(ev.get("on")), str(ev.get("codec", "pcm")))
        elif kind == "request-control" and self.controller and not s.control:
            if not s.control_requested:
                log.info("Receiver #%d (%s) asks for control; allow it on the dashboard", s.id, s.device)
            s.control_requested = True
        elif kind == "keyframe":
            s.force_key = True
        elif kind == "monitor":
            m = await asyncio.to_thread(self._find_monitor, ev.get("index"))
            if m is not None:
                s.monitor = m
                s.encoder.reset()
                s.force_key = True
                s.video_reset = True
                await s.ws.send_json({"type": "monitor", "monitor": m.to_dict()})
                log.info("Receiver #%d switched to monitor %d", s.id, m.index)

    # ---------------------------------------------------------------- codec choice
    def _choose_codec(self, s: Session) -> str:
        if self.video_spec is None or self.settings.codec == "jpeg" or s.codec_pref == "jpeg":
            return "jpeg"
        return "h264" if "h264" in s.client_codecs else "jpeg"

    def _codec_info(self, s: Session) -> dict:
        s.video_label = self.video_spec.label if self.video_spec and s.codec == "h264" else ""
        return {"codec": s.codec, "encoder": s.video_label or "JPEG tiles",
                "h264Available": self.video_spec is not None and self.settings.codec != "jpeg"}

    async def _renegotiate(self, s: Session, force: str | None = None) -> None:
        codec = force or self._choose_codec(s)
        if codec != s.codec:
            s.codec = codec
            s.encoder.reset()
            s.video_reset = True
            s.force_key = True
            await s.ws.send_json({"type": "codec", **self._codec_info(s)})
            log.info("Receiver #%d now uses %s", s.id, s.video_label or "JPEG tiles")

    async def _fail(self, ws: web.WebSocketResponse, message: str, code: str = "error") -> None:
        await ws.send_json({"type": "error", "message": message, "code": code})
        await ws.close()

    # ---------------------------------------------------------------- streaming
    def _produce(self, s: Session, key: bool, refine: bool):
        frame = self.source.grab(s.monitor)
        quality = REFINE_QUALITY if refine else s.quality
        return s.encoder.encode(frame, quality, s.max_width, key=key, refine=refine)

    def _produce_video(self, s: Session, key: bool) -> VideoFrame | None:
        if s.video_reset:
            s.video_reset = False
            if s.video is not None:
                s.video.close()
                s.video = None
        frame = self.source.grab(s.monitor)
        if not key and s.video is not None and frame.signature == s.video_sig:
            return None
        h, w = frame.pixels.shape[:2]
        tw, th = w, h
        if s.max_width and w > s.max_width:
            tw, th = s.max_width, max(2, round(h * s.max_width / w))
        tw, th = tw - tw % 2, th - th % 2
        if s.video is None or (s.video.width, s.video.height) != (tw, th):
            if s.video is not None:
                s.video.close()
            s.video = H264Encoder(self.video_spec, tw, th, s.fps, s.target_quality)
            key = True
        packets = s.video.encode(frame.pixels, frame.mode, force_key=key)
        s.video_sig = frame.signature
        data = b"".join(d for d, _ in packets)
        if not data:
            return None
        return VideoFrame(tw, th, any(k for _, k in packets), data)

    async def _send_loop(self, s: Session) -> None:
        try:
            while not s.ws.closed:
                if self.paused:
                    await asyncio.sleep(0.1)
                    continue
                started = time.monotonic()
                interval = 1.0 / s.fps

                if s.transport == "webrtc":  # the picture goes over WebRTC instead
                    await asyncio.sleep(0.1)
                    continue
                if s.flow.full:
                    await s.flow.wait()
                    # Waited longer than a frame for the receiver: the link is the bottleneck.
                    if self.settings.adaptive and time.monotonic() - started > interval:
                        s.quality = max(MIN_QUALITY, s.quality - 5)
                        s.last_quality_raise = time.monotonic()
                    continue

                now = time.monotonic()
                key, s.force_key = s.force_key, False

                if s.codec == "h264":
                    try:
                        vf = await asyncio.to_thread(self._produce_video, s, key)
                    except Exception as exc:  # e.g. a hardware encoder failing mid-stream
                        log.warning("H.264 failed for receiver #%d (%s); using JPEG tiles.", s.id, exc)
                        await self._renegotiate(s, force="jpeg")
                        continue
                    if vf is not None:
                        payload = pack_video(vf)
                        s.flow.sent()
                        await s.ws.send_bytes(payload)
                        s.record(len(payload))
                    await asyncio.sleep(max(0.0, interval - (time.monotonic() - started)))
                    continue

                refine = (not key and not s.refined and now - s.last_change > REFINE_AFTER
                          and s.quality < REFINE_QUALITY)
                update = await asyncio.to_thread(self._produce, s, key or refine, refine)

                if update is not None:
                    payload = pack(update)
                    s.flow.sent()
                    await s.ws.send_bytes(payload)
                    s.record(len(payload))
                    if refine:
                        s.refined = True
                    else:
                        s.last_change, s.refined = now, False
                    if (self.settings.adaptive and s.quality < s.target_quality
                            and now - s.last_quality_raise > 1.0):
                        s.quality = min(s.target_quality, s.quality + 5)
                        s.last_quality_raise = now

                await asyncio.sleep(max(0.0, interval - (time.monotonic() - started)))
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        except Exception:
            log.exception("Stream to receiver #%d failed", s.id)
            await s.ws.close()

    async def _cursor_loop(self, s: Session) -> None:
        """Cursor runs on its own fast loop so the pointer stays smooth even when
        frames are slow; most capture APIs don't include the pointer anyway."""
        last = None
        try:
            while not s.ws.closed:
                try:
                    x, y = self.controller.cursor_position()
                except Exception:
                    x, y = -1, -1
                m = s.monitor
                if m.contains(x, y):
                    cur = {"visible": True, "x": round((x - m.left) / m.width, 4),
                           "y": round((y - m.top) / m.height, 4)}
                else:
                    cur = {"visible": False, "x": 0, "y": 0}
                if cur != last:
                    last = cur
                    await s.ws.send_json({"type": "cursor", **cur})
                await asyncio.sleep(1.0 / CURSOR_HZ)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
