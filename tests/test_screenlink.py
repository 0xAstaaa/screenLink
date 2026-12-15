import asyncio
import io
import json
from contextlib import asynccontextmanager

import numpy as np
from aiohttp import ClientSession, WSMsgType
from aiohttp.test_utils import TestServer
from PIL import Image

from screenlink.capture import Frame, StaticSource, TestPatternSource
from screenlink.clipboard import MemoryClipboard
from screenlink.encoder import FrameEncoder, tiles_to_rects
from screenlink.pairing import Pairing
from screenlink.protocol import (
    FLAG_KEY,
    FLAG_REFINE,
    Rect,
    Update,
    VideoFrame,
    pack,
    pack_video,
    unpack,
    unpack_video,
)
from screenlink.server import ScreenLinkServer, StreamSettings

PIN = "111111"


# ---------------------------------------------------------------- pairing
def test_pin_is_six_digits():
    pin = Pairing().pin
    assert len(pin) == 6 and pin.isdigit()


def test_lockout_after_wrong_pins():
    p = Pairing(pin="123456", max_failures=3)
    for _ in range(3):
        assert not p.check("000000", "1.2.3.4")
    assert not p.check("123456", "1.2.3.4")  # locked even with the right PIN
    assert p.check("123456", "5.6.7.8")      # other clients unaffected


# ---------------------------------------------------------------- protocol / encoder
def test_protocol_roundtrip():
    u = Update(800, 600, FLAG_KEY, 70, [Rect(0, 0, 10, 10, b"abc"), Rect(64, 128, 5, 5, b"defg")])
    back = unpack(pack(u))
    assert back == u


def test_video_frame_roundtrip():
    f = VideoFrame(1920, 1080, True, b"\x00\x00\x00\x01\x67abc")
    packed = pack_video(f)
    assert packed[0] == 2 and unpack_video(packed) == f


def test_tiles_merge_into_rectangles():
    mask = np.zeros((5, 6), bool)
    mask[1, 1:4] = mask[2, 1:4] = True   # 3x2 block -> one rect
    mask[4, 5] = True                    # bottom-right edge tile, clipped to the frame
    assert tiles_to_rects(mask, 64, 350, 300) == [(64, 64, 192, 128), (320, 256, 30, 44)]


def _frame(arr, sig):
    return Frame(arr, "RGB", sig)


def test_encoder_sends_only_changed_region():
    enc = FrameEncoder()
    a = np.zeros((360, 640, 3), np.uint8)
    first = enc.encode(_frame(a, 1), 70, None)
    assert first.is_key and first.rects[0].w == 640

    assert enc.encode(_frame(a, 1), 70, None) is None           # same signature
    assert enc.encode(_frame(a.copy(), 2), 70, None) is None    # same pixels

    b = a.copy()
    b[100:110, 200:230] = 255
    delta = enc.encode(_frame(b, 3), 70, None)
    assert not delta.is_key
    assert [(r.x, r.y, r.w, r.h) for r in delta.rects] == [(192, 64, 64, 64)]
    assert Image.open(io.BytesIO(delta.rects[0].jpeg)).size == (64, 64)

    c = np.full_like(a, 99)  # whole screen changed -> one full frame
    assert enc.encode(_frame(c, 4), 70, None).is_key


def test_encoder_downscales_and_handles_bgrx():
    enc = FrameEncoder()
    bgrx = np.zeros((1080, 1920, 4), np.uint8)
    bgrx[..., 2] = 255  # red in BGRX
    u = enc.encode(Frame(bgrx, "BGRX", 1), 80, 1280)
    assert (u.width, u.height) == (1280, 720)
    r, g, b = Image.open(io.BytesIO(u.rects[0].jpeg)).getpixel((10, 10))
    assert r > 200 and g < 50 and b < 50


