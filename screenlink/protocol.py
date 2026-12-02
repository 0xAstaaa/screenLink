"""Binary frame-update format sent from host to receiver.

One WebSocket binary message = one screen update:

    header  <BBBBHHH   kind, flags, quality, reserved, width, height, rect_count
    rects   <HHHHI     x, y, w, h, jpeg_length            (rect_count times)
    data               the JPEG blobs, concatenated in the same order

`width`/`height` are the full frame size; each rect is a JPEG that the
receiver draws at (x, y). All integers are little-endian.

H.264 video uses a different first byte (kind 2):

    header  <BBBBHH    kind, flags, reserved, reserved, width, height
    data               one encoded frame, H.264 Annex B
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

HEADER = struct.Struct("<BBBBHHH")
RECT = struct.Struct("<HHHHI")

VIDEO_HEADER = struct.Struct("<BBBBHH")

KIND_UPDATE = 1
KIND_H264 = 2
FLAG_KEY = 1      # full frame: receiver may resize its canvas
FLAG_REFINE = 2   # high-quality resend of a still screen


@dataclass
class Rect:
    x: int
    y: int
    w: int
    h: int
    jpeg: bytes


@dataclass
class Update:
    width: int
    height: int
    flags: int
    quality: int
    rects: list[Rect]

    @property
    def is_key(self) -> bool:
        return bool(self.flags & FLAG_KEY)

    @property
    def area(self) -> int:
        return sum(r.w * r.h for r in self.rects)


def pack(update: Update) -> bytes:
    parts = [HEADER.pack(KIND_UPDATE, update.flags, update.quality, 0,
                         update.width, update.height, len(update.rects))]
    parts += [RECT.pack(r.x, r.y, r.w, r.h, len(r.jpeg)) for r in update.rects]
    parts += [r.jpeg for r in update.rects]
    return b"".join(parts)


def unpack(data: bytes) -> Update:
    kind, flags, quality, _, width, height, count = HEADER.unpack_from(data, 0)
    if kind != KIND_UPDATE:
        raise ValueError(f"unknown message kind {kind}")
    offset = HEADER.size
    heads = []
    for _ in range(count):
        heads.append(RECT.unpack_from(data, offset))
        offset += RECT.size
    rects = []
    for x, y, w, h, length in heads:
        rects.append(Rect(x, y, w, h, data[offset:offset + length]))
        offset += length
    if offset != len(data):
        raise ValueError("trailing or missing bytes in update")
    return Update(width, height, flags, quality, rects)


@dataclass
class VideoFrame:
    width: int
    height: int
    key: bool
    data: bytes


def pack_video(frame: VideoFrame) -> bytes:
    flags = FLAG_KEY if frame.key else 0
    return VIDEO_HEADER.pack(KIND_H264, flags, 0, 0, frame.width, frame.height) + frame.data


def unpack_video(data: bytes) -> VideoFrame:
    kind, flags, _, _, width, height = VIDEO_HEADER.unpack_from(data, 0)
    if kind != KIND_H264:
        raise ValueError(f"not a video frame (kind {kind})")
    return VideoFrame(width, height, bool(flags & FLAG_KEY), data[VIDEO_HEADER.size:])
