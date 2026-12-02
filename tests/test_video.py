import asyncio

import numpy as np
import pytest
from aiohttp import WSMsgType

from screenlink import video
from screenlink.capture import StaticSource
from screenlink.protocol import KIND_H264, unpack, unpack_video

from .test_screenlink import _connect, _next_json, running

av = pytest.importorskip("av")


def _decode(packets):
    dec = av.CodecContext.create("h264", "r")
    frames = []
    for data, _ in packets:
        frames += dec.decode(av.Packet(data))
    return frames


def test_quality_mapping():
    assert video.crf_for(20) == 40 and video.crf_for(95) == 18 and video.crf_for(75) == 24
    assert video.crf_for(75) < video.crf_for(50)
    assert video.bitrate_for(1920, 1080, 60, 95) > video.bitrate_for(1920, 1080, 60, 40)


def test_pick_encoder_finds_a_working_one():
    spec = video.pick_encoder()
    assert spec is not None and spec.key in video.SPECS
    assert video.pick_encoder("x264").codec == "libx264"
    # an encoder that can't run here falls back to one that can
    assert video.pick_encoder("videotoolbox" if spec.key != "videotoolbox" else "nvenc") is not None


def test_encode_decode_roundtrip_with_forced_keyframes():
    enc = video.H264Encoder(video.SPECS["x264"], 641, 361, 30, 75)   # odd sizes get rounded down
    assert (enc.width, enc.height) == (640, 360)
    a = np.zeros((361, 641, 4), np.uint8)
    b = a.copy()
    b[100:120, 100:300] = 255

    first = enc.encode(a, "BGRX")
    delta = enc.encode(b, "BGRX")
    key = enc.encode(b, "BGRX", force_key=True)
    assert first[0][1] and not delta[0][1] and key[0][1]
    assert len(delta[0][0]) < len(first[0][0])

    frames = _decode(first + delta + key)
    assert [(f.width, f.height) for f in frames] == [(640, 360)] * 3
    # the white bar made it through
    assert frames[1].to_ndarray(format="gray")[110, 200] > 200


# ---------------------------------------------------------------- server streaming H.264
X264 = video.SPECS["x264"]


async def _next_binary(ws):
    while True:
        msg = await ws.receive(timeout=5)
        if msg.type == WSMsgType.BINARY:
            await ws.send_json({"type": "ack"})
            return msg.data


def test_receiver_with_h264_gets_decodable_video():
    async def go():
        src = StaticSource(640, 360)
        async with running(src, video_spec=X264) as (srv, ts, cs):
            ws, hello = await _connect(ts, cs, codecs=["h264", "jpeg"])
            assert hello["codec"] == "h264" and hello["encoder"] == "x264 (software)"
            first = unpack_video(await _next_binary(ws))
            assert first.key and (first.width, first.height) == (640, 360)
            src.set_pixels(1, 100, 120, 100, 300, 255)
            delta = unpack_video(await _next_binary(ws))
            assert not delta.key and len(delta.data) < len(first.data)
            frames = _decode([(first.data, True), (delta.data, False)])
            assert frames[1].to_ndarray(format="gray")[110, 200] > 200
            # dashboard shows the codec
            st = await (await cs.get(ts.make_url("/host/api/state"))).json()
            assert st["receivers"][0]["codec"] == "H.264 · x264 (software)"
    asyncio.run(go())


def test_receiver_without_h264_gets_jpeg():
    async def go():
        async with running(StaticSource(), video_spec=X264) as (_, ts, cs):
            ws, hello = await _connect(ts, cs, codecs=["jpeg"])
            assert hello["codec"] == "jpeg" and hello["h264Available"] is True
            assert (await _next_binary(ws))[0] == 1
    asyncio.run(go())


def test_host_without_encoder_or_forced_jpeg():
    async def go():
        async with running(StaticSource()) as (_, ts, cs):
            _, hello = await _connect(ts, cs, codecs=["h264", "jpeg"])
            assert hello["codec"] == "jpeg" and hello["h264Available"] is False
        async with running(StaticSource(), video_spec=X264, codec="jpeg") as (_, ts, cs):
            _, hello = await _connect(ts, cs, codecs=["h264", "jpeg"])
            assert hello["codec"] == "jpeg"
    asyncio.run(go())


def test_switch_codec_and_request_keyframe():
    async def go():
        src = StaticSource(640, 360)
        async with running(src, video_spec=X264) as (_, ts, cs):
            ws, _ = await _connect(ts, cs, codecs=["h264", "jpeg"])
            assert unpack_video(await _next_binary(ws)).key
            await ws.send_json({"type": "keyframe"})
            assert unpack_video(await _next_binary(ws)).key

            await ws.send_json({"type": "settings", "codec": "jpeg"})
            msg = await _next_json(ws, "codec")
            assert msg["codec"] == "jpeg"
            data = await _next_binary(ws)
            while data[0] == KIND_H264:      # a video frame may already be in flight
                data = await _next_binary(ws)
            assert unpack(data).is_key

            await ws.send_json({"type": "settings", "codec": "auto"})
            assert (await _next_json(ws, "codec"))["codec"] == "h264"
            data = await _next_binary(ws)
            while data[0] != KIND_H264:
                data = await _next_binary(ws)
            assert unpack_video(data).key
    asyncio.run(go())