# ---------------------------------------------------------------- server
@asynccontextmanager
async def running(source=None, video_spec=None, clipboard=None, controller=None, files=None,
                  audio=None, **settings):
    srv = ScreenLinkServer(source or TestPatternSource(320, 240), Pairing(pin=PIN),
                           StreamSettings(**{"fps": 60, **settings}), controller=controller,
                           video_spec=video_spec, clipboard=clipboard, files=files, audio=audio)
    srv.clip_poll = 0.05
    async with TestServer(srv.build_app()) as ts, ClientSession() as cs:
        srv.port = ts.port
        yield srv, ts, cs


async def _connect(ts, cs, pin=PIN, **auth):
    ws = await cs.ws_connect(ts.make_url("/ws"))
    await ws.send_json({"type": "auth", "pin": pin, **auth})
    return ws, await ws.receive_json(timeout=5)


async def _next_update(ws, ack=True):
    while True:
        msg = await ws.receive(timeout=5)
        if msg.type == WSMsgType.BINARY:
            if ack:
                await ws.send_json({"type": "ack"})
            return unpack(msg.data)
        assert msg.type == WSMsgType.TEXT


def test_stream_after_auth():
    async def go():
        async with running() as (_, ts, cs):
            ws, hello = await _connect(ts, cs, monitor=1)
            assert hello["type"] == "hello" and hello["monitor"]["index"] == 1
            assert hello["hostOs"] in ("windows", "mac", "linux")
            assert len(hello["monitors"]) == 2
            first = await _next_update(ws)
            assert first.is_key and (first.width, first.height) == (320, 240)
            nxt = await _next_update(ws)  # the moving box: a partial update
            assert nxt.area < 320 * 240
    asyncio.run(go())


def test_default_monitor_is_last():
    async def go():
        async with running() as (_, ts, cs):
            _, hello = await _connect(ts, cs)
            assert hello["monitor"]["index"] == 2
    asyncio.run(go())


def test_wrong_pin_rejected():
    async def go():
        async with running() as (_, ts, cs):
            ws, reply = await _connect(ts, cs, pin="999999")
            assert reply == {"type": "error", "message": "Wrong PIN.", "code": "pin"}
            assert (await ws.receive(timeout=5)).type in (WSMsgType.CLOSE, WSMsgType.CLOSED)
    asyncio.run(go())


def test_partial_update_and_refine_when_still():
    async def go():
        src = StaticSource(640, 360)
        async with running(src, quality=50) as (_, ts, cs):
            ws, _ = await _connect(ts, cs)
            assert (await _next_update(ws)).is_key
            src.set_pixels(1, 10, 20, 10, 20, 255)
            delta = await _next_update(ws)
            assert not delta.is_key and delta.quality == 50
            assert [(r.x, r.y, r.w, r.h) for r in delta.rects] == [(0, 0, 64, 64)]
            refine = await _next_update(ws)   # screen is still -> one sharp full frame
            assert refine.flags & FLAG_REFINE and refine.quality == 90
    asyncio.run(go())


def test_settings_change_quality_and_size():
    async def go():
        src = StaticSource(1920, 1080)
        async with running(src, max_width=None) as (_, ts, cs):
            ws, hello = await _connect(ts, cs, settings={"quality": 40, "fps": 30})
            assert hello["settings"] == {"fps": 30, "quality": 40, "maxWidth": 0, "codec": "auto"}
            first = await _next_update(ws)
            assert first.quality == 40 and first.width == 1920
            await ws.send_json({"type": "settings", "quality": 60, "fps": 30, "maxWidth": 960})
            u = await _next_update(ws)
            while u.width != 960:
                u = await _next_update(ws)
            assert u.is_key and u.height == 540
    asyncio.run(go())


def test_switch_monitor_without_reconnect():
    async def go():
        async with running(StaticSource(320, 200, count=2)) as (_, ts, cs):
            ws, hello = await _connect(ts, cs, monitor=1)
            await _next_update(ws)
            await ws.send_json({"type": "monitor", "index": 2})
            msg = await _next_json(ws, "monitor")
            assert msg["monitor"]["index"] == 2
            assert (await _next_update(ws)).is_key
    asyncio.run(go())


