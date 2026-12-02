"""HTTP + WebSocket server that streams a monitor to paired receivers.

Protocol (one WebSocket per receiver, at /ws):
  receiver -> {"type": "auth", "pin": "123456", "monitor": 2}
  host     -> {"type": "hello", "monitor": {...}, "monitors": [...], "input": bool}
           |  {"type": "error", "message": "..."}  (then closes)
  host     -> binary message = one JPEG frame
  receiver -> {"type": "ack"}            after drawing a frame (flow control)
  host     -> {"type": "cursor", "x": 0..1, "y": 0..1, "visible": bool}
  receiver -> {"type": "input", "kind": "move"|"down"|"up"|"wheel"|"keydown"|"keyup", ...}
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path

from aiohttp import WSMsgType, web

from .capture import Monitor, Source
from .input_control import InputController
from .pairing import Pairing

log = logging.getLogger(__name__)
WEB_DIR = Path(__file__).parent / "web"

MAX_IN_FLIGHT = 2          # frames sent but not yet drawn by the receiver
AUTH_TIMEOUT = 30.0


class FlowControl:
    """Limits how many frames can be on the wire before the receiver draws them.

    Keeps latency low: on a slow link we skip frames instead of queueing them.
    """

    def __init__(self, limit: int = MAX_IN_FLIGHT):
        self.limit = limit
        self.in_flight = 0

    @property
    def full(self) -> bool:
        return self.in_flight >= self.limit

    def sent(self) -> None:
        self.in_flight += 1

    def acked(self) -> None:
        self.in_flight = max(0, self.in_flight - 1)


@dataclass
class StreamSettings:
    fps: int = 30
    quality: int = 70
    max_width: int | None = 1920
    default_monitor: int | None = None  # None = last monitor (usually the virtual one)
    allow_input: bool = False


class ScreenLinkServer:
    def __init__(self, source: Source, pairing: Pairing, settings: StreamSettings,
                 controller: InputController | None = None):
        self.source = source
        self.pairing = pairing
        self.settings = settings
        self.controller = controller  # used for cursor position and (optionally) input
        self.clients: set[web.WebSocketResponse] = set()

    # ---------------------------------------------------------------- app
    def build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self._index)
        app.router.add_get("/ws", self._ws)
        app.router.add_static("/static/", WEB_DIR)
        app.on_shutdown.append(self._on_shutdown)
        return app

    async def _index(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-store"})

    async def _on_shutdown(self, app: web.Application) -> None:
        for ws in list(self.clients):
            await ws.close(code=1001, message=b"host shutting down")

    def _pick_monitor(self, requested) -> Monitor | None:
        mons = self.source.monitors()
        if not mons:
            return None
        wanted = requested if requested is not None else self.settings.default_monitor
        for m in mons:
            if wanted is not None and m.index == int(wanted):
                return m
        return mons[-1]

    # ---------------------------------------------------------------- websocket
    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=10, max_msg_size=64 * 1024)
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
            await self._fail(ws, "Too many wrong PINs. Wait 30 seconds and try again.")
            return ws
        if not self.pairing.check(str(data.get("pin", "")), peer):
            log.warning("Rejected receiver %s: wrong PIN", peer)
            await self._fail(ws, "Wrong PIN.")
            return ws

        monitor = await asyncio.to_thread(self._pick_monitor, data.get("monitor"))
        if monitor is None:
            await self._fail(ws, "Host has no monitors to share.")
            return ws

        input_ok = bool(self.settings.allow_input and self.controller)
        await ws.send_json({
            "type": "hello",
            "monitor": monitor.to_dict(),
            "monitors": [m.to_dict() for m in await asyncio.to_thread(self.source.monitors)],
            "input": input_ok,
        })
        log.info("Receiver %s connected, showing monitor %d (%dx%d)",
                 peer, monitor.index, monitor.width, monitor.height)

        self.clients.add(ws)
        flow = FlowControl()
        sender = asyncio.create_task(self._send_loop(ws, monitor, flow))
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    ev = json.loads(msg.data)
                except ValueError:
                    continue
                if ev.get("type") == "ack":
                    flow.acked()
                elif ev.get("type") == "input" and input_ok:
                    await asyncio.to_thread(self.controller.handle, monitor, ev)
        finally:
            sender.cancel()
            self.clients.discard(ws)
            log.info("Receiver %s disconnected", peer)
        return ws

    async def _fail(self, ws: web.WebSocketResponse, message: str) -> None:
        await ws.send_json({"type": "error", "message": message})
        await ws.close()

    async def _send_loop(self, ws: web.WebSocketResponse, monitor: Monitor,
                         flow: FlowControl) -> None:
        s = self.settings
        interval = 1.0 / max(1, s.fps)
        last_sig = None
        last_cursor = None
        last_full = time.monotonic()
        try:
            while not ws.closed:
                started = time.monotonic()

                # cursor overlay (capture APIs usually don't include the pointer)
                cursor = await asyncio.to_thread(self._cursor_on, monitor)
                if cursor != last_cursor:
                    last_cursor = cursor
                    await ws.send_json({"type": "cursor", **cursor})

                # periodically resend even an unchanged screen, in case a frame was lost
                if started - last_full > 2.0:
                    last_sig = None
                if flow.full:
                    await asyncio.sleep(interval / 4)
                    continue
                frame = await asyncio.to_thread(
                    self.source.grab_encoded, monitor, last_sig, s.quality, s.max_width)
                if frame is not None:
                    flow.sent()
                    await ws.send_bytes(frame.jpeg)
                    last_sig = frame.signature
                    last_full = started

                await asyncio.sleep(max(0.0, interval - (time.monotonic() - started)))
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        except Exception:
            log.exception("Stream to receiver failed")
            await ws.close()

    def _cursor_on(self, monitor: Monitor) -> dict:
        if not self.controller:
            return {"visible": False, "x": 0, "y": 0}
        try:
            x, y = self.controller.cursor_position()
        except Exception:
            return {"visible": False, "x": 0, "y": 0}
        inside = (monitor.left <= x < monitor.left + monitor.width and
                  monitor.top <= y < monitor.top + monitor.height)
        return {
            "visible": inside,
            "x": round((x - monitor.left) / monitor.width, 4) if inside else 0,
            "y": round((y - monitor.top) / monitor.height, 4) if inside else 0,
        }
