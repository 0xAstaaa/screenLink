import asyncio

import pytest
from aiohttp import ClientSession, WSMsgType
from aiohttp.test_utils import TestServer

from screenlink.capture import StaticSource
from screenlink.pairing import Pairing
from screenlink.server import ScreenLinkServer, StreamSettings

aiortc = pytest.importorskip("aiortc")


async def _json(ws, kind):
    while True:
        msg = await ws.receive(timeout=10)
        if msg.type == WSMsgType.BINARY:
            await ws.send_json({"type": "ack"})
        elif msg.type == WSMsgType.TEXT and msg.json()["type"] == kind:
            return msg.json()
        elif msg.type != WSMsgType.TEXT:
            raise AssertionError(msg)


def test_video_over_webrtc_then_back_to_websocket():
    from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

    async def go():
        src = StaticSource(320, 200)
        src.set_pixels(1, 0, 100, 0, 160, 230)  # a bright block, top-left
        srv = ScreenLinkServer(src, Pairing(pin="1"), StreamSettings(fps=30), webrtc=True)
        async with TestServer(srv.build_app()) as ts, ClientSession() as cs:
            ws = await cs.ws_connect(ts.make_url("/ws"))
            await ws.send_json({"type": "auth", "pin": "1"})
            hello = await ws.receive_json(timeout=5)
            assert hello["webrtc"] is True

            pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
            pc.addTransceiver("video", direction="recvonly")
            got_track = asyncio.get_running_loop().create_future()
            pc.on("track", lambda t: got_track.done() or got_track.set_result(t))
            await pc.setLocalDescription(await pc.createOffer())
            await ws.send_json({"type": "rtc-offer", "sdp": pc.localDescription.sdp})
            answer = await _json(ws, "rtc-answer")
            await pc.setRemoteDescription(RTCSessionDescription(answer["sdp"], "answer"))

            track = await asyncio.wait_for(got_track, 10)
            frame = await asyncio.wait_for(track.recv(), 15)
            img = frame.to_ndarray(format="rgb24")
            assert img.shape[:2] == (200, 320)
            assert img[50, 80].mean() > 180 and img[150, 280].mean() < 90  # the picture is right

            for _ in range(50):
                if srv.sessions and next(iter(srv.sessions.values())).pc.connectionState == "connected":
                    break
                await asyncio.sleep(0.1)
            await ws.send_json({"type": "transport", "value": "webrtc"})
            await asyncio.sleep(0.3)
            sess = next(iter(srv.sessions.values()))
            assert sess.transport == "webrtc"
            st = await (await cs.get(ts.make_url("/host/api/state"))).json()
            assert st["receivers"][0]["codec"] == "WebRTC (UDP)"

            # no picture on the WebSocket while WebRTC carries it
            while True:
                try:
                    msg = await ws.receive(timeout=0.4)
                except asyncio.TimeoutError:
                    break
                if msg.type == WSMsgType.BINARY:
                    await ws.send_json({"type": "ack"})
            src.set_pixels(1, 150, 200, 200, 320, 255)
            with pytest.raises(asyncio.TimeoutError):
                while True:
                    msg = await ws.receive(timeout=0.5)
                    assert msg.type != WSMsgType.BINARY

            await ws.send_json({"type": "transport", "value": "ws"})  # fall back
            while (msg := await ws.receive(timeout=5)).type != WSMsgType.BINARY:
                pass
            assert sess.transport == "ws" and sess.pc is None
            await pc.close()
            await ws.close()
    asyncio.run(go())


def test_offer_ignored_when_webrtc_off():
    async def go():
        srv = ScreenLinkServer(StaticSource(), Pairing(pin="1"), StreamSettings())
        async with TestServer(srv.build_app()) as ts, ClientSession() as cs:
            ws = await cs.ws_connect(ts.make_url("/ws"))
            await ws.send_json({"type": "auth", "pin": "1"})
            assert (await ws.receive_json(timeout=5))["webrtc"] is False
            await ws.send_json({"type": "rtc-offer", "sdp": "x"})
            await ws.send_json({"type": "ping", "t": 3})
            assert (await _json(ws, "pong"))["t"] == 3
    asyncio.run(go())