def test_ping_pong():
    async def go():
        async with running(StaticSource()) as (_, ts, cs):
            ws, _ = await _connect(ts, cs)
            await ws.send_json({"type": "ping", "t": 12.5})
            assert (await _next_json(ws, "pong"))["t"] == 12.5
    asyncio.run(go())


def test_flow_control_limits_unacked_updates():
    async def go():
        async with running() as (_, ts, cs):
            ws, _ = await _connect(ts, cs)
            got = 0
            try:
                while True:
                    msg = await ws.receive(timeout=0.5)
                    got += msg.type == WSMsgType.BINARY
            except asyncio.TimeoutError:
                pass
            assert got == 2  # never more than 2 in flight without acks
    asyncio.run(go())


# ---------------------------------------------------------------- dashboard
def test_dashboard_local_only_and_actions_need_header():
    async def go():
        async with running(StaticSource()) as (srv, ts, cs):
            r = await cs.get(ts.make_url("/host/api/state"))
            assert r.status == 200
            st = await r.json()
            assert st["pin"] == PIN and st["url"].endswith(f"#pin={PIN}")

            # DNS-rebinding style request: right IP, foreign Host header
            r = await cs.get(ts.make_url("/host/api/state"), headers={"Host": "evil.example"})
            assert r.status == 403

            assert (await cs.post(ts.make_url("/host/api/new-pin"))).status == 403
            r = await cs.post(ts.make_url("/host/api/new-pin"), headers={"X-ScreenLink": "1"})
            assert r.status == 200 and srv.pairing.pin != PIN

            r = await cs.get(ts.make_url("/host/qr.svg"))
            assert r.status == 200 and (await r.text()).startswith("<svg")
    asyncio.run(go())


def test_dashboard_lists_and_kicks_receivers():
    async def go():
        async with running(StaticSource()) as (srv, ts, cs):
            ws, _ = await _connect(ts, cs, device="Firefox on Linux")
            await _next_update(ws)
            st = await (await cs.get(ts.make_url("/host/api/state"))).json()
            assert [r["device"] for r in st["receivers"]] == ["Firefox on Linux"]
            sid = st["receivers"][0]["id"]
            r = await cs.post(ts.make_url(f"/host/api/kick/{sid}"), headers={"X-ScreenLink": "1"})
            assert r.status == 200
            while True:
                msg = await ws.receive(timeout=5)
                if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING):
                    break
    asyncio.run(go())


def test_identify_and_thumbnails():
    async def go():
        async with running(StaticSource(320, 200, count=2)) as (_, ts, cs):
            ws, _ = await _connect(ts, cs, monitor=2)
            await _next_update(ws)
            r = await cs.post(ts.make_url("/host/api/identify?monitor=2"), headers={"X-ScreenLink": "1"})
            assert (await r.json()) == {"receivers": 1}
            assert (await _next_json(ws, "identify"))["monitor"] == 2

            r = await cs.get(ts.make_url("/host/api/thumb/1.jpg"))
            assert r.status == 200 and r.content_type == "image/jpeg"
            assert Image.open(io.BytesIO(await r.read())).size[0] <= 360
            assert (await cs.get(ts.make_url("/host/api/thumb/9.jpg"))).status == 404
            r = await cs.get(ts.make_url("/host/api/thumb/1.jpg"), headers={"Host": "evil.example"})
            assert r.status == 403
    asyncio.run(go())


# ---------------------------------------------------------------- https / discovery
def test_certificate_created_once_and_reused(tmp_path):
    import os
    import ssl

    from screenlink.tls import ensure_certificate, server_context

    cert, key, fp = ensure_certificate(tmp_path, hostname="mybox")
    assert cert.exists() and key.exists()
    assert len(fp.split(":")) == 32
    if os.name == "posix":
        assert key.stat().st_mode & 0o777 == 0o600
    assert ensure_certificate(tmp_path, hostname="mybox")[2] == fp  # reused, same fingerprint
    assert isinstance(server_context(cert, key), ssl.SSLContext)


