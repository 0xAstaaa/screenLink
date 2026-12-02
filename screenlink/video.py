"""H.264 video encoding with PyAV (FFmpeg), using a hardware encoder when one works.

Compared with JPEG tiles, H.264 only sends what changed between frames at the
level of 16x16 blocks *and* compresses motion, so scrolling, dragging windows
and video playback need far less bandwidth. The receiver decodes it with the
browser's WebCodecs API.
"""

from __future__ import annotations

import logging
import sys
import time
from dataclasses import dataclass, field
from fractions import Fraction

import numpy as np

log = logging.getLogger(__name__)

try:
    import av
    import av.logging
    from av.video.frame import PictureType
except ImportError:  # PyAV not installed: JPEG tiles only
    av = None

# Codec string the receiver configures its decoder with: Constrained Baseline,
# level 5.1 (covers up to 4K). Baseline has no B-frames, so every frame we send
# can be shown as soon as it's decoded.
WEB_CODEC = "avc1.42E033"


@dataclass(frozen=True)
class EncoderSpec:
    key: str            # short name used on the command line
    codec: str          # FFmpeg encoder name
    label: str          # shown to the user
    pix_fmt: str = "yuv420p"
    options: dict = field(default_factory=dict)
    hardware: bool = True


SPECS = {
    "nvenc": EncoderSpec("nvenc", "h264_nvenc", "NVIDIA NVENC", options={
        "preset": "p1", "tune": "ull", "zerolatency": "1", "rc": "vbr", "profile": "baseline",
        "forced-idr": "1"}),
    "qsv": EncoderSpec("qsv", "h264_qsv", "Intel Quick Sync", pix_fmt="nv12", options={
        "preset": "veryfast", "low_power": "1", "profile": "baseline", "forced_idr": "1"}),
    "amf": EncoderSpec("amf", "h264_amf", "AMD AMF", pix_fmt="nv12", options={
        "usage": "ultralowlatency", "quality": "speed", "profile": "constrained_baseline"}),
    "videotoolbox": EncoderSpec("videotoolbox", "h264_videotoolbox", "Apple VideoToolbox", pix_fmt="nv12",
                                options={"realtime": "1", "profile": "baseline", "allow_sw": "0"}),
    # "veryfast" compresses scrolling text ~2.5x better than "ultrafast" for about the same
    # time per frame (measured on a 1080p desktop), so it's the better trade-off here.
    "x264": EncoderSpec("x264", "libx264", "x264 (software)", hardware=False, options={
        "preset": "veryfast", "tune": "zerolatency", "profile": "baseline", "forced-idr": "1"}),
}


def available() -> bool:
    return av is not None


def _auto_order() -> list[str]:
    if sys.platform == "win32":
        return ["nvenc", "qsv", "amf", "x264"]
    if sys.platform == "darwin":
        return ["videotoolbox", "x264"]
    return ["nvenc", "x264"]


def crf_for(quality: int) -> int:
    """Map our 20-95 quality scale onto x264's CRF (lower = better): 75 -> 24, 95 -> 18."""
    q = max(20, min(95, quality))
    return round(40 - (q - 20) * 22 / 75)


def bitrate_for(width: int, height: int, fps: int, quality: int) -> int:
    """Target bitrate for hardware encoders, which don't all support CRF."""
    q = max(20, min(95, quality))
    bits_per_pixel = 0.02 + (q - 20) / 75 * 0.1
    return int(min(40_000_000, max(1_000_000, width * height * fps * bits_per_pixel)))


class H264Encoder:
    """One encoder per receiver. Recreate it when the size or settings change."""

    def __init__(self, spec: EncoderSpec, width: int, height: int, fps: int, quality: int):
        if av is None:
            raise RuntimeError("PyAV is not installed")
        self.spec = spec
        self.width, self.height = width - width % 2, height - height % 2  # 4:2:0 needs even sizes
        ctx = av.CodecContext.create(spec.codec, "w")
        ctx.width, ctx.height = self.width, self.height
        ctx.pix_fmt = spec.pix_fmt
        ctx.time_base = Fraction(1, 1000)
        ctx.framerate = Fraction(max(1, fps), 1)
        ctx.gop_size = max(1, fps) * 10     # periodic keyframe every ~10 s; we also force them on demand
        ctx.max_b_frames = 0
        options = dict(spec.options)
        if spec.hardware:
            ctx.bit_rate = bitrate_for(self.width, self.height, fps, quality)
        else:
            options["crf"] = str(crf_for(quality))
        ctx.options = options
        ctx.open()
        self.ctx = ctx
        self._t0 = time.monotonic()
        self._last_pts = -1

    def encode(self, pixels: np.ndarray, mode: str, force_key: bool = False) -> list[tuple[bytes, bool]]:
        """Encode one frame; returns [(annex_b_bytes, is_keyframe), ...]."""
        fmt = "bgra" if mode == "BGRX" else "rgb24"
        frame = av.VideoFrame.from_ndarray(np.ascontiguousarray(pixels), format=fmt)
        frame = frame.reformat(width=self.width, height=self.height, format=self.spec.pix_fmt)
        pts = int((time.monotonic() - self._t0) * 1000)
        self._last_pts = pts = max(pts, self._last_pts + 1)
        frame.pts = pts
        if force_key:
            frame.pict_type = PictureType.I
        return [(bytes(p), bool(p.is_keyframe)) for p in self.ctx.encode(frame)]

    def close(self) -> None:
        # PyAV frees the encoder when the context is garbage-collected
        self.ctx = None


def _probe(spec: EncoderSpec) -> bool:
    """Can this encoder actually run here? (NVENC needs an NVIDIA GPU, and so on.)"""
    try:
        av.codec.Codec(spec.codec, "w")
    except Exception:
        return False
    previous = av.logging.get_level()
    av.logging.set_level(av.logging.PANIC)  # failed hardware probes are noisy
    try:
        enc = H264Encoder(spec, 256, 144, 30, 70)
        out = enc.encode(np.zeros((144, 256, 3), np.uint8), "RGB", force_key=True)
        out += enc.encode(np.zeros((144, 256, 3), np.uint8), "RGB")
        return any(data for data, _ in out)
    except Exception as exc:
        log.debug("encoder %s unavailable: %s", spec.codec, exc)
        return False
    finally:
        av.logging.set_level(previous)


def pick_encoder(preference: str = "auto") -> EncoderSpec | None:
    """Return the first working encoder, or None if H.264 isn't possible here."""
    if av is None:
        return None
    order = _auto_order() if preference == "auto" else [preference]
    for key in order:
        spec = SPECS.get(key)
        if spec and _probe(spec):
            return spec
    if preference != "auto":
        log.warning("Encoder %r doesn't work on this machine; trying the others.", preference)
        return pick_encoder("auto")
    return None
