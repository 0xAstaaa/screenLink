import asyncio
import io

from aiohttp import ClientSession, WSMsgType
from aiohttp.test_utils import TestServer
from PIL import Image

from screenlink.capture import TestPatternSource, encode_jpeg
from screenlink.pairing import Pairing
from screenlink.server import ScreenLinkServer, StreamSettings


def test_pin_is_six_digits():
    assert len(Pairing().pin) == 6 and Pairing().pin.isdigit()


def test_lockout_after_wrong_pins():
    p = Pairing(pin="123456", max_failures=3)
    for _ in range(3):
        assert not p.check("000000", "1.2.3.4")
    assert not p.check("123456", "1.2.3.4")  # locked even with the right PIN
    assert p.check("123456", "5.6.7.8")      # other clients unaffected


def test_encode_downscales():
    jpeg, w, h = encode_jpeg(Image.new("RGB", (3840, 2160)), 70, 1920)
    assert (w, h) == (1920, 1080)
    assert Image.open(io.BytesIO(jpeg)).size == (1920, 1080)


async def _session(pin, monitor=None, frames=3):
    srv = ScreenLinkServer(TestPatternSource(320, 240), Pairing(pin="111111"), StreamSettings(fps=60))
    async with TestServer(srv.build_app()) as ts, ClientSession() as cs:
        async with cs.ws_connect(ts.make_url("/ws")) as ws:
            await ws.send_json({"type": "auth", "pin": pin, "monitor": monitor})
            hello = await ws.receive_json(timeout=5)
            if hello["type"] != "hello":
                return hello, []
            got = []
            while len(got) < frames:
                msg = await ws.receive(timeout=5)
                if msg.type == WSMsgType.BINARY:
                    got.append(Image.open(io.BytesIO(msg.data)).size)
                    await ws.send_json({"type": "ack"})
            return hello, got


def test_stream_frames_after_auth():
    hello, frames = asyncio.run(_session("111111", monitor=1))
    assert hello["monitor"]["index"] == 1
    assert len(hello["monitors"]) == 2
    assert frames == [(320, 240)] * 3


def test_default_monitor_is_last():
    hello, _ = asyncio.run(_session("111111", frames=1))
    assert hello["monitor"]["index"] == 2


def test_wrong_pin_rejected():
    reply, frames = asyncio.run(_session("999999"))
    assert reply == {"type": "error", "message": "Wrong PIN."}
    assert frames == []