def test_stream_over_https(tmp_path):
    from aiohttp import web

    from screenlink.tls import ensure_certificate, server_context

    async def go():
        cert, key, _ = ensure_certificate(tmp_path)
        srv = ScreenLinkServer(StaticSource(), Pairing(pin=PIN), StreamSettings())
        runner = web.AppRunner(srv.build_app())
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=server_context(cert, key))
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with ClientSession() as cs:
                async with cs.ws_connect(f"wss://127.0.0.1:{port}/ws", ssl=False) as ws:
                    await ws.send_json({"type": "auth", "pin": PIN})
                    assert (await ws.receive_json(timeout=5))["type"] == "hello"
                    assert (await _next_update(ws)).is_key
        finally:
            await runner.cleanup()
    asyncio.run(go())


def test_mdns_service_info():
    from screenlink.discovery import Advertiser, build_service_info

    info = build_service_info("desk", "192.168.1.20", 8765, https=True)
    assert info.server == "desk.local."
    assert info.port == 8765
    assert info.parsed_addresses() == ["192.168.1.20"]
    assert info.properties[b"scheme"] == b"https"
    assert Advertiser("desk", "192.168.1.20", 8765, False).url == "http://desk.local:8765"
    # no LAN address -> nothing to announce, and no error
    assert asyncio.run(Advertiser("desk", "127.0.0.1", 8765, False).start()) is False


# ---------------------------------------------------------------- clipboard
async def _next_json(ws, type_, forbid=()):
    while True:
        msg = await ws.receive(timeout=5)
        if msg.type == WSMsgType.TEXT:
            data = msg.json()
            assert data["type"] not in forbid, data
            if data["type"] == type_:
                return data
        elif msg.type == WSMsgType.BINARY:
            await ws.send_json({"type": "ack"})
        else:
            raise AssertionError(f"socket closed: {msg}")


def test_clipboard_sync_both_ways():
    async def go():
        clip = MemoryClipboard("already there")
        async with running(StaticSource(), clipboard=clip) as (_, ts, cs):
            a, hello = await _connect(ts, cs)
            b, _ = await _connect(ts, cs)
            assert hello["clipboard"] is True

            clip.text = "copied on the host"          # host -> every receiver
            assert (await _next_json(a, "clipboard"))["text"] == "copied on the host"
            assert (await _next_json(b, "clipboard"))["text"] == "copied on the host"

            await a.send_json({"type": "clipboard", "text": "from receiver A"})
            assert (await _next_json(b, "clipboard"))["text"] == "from receiver A"
            assert clip.text == "from receiver A"
            # A is not sent its own text back
            await a.send_json({"type": "ping", "t": 1})
            assert (await _next_json(a, "pong", forbid=("clipboard",)))["t"] == 1
    asyncio.run(go())


def test_clipboard_off_by_default():
    async def go():
        async with running(StaticSource()) as (_, ts, cs):
            ws, hello = await _connect(ts, cs)
            assert hello["clipboard"] is False
            await ws.send_json({"type": "clipboard", "text": "ignored"})
            await ws.send_json({"type": "ping", "t": 2})
            assert (await _next_json(ws, "pong"))["t"] == 2
    asyncio.run(go())


def test_real_clipboard_round_trip():
    import pytest

    from screenlink.clipboard import detect
    clip = detect()
    if clip is None:
        pytest.skip("no clipboard on this machine")
    try:
        before = clip.get()
        clip.set("ScreenLink ✓ test")
    except OSError as e:
        pytest.skip(f"clipboard not usable here: {e}")
    try:
        assert clip.get() == "ScreenLink ✓ test"
    finally:
        if before:
            clip.set(before)


# ---------------------------------------------------------------- audio
def test_audio_packet_roundtrip():
    from screenlink.protocol import AUDIO_OPUS, AudioPacket, pack_audio, unpack_audio
    p = AudioPacket(AUDIO_OPUS, 2, 960, 7, b"opus!")
    assert unpack_audio(pack_audio(p)) == p


