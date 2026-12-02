"""Screen sources: real monitors (via mss) or a synthetic test pattern."""

from __future__ import annotations

import io
import threading
import time
import zlib
from dataclasses import dataclass

from PIL import Image, ImageDraw


@dataclass
class Monitor:
    index: int  # 1-based, matches mss numbering
    left: int
    top: int
    width: int
    height: int

    def to_dict(self) -> dict:
        return {"index": self.index, "left": self.left, "top": self.top,
                "width": self.width, "height": self.height}


@dataclass
class EncodedFrame:
    jpeg: bytes
    width: int
    height: int
    signature: int


def encode_jpeg(img: Image.Image, quality: int, max_width: int | None) -> tuple[bytes, int, int]:
    if max_width and img.width > max_width:
        h = round(img.height * max_width / img.width)
        img = img.resize((max_width, h), Image.Resampling.BILINEAR)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=False, subsampling="4:2:0")
    return buf.getvalue(), img.width, img.height


class Source:
    """Base class. grab() returns raw pixels plus a cheap signature for change detection."""

    def monitors(self) -> list[Monitor]:
        raise NotImplementedError

    def grab(self, monitor: Monitor) -> tuple[Image.Image, int]:
        raise NotImplementedError

    def grab_encoded(self, monitor: Monitor, last_signature: int | None,
                     quality: int, max_width: int | None) -> EncodedFrame | None:
        """Capture and encode, or return None if the screen hasn't changed."""
        img, sig = self.grab(monitor)
        if sig == last_signature:
            return None
        jpeg, w, h = encode_jpeg(img, quality, max_width)
        return EncodedFrame(jpeg, w, h, sig)


class MssSource(Source):
    """Captures real monitors. mss handles are not thread-safe, so keep one per thread."""

    def __init__(self):
        import mss  # noqa: F401  (fail early if missing)
        self._local = threading.local()

    def _sct(self):
        sct = getattr(self._local, "sct", None)
        if sct is None:
            import mss
            sct = mss.mss()
            self._local.sct = sct
        return sct

    def monitors(self) -> list[Monitor]:
        mons = self._sct().monitors  # [0] is the union of all monitors
        return [Monitor(i, m["left"], m["top"], m["width"], m["height"])
                for i, m in enumerate(mons) if i > 0]

    def grab(self, monitor: Monitor) -> tuple[Image.Image, int]:
        shot = self._sct().grab({"left": monitor.left, "top": monitor.top,
                                 "width": monitor.width, "height": monitor.height})
        raw = shot.bgra
        img = Image.frombytes("RGB", shot.size, raw, "raw", "BGRX")
        return img, zlib.adler32(raw)


class TestPatternSource(Source):
    __test__ = False  # not a pytest test class
    """Animated pattern; lets you try the whole pipeline without a real display."""

    def __init__(self, width: int = 1280, height: int = 720, count: int = 2):
        self._mons = [Monitor(i + 1, i * width, 0, width, height) for i in range(count)]

    def monitors(self) -> list[Monitor]:
        return list(self._mons)

    def grab(self, monitor: Monitor) -> tuple[Image.Image, int]:
        t = time.monotonic()
        tick = int(t * 30)
        img = Image.new("RGB", (monitor.width, monitor.height), (24, 28, 38))
        d = ImageDraw.Draw(img)
        for x in range(0, monitor.width, 80):
            d.line([(x, 0), (x, monitor.height)], fill=(40, 46, 60))
        for y in range(0, monitor.height, 80):
            d.line([(0, y), (monitor.width, y)], fill=(40, 46, 60))
        size = 120
        span = monitor.width - size
        pos = tick * 8 % (2 * span)
        x = pos if pos < span else 2 * span - pos
        y = monitor.height // 2 - size // 2
        d.rectangle([x, y, x + size, y + size], fill=(90, 160, 255))
        d.text((24, 24), f"ScreenLink test pattern - monitor {monitor.index}", fill=(230, 230, 230))
        d.text((24, 44), time.strftime("%H:%M:%S") + f"  frame {tick}", fill=(180, 180, 180))
        return img, hash((monitor.index, tick))
