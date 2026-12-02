import numpy as np
import pytest

from screenlink import video

av = pytest.importorskip("av")


def _decode(packets):
    dec = av.CodecContext.create("h264", "r")
    frames = []
    for data, _ in packets:
        frames += dec.decode(av.Packet(data))
    return frames


def test_quality_mapping():
    assert video.crf_for(20) == 40 and video.crf_for(95) == 16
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