def test_audio_streams_opus_and_pcm_to_listeners():
    import numpy as np

    from screenlink.audio import AudioHub, ToneSource
    from screenlink.protocol import AUDIO_OPUS, AUDIO_PCM, KIND_AUDIO, unpack_audio

    async def next_audio(ws):
        while True:
            msg = await ws.receive(timeout=5)
            if msg.type == WSMsgType.BINARY and msg.data[0] == KIND_AUDIO:
                return unpack_audio(msg.data)
            if msg.type == WSMsgType.BINARY:
                await ws.send_json({"type": "ack"})

    async def go():
        hub = AudioHub(ToneSource)
        async with running(StaticSource(), audio=hub) as (srv, ts, cs):
            a, hello = await _connect(ts, cs)
            b, _ = await _connect(ts, cs)
            assert hello["audio"] == ["opus", "pcm"]
            await a.send_json({"type": "audio", "on": True, "codec": "opus"})
            await b.send_json({"type": "audio", "on": True, "codec": "pcm"})
            pa = await next_audio(a)
            pb = await next_audio(b)
            assert pa.codec == AUDIO_OPUS and pa.channels == 2 and 0 < len(pa.data) < 1500
            assert pb.codec == AUDIO_PCM and len(pb.data) == 960 * 2 * 2
            assert np.frombuffer(pb.data, "<i2").dtype == np.int16

            await a.send_json({"type": "audio", "on": False})
            await b.close()
            for _ in range(50):
                if hub._stop.is_set():
                    break
                await asyncio.sleep(0.02)
            assert hub._stop.is_set()                     # nobody listening: capture stops
    asyncio.run(go())


def test_audio_capture_error_reaches_receiver():
    from screenlink.audio import AudioHub, AudioSource

    class BrokenSource(AudioSource):
        def open(self):
            raise RuntimeError("no loopback device")

    async def go():
        hub = AudioHub(BrokenSource)
        async with running(StaticSource(), audio=hub) as (srv, ts, cs):
            ws, _ = await _connect(ts, cs)
            await ws.send_json({"type": "audio", "on": True, "codec": "pcm"})
            while True:
                msg = await ws.receive(timeout=5)
                if msg.type == WSMsgType.BINARY:
                    await ws.send_json({"type": "ack"})
                    continue
                ev = json.loads(msg.data)
                if ev.get("type") == "audio-error":
                    break
            assert ev["message"] == "no loopback device"
            session = next(iter(srv.sessions.values()))
            assert session.audio_task is None and not hub._subs   # stopped listening
    asyncio.run(go())


def test_audio_off_by_default():
    async def go():
        async with running(StaticSource()) as (_, ts, cs):
            _, hello = await _connect(ts, cs)
            assert hello["audio"] == []
    asyncio.run(go())


# ---------------------------------------------------------------- pause and events
def test_pause_stops_updates_and_resumes_with_keyframe():
    async def go():
        src = StaticSource()
        async with running(src) as (srv, ts, cs):
            events = []
            srv.listeners.append(lambda ev, s: events.append((ev, s.device)))
            ws, hello = await _connect(ts, cs, device="Tab")
            assert hello["paused"] is False and events == [("connected", "Tab")]
            await _next_update(ws)

            hdr = {"X-ScreenLink": "1"}
            await cs.post(ts.make_url("/host/api/pause?on=1"), headers=hdr)
            assert (await _next_json(ws, "paused"))["paused"] is True
            src.set_pixels(1, 0, 50, 0, 50, 200)
            await asyncio.sleep(0.3)
            while True:  # only already-queued messages may arrive; no new picture
                try:
                    msg = await ws.receive(timeout=0.3)
                except asyncio.TimeoutError:
                    break
                assert msg.type != WSMsgType.BINARY or srv.paused is False

            await cs.post(ts.make_url("/host/api/pause?on=0"), headers=hdr)
            assert (await _next_json(ws, "paused"))["paused"] is False
            upd = await _next_update(ws)
            assert upd.flags & FLAG_KEY
            await ws.close()
            await asyncio.sleep(0.1)
            assert events[-1] == ("disconnected", "Tab")
    asyncio.run(go())


