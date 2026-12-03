"""Screen sources: real monitors (via mss) or a synthetic test pattern."""

from __future__ import annotations

import threading
import time
import zlib
from dataclasses import dataclass

import numpy as np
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

    def contains(self, x: int, y: int) -> bool:
        return self.left <= x < self.left + self.width and self.top <= y < self.top + self.height


@dataclass
class Frame:
    pixels: np.ndarray   # (height, width, channels) uint8
    mode: str            # PIL raw mode of `pixels`: "BGRX" (mss) or "RGB"
    signature: int       # cheap content hash; equal signature = identical frame


class Source:
    cursor_in_picture = False  # True when captured frames already show the mouse pointer

    def monitors(self) -> list[Monitor]:
        raise NotImplementedError

    def grab(self, monitor: Monitor) -> Frame:
        raise NotImplementedError


class MssSource(Source):
    """Captures real monitors. mss handles are not thread-safe, so keep one per thread."""

    def __init__(self):
        import mss  # noqa: F401  (fail early if missing)
        self._local = threading.local()

    def _sct(self):
        sct = getattr(self._local, "sct", None)
        if sct is None:
            import mss
            # mss 10 renamed the factory to MSS; keep working with older versions
            sct = mss.MSS() if hasattr(mss, "MSS") else mss.mss()
            self._local.sct = sct
        return sct

    def monitors(self) -> list[Monitor]:
        mons = self._sct().monitors  # [0] is the union of all monitors
        return [Monitor(i, m["left"], m["top"], m["width"], m["height"])
                for i, m in enumerate(mons) if i > 0]

    def grab(self, monitor: Monitor) -> Frame:
        shot = self._sct().grab({"left": monitor.left, "top": monitor.top,
                                 "width": monitor.width, "height": monitor.height})
        raw = shot.bgra
        w, h = shot.size
        pixels = np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 4)
        return Frame(pixels, "BGRX", zlib.adler32(raw))


class TestPatternSource(Source):
    """Animated pattern; lets you try the whole pipeline without a real display."""

    __test__ = False  # not a pytest test class

    def __init__(self, width: int = 1280, height: int = 720, count: int = 2):
        self._mons = [Monitor(i + 1, i * width, 0, width, height) for i in range(count)]

    def monitors(self) -> list[Monitor]:
        return list(self._mons)

    def grab(self, monitor: Monitor) -> Frame:
        tick = int(time.monotonic() * 30)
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
        return Frame(np.asarray(img), "RGB", hash((monitor.index, tick)))


class StaticSource(Source):
    """A fixed image per monitor (useful for tests); `set_pixels` changes it."""

    __test__ = False

    def __init__(self, width: int = 640, height: int = 360, count: int = 1):
        self._mons = [Monitor(i + 1, i * width, 0, width, height) for i in range(count)]
        self._pixels = {m.index: np.full((height, width, 3), 40, np.uint8) for m in self._mons}
        self._version = 0

    def monitors(self) -> list[Monitor]:
        return list(self._mons)

    def set_pixels(self, index: int, y0: int, y1: int, x0: int, x1: int, value: int) -> None:
        arr = self._pixels[index].copy()
        arr[y0:y1, x0:x1] = value
        self._pixels[index] = arr
        self._version += 1

    def grab(self, monitor: Monitor) -> Frame:
        return Frame(self._pixels[monitor.index], "RGB", hash((monitor.index, self._version)))
