"""Stream the host's sound to receivers.

Capture: what the speakers play ("loopback"), via the `soundcard` package:
WASAPI on Windows, PulseAudio/PipeWire on Linux. macOS has no built-in
loopback, so there you pick a loopback device such as BlackHole with
--audio-device. A test tone is available for trying it without any sound.

Encoding: Opus (20 ms packets, ~128 kb/s) for receivers that can decode it
(WebCodecs, i.e. secure pages), else 16-bit PCM (1.5 Mb/s, fine on a LAN).

One capture thread feeds every listening receiver; each receiver has a small
queue, and old packets are dropped rather than letting latency build up.
If capture fails, each queue gets the error message (a str instead of bytes),
so receivers can say why there is no sound.
"""

from __future__ import annotations

import asyncio
import logging
import math
import sys
import threading
import time
from collections.abc import Callable

import numpy as np

from .protocol import AUDIO_OPUS, AUDIO_PCM, AudioPacket, pack_audio

log = logging.getLogger(__name__)

RATE = 48_000
CHANNELS = 2
FRAME = 960            # samples per channel per packet = 20 ms
QUEUE_PACKETS = 10     # 200 ms; beyond that the receiver is falling behind


class AudioSource:
    name = "none"

    def open(self) -> None:
        pass

    def read(self) -> np.ndarray:
        """Block until the next FRAME samples are available: float32 (FRAME, CHANNELS) in -1..1."""
        raise NotImplementedError

    def close(self) -> None:
        pass


class ToneSource(AudioSource):
    """A soft beep every second, paced like a real sound card."""

    name = "test tone"

    def __init__(self):
        self._n = 0
        self._next = 0.0

    def open(self) -> None:
        self._next = time.monotonic()

    def read(self) -> np.ndarray:
        self._next += FRAME / RATE
        delay = self._next - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        t = (self._n + np.arange(FRAME)) / RATE
        self._n += FRAME
        on = (t % 1.0) < 0.15
        tone = 0.2 * np.sin(2 * math.pi * 660 * t) * on
        return np.stack([tone, tone], axis=1).astype(np.float32)


class LoopbackSource(AudioSource):
    """What this computer is playing (or a chosen input device)."""

    def __init__(self, device: str | None = None):
        self.device = device
        self.name = device or "speakers (loopback)"
        self._rec = None

    def open(self) -> None:
        if sys.platform == "darwin" and not self.device:
            raise RuntimeError("macOS can't record what it plays. Install a loopback device such as "
                               "BlackHole and pass --audio-device \"BlackHole 2ch\".")
        what = f'the sound device "{self.device}"' if self.device else "this laptop's speakers"
        try:
            self._open()
        except Exception as e:
            detail = str(e) or type(e).__name__  # soundcard raises bare AssertionErrors
            raise RuntimeError(f"couldn't record {what} ({detail})") from e

    def _open(self) -> None:
        if sys.platform == "win32":  # soundcard needs COM on the thread that records
            import ctypes
            ctypes.windll.ole32.CoInitializeEx(None, 0)
        import soundcard as sc
        if self.device:
            mic = sc.get_microphone(self.device, include_loopback=True)
        else:
            mic = sc.get_microphone(str(sc.default_speaker().name), include_loopback=True)
        self.name = mic.name
        self._rec = mic.recorder(samplerate=RATE, channels=CHANNELS, blocksize=FRAME)
        self._rec.__enter__()

    def read(self) -> np.ndarray:
        data = self._rec.record(numframes=FRAME)
        if data.shape[1] == 1:
            data = np.repeat(data, 2, axis=1)
        return data[:, :CHANNELS].astype(np.float32, copy=False)

    def close(self) -> None:
        if self._rec is not None:
            try:
                self._rec.__exit__(None, None, None)
            finally:
                self._rec = None