# ---------------------------------------------------------------- file transfer
def test_safe_names():
    from screenlink.files import safe_name
    assert safe_name("../../etc/passwd") == "passwd"
    assert safe_name("C:\\Windows\\evil.exe") == "evil.exe"
    assert safe_name('a<b>:"c|?*.txt') == "a_b___c___.txt"
    assert safe_name("CON.txt") == "file_CON.txt"
    assert safe_name("...") == "file"
    assert len(safe_name("x" * 500 + ".pdf")) <= 180 and safe_name("x" * 500 + ".pdf").endswith(".pdf")


def test_unique_path(tmp_path):
    from screenlink.files import unique_path
    (tmp_path / "a.txt").write_text("1")
    (tmp_path / "a (2).txt").write_text("2")
    assert unique_path(tmp_path, "a.txt").name == "a (3).txt"
    assert unique_path(tmp_path, "b").name == "b"


def test_file_transfer_both_ways(tmp_path):
    from screenlink.files import FileStore

    async def go():
        store = FileStore(tmp_path / "in")
        async with running(StaticSource(), files=store) as (_, ts, cs):
            ws, hello = await _connect(ts, cs, device="Safari on iOS")
            assert hello["files"] is True
            key = hello["key"]

            # receiver -> host
            r = await cs.post(ts.make_url("/api/upload?name=../notes.txt"), data=b"hello host")
            assert r.status == 403                                  # no key
            for _ in range(2):
                r = await cs.post(ts.make_url("/api/upload?name=../notes.txt"), data=b"hello host",
                                  headers={"X-ScreenLink-Key": key})
                assert r.status == 200
            assert sorted(p.name for p in (tmp_path / "in").iterdir()) == ["notes (2).txt", "notes.txt"]
            assert (tmp_path / "in" / "notes.txt").read_bytes() == b"hello host"
            st = await (await cs.get(ts.make_url("/host/api/state"))).json()
            assert st["files"]["received"][0]["device"] == "Safari on iOS"

            # host -> receiver
            sid = st["receivers"][0]["id"]
            payload = bytes(range(256)) * 1000
            r = await cs.post(ts.make_url(f"/host/api/send-file/{sid}?name=photo é.jpg"), data=payload,
                              headers={"X-ScreenLink": "1"})
            assert r.status == 200
            offer = await _next_json(ws, "file")
            assert offer["name"] == "photo é.jpg" and offer["size"] == len(payload)
            assert (await cs.get(ts.make_url(f"/api/files/{offer['id']}?key=wrong"))).status == 404
            r = await cs.get(ts.make_url(f"/api/files/{offer['id']}?key={key}"))
            assert r.status == 200 and await r.read() == payload
            assert "attachment" in r.headers["Content-Disposition"]
    asyncio.run(go())


def test_files_off_by_default():
    async def go():
        async with running(StaticSource()) as (_, ts, cs):
            _, hello = await _connect(ts, cs)
            assert hello["files"] is False and "key" not in hello
            assert (await cs.post(ts.make_url("/api/upload?name=x"), data=b"x")).status in (404, 405)
    asyncio.run(go())


# ---------------------------------------------------------------- per-device control
class FakeController:
    def __init__(self):
        self.events = []

    def cursor_position(self):
        return (10, 10)

    def handle(self, monitor, ev):
        self.events.append(ev["kind"])


