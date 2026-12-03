"""Host dashboard at /host: QR code, PIN and connected receivers.

Only reachable from the host machine itself. We also check the Host header so
a web page can't read the PIN through DNS rebinding, and require a custom
header on actions so other sites can't trigger them (that needs CORS, which
we never allow).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from aiohttp import web

from .pairing import Pairing, lan_ip, qr_svg

if TYPE_CHECKING:
    from .server import ScreenLinkServer

LOCAL_ADDRS = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "::1"}
ACTION_HEADER = "X-ScreenLink"


def _is_local(request: web.Request) -> bool:
    try:
        host = request.url.host  # parsed from the Host header
    except ValueError:
        return False
    return request.remote in LOCAL_ADDRS and host in LOCAL_HOSTNAMES


def receiver_url(server: ScreenLinkServer) -> str:
    return f"{server.scheme}://{lan_ip()}:{server.port}/#pin={server.pairing.pin}"


def add_dashboard_routes(app: web.Application, server: ScreenLinkServer) -> None:
    from .server import WEB_DIR

    def guard(handler, action: bool = False):
        async def wrapped(request: web.Request):
            if not _is_local(request):
                raise web.HTTPForbidden(text="The dashboard is only available on the host machine.")
            if action and request.headers.get(ACTION_HEADER) != "1":
                raise web.HTTPForbidden(text="Missing header.")
            return await handler(request)
        return wrapped

    async def page(request: web.Request):
        return web.FileResponse(WEB_DIR / "host.html", headers={"Cache-Control": "no-store"})

    async def state(request: web.Request):
        return web.json_response({
            "url": receiver_url(server),
            "pin": server.pairing.pin,
            "monitors": [m.to_dict() for m in server.source.monitors()],
            "input": bool(server.settings.allow_input and server.controller),
            "canControl": server.controller is not None,
            "clipboard": server.clipboard.name if server.clipboard else None,
            "paused": server.paused,
            "files": {"folder": str(server.files.folder),
                      "received": [r.to_dict() for r in server.files.received]} if server.files else None,
            "https": server.scheme == "https",
            "fingerprint": server.fingerprint,
            "localName": server.advertiser.url if server.advertiser and server.advertiser.active else None,
            "receivers": [s.to_dict() for s in server.sessions.values()],
            "devices": [d.public() for d in server.devices.list()],
        }, headers={"Cache-Control": "no-store"})

    async def qr(request: web.Request):
        return web.Response(body=qr_svg(receiver_url(server)), content_type="image/svg+xml",
                            headers={"Cache-Control": "no-store"})

    async def new_pin(request: web.Request):
        server.pairing = Pairing()
        return web.json_response({"pin": server.pairing.pin})

    async def kick(request: web.Request):
        ok = server.kick(int(request.match_info["sid"]))
        return web.json_response({"ok": ok}, status=200 if ok else 404)

    async def pause(request: web.Request):
        await server.set_paused(request.query.get("on") == "1")
        return web.json_response({"paused": server.paused})

    async def send_file(request: web.Request):
        from .files import CHUNK
        try:
            ok = await server.offer_file(int(request.match_info["sid"]), request.query.get("name", "file"),
                                         request.content.iter_chunked(CHUNK))
        except ValueError as e:
            raise web.HTTPRequestEntityTooLarge(max_size=0, actual_size=0, text=str(e)) from e
        return web.json_response({"ok": ok}, status=200 if ok else 404)

    async def open_downloads(request: web.Request):
        if not server.files:
            raise web.HTTPNotFound()
        from .files import open_folder
        server.files.folder.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(open_folder, server.files.folder)
        return web.json_response({"ok": True})

    async def control(request: web.Request):
        allow = request.query.get("allow") == "1"
        ok = await server.set_control(int(request.match_info["sid"]), allow)
        return web.json_response({"ok": ok}, status=200 if ok else 404)

    async def forget(request: web.Request):
        ok = server.forget_device(request.match_info["did"])
        return web.json_response({"ok": ok}, status=200 if ok else 404)

    async def thumb(request: web.Request):
        data = await asyncio.to_thread(server.thumbnail, int(request.match_info["idx"]))
        if data is None:
            raise web.HTTPNotFound()
        return web.Response(body=data, content_type="image/jpeg", headers={"Cache-Control": "no-store"})

    async def identify(request: web.Request):
        idx = request.query.get("monitor")
        count = await server.identify(int(idx) if idx and idx.isdigit() else None)
        return web.json_response({"receivers": count})

    app.router.add_get("/host", guard(page))
    app.router.add_get("/host/api/thumb/{idx:\\d+}.jpg", guard(thumb))
    app.router.add_post("/host/api/identify", guard(identify, action=True))
    app.router.add_get("/host/api/state", guard(state))
    app.router.add_get("/host/qr.svg", guard(qr))
    app.router.add_post("/host/api/new-pin", guard(new_pin, action=True))
    app.router.add_post("/host/api/kick/{sid:\\d+}", guard(kick, action=True))
    app.router.add_post("/host/api/pause", guard(pause, action=True))
    app.router.add_post("/host/api/send-file/{sid:\\d+}", guard(send_file, action=True))
    app.router.add_post("/host/api/open-downloads", guard(open_downloads, action=True))
    app.router.add_post("/host/api/control/{sid:\\d+}", guard(control, action=True))
    app.router.add_post("/host/api/forget/{did:[0-9a-f]+}", guard(forget, action=True))