def pcm16(samples: np.ndarray) -> bytes:
    return (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()


class OpusEncoder:
    def __init__(self, bitrate: int = 128_000):
        import av
        self._av = av
        ctx = av.CodecContext.create("libopus", "w")
        ctx.sample_rate = RATE
        ctx.layout = "stereo"
        ctx.format = "s16"
        ctx.bit_rate = bitrate
        ctx.options = {"application": "lowdelay", "frame_duration": "20"}
        ctx.open()
        self.ctx = ctx
        self._pts = 0

    def encode(self, samples: np.ndarray) -> list[bytes]:
        frame = self._av.AudioFrame.from_ndarray(
            (np.clip(samples, -1.0, 1.0) * 32767).astype(np.int16).reshape(1, -1),
            format="s16", layout="stereo")
        frame.sample_rate = RATE
        frame.pts = self._pts
        self._pts += FRAME
        return [bytes(p) for p in self.ctx.encode(frame)]


def opus_available() -> bool:
    try:
        OpusEncoder().encode(np.zeros((FRAME, CHANNELS), np.float32))
        return True
    except Exception:
        return False


class AudioHub:
    """Captures once and fans packets out to subscribers (one per receiver)."""

    def __init__(self, source_factory: Callable[[], AudioSource]):
        self._factory = source_factory
        self._subs: dict[object, tuple[str, asyncio.Queue]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.opus = opus_available()
        self.source_name = ""
        self.error: str | None = None

    def codecs(self) -> list[str]:
        return ["opus", "pcm"] if self.opus else ["pcm"]

    def subscribe(self, key, codec: str) -> asyncio.Queue:
        if codec not in self.codecs():
            codec = "pcm"
        q: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_PACKETS)
        with self._lock:
            self._subs[key] = (codec, q)
            self._loop = asyncio.get_running_loop()
            self._stop.clear()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="screenlink-audio", daemon=True)
                self._thread.start()
        return q

    def unsubscribe(self, key) -> None:
        with self._lock:
            self._subs.pop(key, None)
            if not self._subs:
                self._stop.set()

    def _deliver(self, packets: dict[str, bytes]) -> None:
        for codec, q in list(self._subs.values()):
            data = packets.get(codec)
            if data is None:
                continue
            if q.full():  # receiver is behind: drop the oldest instead of adding delay
                q.get_nowait()
            q.put_nowait(data)

    def _fail(self, message: str) -> None:
        for _, q in list(self._subs.values()):
            while not q.empty():
                q.get_nowait()
            q.put_nowait(message)

    def _run(self) -> None:
        source = self._factory()
        opus = None
        seq = 0
        try:
            source.open()
            self.source_name, self.error = source.name, None
            log.info("Audio: capturing %s", source.name)
            while not self._stop.is_set():
                samples = source.read()
                with self._lock:
                    wanted = {codec for codec, _ in self._subs.values()}
                    loop = self._loop
                packets: dict[str, bytes] = {}
                if "pcm" in wanted:
                    packets["pcm"] = pack_audio(AudioPacket(AUDIO_PCM, CHANNELS, FRAME, seq, pcm16(samples)))
                if "opus" in wanted:
                    opus = opus or OpusEncoder()
                    for data in opus.encode(samples):
                        packets["opus"] = pack_audio(AudioPacket(AUDIO_OPUS, CHANNELS, FRAME, seq, data))
                seq += 1
                if packets and loop is not None and not loop.is_closed():
                    loop.call_soon_threadsafe(self._deliver, packets)
        except Exception as e:
            self.error = str(e) or type(e).__name__
            log.warning("Audio capture stopped: %s", self.error)
            with self._lock:
                loop = self._loop
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(self._fail, self.error)
        finally:
            source.close()
            with self._lock:  # someone subscribed while we were stopping: keep going
                mine = self._thread is threading.current_thread()
                if mine and self._subs and self.error is None:
                    self._thread = threading.Thread(target=self._run, name="screenlink-audio", daemon=True)
                    self._thread.start()