def test_control_is_granted_and_revoked_per_device():
    async def go():
        ctl = FakeController()
        async with running(StaticSource(), controller=ctl) as (srv, ts, cs):
            a, hello = await _connect(ts, cs, device="A")
            b, _ = await _connect(ts, cs, device="B")
            assert hello["input"] is False and hello["canControl"] is True

            await a.send_json({"type": "input", "kind": "move", "x": .5, "y": .5})
            await a.send_json({"type": "request-control"})
            await a.send_json({"type": "ping", "t": 0})
            await _next_json(a, "pong")
            assert ctl.events == []                      # not allowed yet
            st = await (await cs.get(ts.make_url("/host/api/state"))).json()
            row = next(r for r in st["receivers"] if r["device"] == "A")
            assert row["controlRequested"] and not row["control"]

            hdr = {"X-ScreenLink": "1"}
            r = await cs.post(ts.make_url(f"/host/api/control/{row['id']}?allow=1"), headers=hdr)
            assert r.status == 200
            assert (await _next_json(a, "control"))["allowed"] is True
            await a.send_json({"type": "input", "kind": "move", "x": .5, "y": .5})
            await b.send_json({"type": "input", "kind": "down", "button": 0, "x": .5, "y": .5})
            for ws in (a, b):
                await ws.send_json({"type": "ping", "t": 1})
                await _next_json(ws, "pong")
            assert ctl.events == ["move"]                # only A, not B

            await cs.post(ts.make_url(f"/host/api/control/{row['id']}?allow=0"), headers=hdr)
            assert (await _next_json(a, "control"))["allowed"] is False
            await a.send_json({"type": "input", "kind": "up", "button": 0, "x": .5, "y": .5})
            await a.send_json({"type": "ping", "t": 2})
            await _next_json(a, "pong")
            assert ctl.events == ["move"]
    asyncio.run(go())


def test_allow_input_gives_new_receivers_control():
    async def go():
        async with running(StaticSource(), controller=FakeController(), allow_input=True) as (_, ts, cs):
            _, hello = await _connect(ts, cs)
            assert hello["input"] is True
    asyncio.run(go())


# ---------------------------------------------------------------- trusted devices
def test_device_store_persists_hashes_only(tmp_path):
    from screenlink.devices import TrustedDevices
    path = tmp_path / "devices.json"
    store = TrustedDevices(path)
    dev, token = store.issue("Chrome on Linux")
    assert token not in path.read_text()            # only the hash is on disk
    again = TrustedDevices(path)
    assert again.check(token).id == dev.id
    assert again.check("wrong") is None
    assert again.forget(dev.id) and again.check(token) is None
    assert TrustedDevices(path).list() == []


def test_trusted_device_reconnects_without_pin():
    async def go():
        async with running(StaticSource()) as (srv, ts, cs):
            ws, hello = await _connect(ts, cs, remember=True, device="Edge on Windows")
            token = hello["token"]
            assert hello["trusted"] is True
            await ws.close()

            srv.pairing = Pairing()                     # a new PIN doesn't matter to trusted devices
            ws, hello = await _connect(ts, cs, pin="", token=token)
            assert hello["type"] == "hello" and hello["trusted"] and "token" not in hello
            st = await (await cs.get(ts.make_url("/host/api/state"))).json()
            dev_id = st["devices"][0]["id"]
            assert st["devices"][0]["name"] == "Edge on Windows"
            assert st["receivers"][0]["trusted"] is True

            r = await cs.post(ts.make_url(f"/host/api/forget/{dev_id}"), headers={"X-ScreenLink": "1"})
            assert r.status == 200
            while (await ws.receive(timeout=5)).type not in (WSMsgType.CLOSE, WSMsgType.CLOSED,
                                                             WSMsgType.CLOSING):
                pass
            ws, reply = await _connect(ts, cs, pin="", token=token)
            assert reply["type"] == "error" and reply["code"] == "untrusted"
    asyncio.run(go())


def test_pin_login_without_remember_gets_no_token():
    async def go():
        async with running(StaticSource()) as (_, ts, cs):
            _, hello = await _connect(ts, cs)
            assert hello["trusted"] is False and "token" not in hello
    asyncio.run(go())
