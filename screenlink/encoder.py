"""Turns captured frames into small updates: only the tiles that changed.

Typing or moving a window touches a handful of 64x64 tiles, so instead of
re-encoding the whole screen we JPEG-encode just those regions. That cuts
encode time and bandwidth by 10-100x for normal desktop use, which is what
makes the second screen feel responsive.
"""

from __future__ import annotations

import io

import numpy as np
from PIL import Image

from .capture import Frame
from .protocol import FLAG_KEY, FLAG_REFINE, Rect, Update

TILE = 64
KEYFRAME_AREA = 0.55   # if more than this fraction changed, send one full frame
MAX_RECTS = 48


def changed_tiles(prev: np.ndarray, cur: np.ndarray, tile: int = TILE) -> np.ndarray:
    """Boolean (rows, cols) grid: True where any pixel in that tile differs."""
    h, w = cur.shape[:2]
    if cur.ndim == 3 and cur.shape[2] == 4 and cur.flags.c_contiguous and prev.flags.c_contiguous:
        diff = cur.view(np.uint32).reshape(h, w) != prev.view(np.uint32).reshape(h, w)
        per_px = 1
    else:
        channels = cur.shape[2] if cur.ndim == 3 else 1
        diff = (cur != prev).reshape(h, w * channels)
        per_px = channels
    nh, nw = -(-h // tile), -(-w // tile)
    pad_h, pad_w = nh * tile - h, (nw * tile - w) * per_px
    if pad_h or pad_w:
        diff = np.pad(diff, ((0, pad_h), (0, pad_w)))
    return diff.reshape(nh, tile, nw, tile * per_px).any(axis=(1, 3))


def tiles_to_rects(mask: np.ndarray, tile: int, width: int, height: int) -> list[tuple[int, int, int, int]]:
    """Merge changed tiles into rectangles: horizontal runs, then stack equal runs vertically."""
    rects: list[tuple[int, int, int, int]] = []
    open_runs: dict[tuple[int, int], int] = {}  # (col0, col1) -> first row
    rows = mask.shape[0]
    for r in range(rows + 1):
        runs: set[tuple[int, int]] = set()
        if r < rows:
            edges = np.flatnonzero(np.diff(np.concatenate(([0], mask[r].astype(np.int8), [0]))))
            runs = {(int(a), int(b)) for a, b in zip(edges[::2], edges[1::2], strict=True)}
        for run in list(open_runs):
            if run not in runs:
                start = open_runs.pop(run)
                rects.append((run[0], start, run[1], r))
        for run in runs:
            open_runs.setdefault(run, r)
    out = []
    for c0, r0, c1, r1 in rects:
        x, y = c0 * tile, r0 * tile
        out.append((x, y, min(c1 * tile, width) - x, min(r1 * tile, height) - y))
    return sorted(out, key=lambda q: (q[1], q[0]))


def _jpeg(arr: np.ndarray, mode: str, quality: int) -> bytes:
    h, w = arr.shape[:2]
    arr = np.ascontiguousarray(arr)
    img = Image.frombuffer("RGB", (w, h), arr, "raw", mode, 0, 1)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, subsampling="4:2:0")
    return buf.getvalue()


class FrameEncoder:
    """Per-receiver encoder; remembers what the receiver already has on screen."""

    def __init__(self, tile: int = TILE):
        self.tile = tile
        self._prev: np.ndarray | None = None
        self._prev_sig: int | None = None

    def reset(self) -> None:
        self._prev = None
        self._prev_sig = None

    def encode(self, frame: Frame, quality: int, max_width: int | None,
               key: bool = False, refine: bool = False) -> Update | None:
        """Return the update to send, or None if nothing changed."""
        if not key and self._prev is not None and frame.signature == self._prev_sig:
            return None

        arr, mode = frame.pixels, frame.mode
        if max_width and arr.shape[1] > max_width:
            img = Image.frombuffer("RGB", (arr.shape[1], arr.shape[0]),
                                   np.ascontiguousarray(arr), "raw", mode, 0, 1)
            h = max(1, round(arr.shape[0] * max_width / arr.shape[1]))
            arr, mode = np.asarray(img.resize((max_width, h), Image.Resampling.BILINEAR)), "RGB"

        h, w = arr.shape[:2]
        prev = self._prev
        if prev is None or prev.shape != arr.shape:
            key = True

        if key:
            boxes = [(0, 0, w, h)]
        else:
            mask = changed_tiles(prev, arr, self.tile)
            if not mask.any():
                self._prev_sig = frame.signature
                return None
            boxes = tiles_to_rects(mask, self.tile, w, h)
            if len(boxes) > MAX_RECTS or sum(b[2] * b[3] for b in boxes) > KEYFRAME_AREA * w * h:
                boxes, key = [(0, 0, w, h)], True

        rects = [Rect(x, y, bw, bh, _jpeg(arr[y:y + bh, x:x + bw], mode, quality))
                 for x, y, bw, bh in boxes]
        # keep our own reference: mss may reuse its buffer for the next grab
        self._prev = arr if arr.base is None or mode == "RGB" else arr.copy()
        self._prev_sig = frame.signature
        flags = (FLAG_KEY if key else 0) | (FLAG_REFINE if refine else 0)
        return Update(w, h, flags, quality, rects)
