"""WebRTC transport: send the picture over UDP (SRTP) instead of the WebSocket.

On busy Wi-Fi, TCP retransmits a lost packet and everything behind it waits.
WebRTC sends video over UDP with congestion control and loss recovery, so a lost
packet costs a glitch instead of a stall. The WebSocket stays open for
signaling, the cursor and input.

Signaling (on the existing WebSocket):
  receiver -> {"type": "rtc-offer", "sdp": "..."}     (ICE candidates included)
  host     -> {"type": "rtc-answer", "sdp": "..."}  |  {"type": "rtc-error", "message": "..."}
  receiver -> {"type": "transport", "value": "webrtc"|"ws"}   once video flows, or to fall back

Only host candidates are used (no STUN): both laptops are on the same network.
"""

from __future__ import annotations

import asyncio
import fractions
import logging
import time
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from .server import ScreenLinkServer, Session

log = logging.getLogger(__name__)

VIDEO_CLOCK = 90_000
MAX_BITRATE = 12_000_000     # aiortc's defaults (1.5-3 Mb/s) blur text on a big screen
START_BITRATE = 4_000_000    # congestion control lowers it if the network can't keep up


def available() -> bool:
    try:
        import aiortc  # noqa: F401
        return True
    except ImportError:
        return False


def _raise_bitrate_caps() -> None:
    try:
        from aiortc.codecs import h264, vpx
        for mod in (h264, vpx):
            if getattr(mod, "MAX_BITRATE", 0) < MAX_BITRATE:
                mod.MAX_BITRATE = MAX_BITRATE
            if getattr(mod, "DEFAULT_BITRATE", 0) < START_BITRATE:
                mod.DEFAULT_BITRATE = START_BITRATE
    except Exception:  # internal names may change between aiortc versions
        log.debug("could not raise aiortc bitrate caps", exc_info=True)


def make_track(server: ScreenLinkServer, session: Session):
    """A video track that captures the session's current monitor at its frame rate."""
    import av
    from aiortc import VideoStreamTrack

    class ScreenTrack(VideoStreamTrack):
        kind = "video"

        def __init__(self):
            super().__init__()
            self._start = None
            self._next = 0.0

        async def recv(self):
            now = time.monotonic()
            if self._start is None:
                self._start = self._next = now
            self._next = max(self._next + 1.0 / session.fps, now - 0.5)
            if self._next > now:
                await asyncio.sleep(self._next - now)
            pixels, mode = await asyncio.to_thread(self._grab)
            fmt = "bgra" if mode == "BGRX" else "rgb24"
            frame = av.VideoFrame.from_ndarray(pixels, format=fmt)
            frame.pts = int((time.monotonic() - self._start) * VIDEO_CLOCK)
            frame.time_base = fractions.Fraction(1, VIDEO_CLOCK)
            session.record(0)  # count frames for the stats; bytes aren't visible here
            return frame

        def _grab(self):
            f = server.source.grab(session.monitor)
            pixels = f.pixels
            mw = session.max_width
            if mw and pixels.shape[1] > mw:  # cheap downscale by an integer step
                step = -(-pixels.shape[1] // mw)
                pixels = pixels[::step, ::step]
            h, w = pixels.shape[:2]
            pixels = pixels[: h - h % 2, : w - w % 2]  # encoders want even sizes
            return np.ascontiguousarray(pixels), f.mode

    return ScreenTrack()


async def answer(server: ScreenLinkServer, session: Session, sdp: str):
    """Create the host side of the connection; returns (peer connection, answer SDP)."""
    from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

    _raise_bitrate_caps()
    pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))

    @pc.on("connectionstatechange")
    async def on_state():
        log.info("Receiver #%d WebRTC %s", session.id, pc.connectionState)
        if pc.connectionState in ("failed", "closed") and session.transport == "webrtc":
            session.transport = "ws"   # fall back to WebSocket frames at once
            session.force_key = True

    await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="offer"))
    pc.addTrack(make_track(server, session))  # answers the receiver's recvonly video
    await pc.setLocalDescription(await pc.createAnswer())  # gathers candidates before returning
    return pc, pc.localDescription.sdp
