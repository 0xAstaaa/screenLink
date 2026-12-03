"""Screen capture on Wayland: xdg-desktop-portal ScreenCast + PipeWire.

Wayland doesn't let apps read the screen directly (mss only sees XWayland
windows there). Instead we ask the desktop portal, which shows the usual
"share your screen" dialog once, then hands us a PipeWire stream per monitor.
GStreamer's `pipewiresrc` turns each stream into raw BGRx frames that we read
from a pipe. The portal's restore token is saved, so later runs don't ask again
(on portals that support it).

Needs: jeepney (D-Bus), gst-launch-1.0 with the PipeWire plugin
(Debian/Ubuntu: gstreamer1.0-pipewire, Fedora: pipewire-gstreamer).
"""

from __future__ import annotations

import logging
import os
import secrets
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .capture import Frame, Monitor, Source

log = logging.getLogger(__name__)

PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST = "org.freedesktop.portal.ScreenCast"
REQUEST = "org.freedesktop.portal.Request"

SOURCE_MONITOR = 1
CURSOR_HIDDEN, CURSOR_EMBEDDED = 1, 2
PERSIST_UNTIL_REVOKED = 2


class PortalError(RuntimeError):
    pass


@dataclass
class Stream:
    node_id: int
    x: int
    y: int
    width: int
    height: int


def is_wayland_session() -> bool:
    return os.environ.get("XDG_SESSION_TYPE") == "wayland" or bool(os.environ.get("WAYLAND_DISPLAY"))


def missing_requirements() -> list[str]:
    missing = []
    try:
        import jeepney  # noqa: F401
    except ImportError:
        missing.append("jeepney (pip install jeepney)")
    if not shutil.which("gst-launch-1.0"):
        missing.append("GStreamer (gst-launch-1.0)")
    elif subprocess.run(["gst-inspect-1.0", "pipewiresrc"], capture_output=True).returncode != 0:
        missing.append("the GStreamer PipeWire plugin (gstreamer1.0-pipewire / pipewire-gstreamer)")
    return missing


# ---------------------------------------------------------------- portal (D-Bus)
class PortalClient:
    """The ScreenCast conversation: CreateSession -> SelectSources -> Start -> OpenPipeWireRemote."""

    def __init__(self):
        self.session: str | None = None
        self.restore_token: str | None = None
        self._conn = None

    # transport; tests replace these two
    def _connect(self):
        from jeepney.io.blocking import open_dbus_connection
        self._conn = open_dbus_connection(bus="SESSION", enable_fds=True)

    def _call(self, method: str, signature: str, args: tuple):
        from jeepney import DBusAddress, new_method_call
        addr = DBusAddress(PORTAL_PATH, bus_name=PORTAL_BUS, interface=SCREENCAST)
        reply = self._conn.send_and_get_reply(new_method_call(addr, method, signature, args), timeout=30)
        if reply.header.message_type.name == "error":
            raise PortalError(f"{method} failed: {reply.body}")
        return reply.body

    def _request(self, method: str, signature: str, args: tuple, token: str, timeout: float = 300) -> dict:
        """Call a method that answers later with a Request.Response signal."""
        from jeepney import MatchRule, message_bus
        sender = self._conn.unique_name.lstrip(":").replace(".", "_")
        path = f"{PORTAL_PATH}/request/{sender}/{token}"
        rule = MatchRule(type="signal", interface=REQUEST, member="Response", path=path)
        self._conn.send_and_get_reply(message_bus.AddMatch(rule))
        with self._conn.filter(rule) as queue:
            self._call(method, signature, args)
            signal = self._conn.recv_until_filtered(queue, timeout=timeout)
        code, results = signal.body
        if code != 0:
            raise PortalError("Screen sharing was cancelled." if code == 1 else f"{method} failed ({code}).")
        return results

    # flow
    def start(self, restore_token: str | None = None) -> list[Stream]:
        if self._conn is None:
            self._connect()

        def token():
            return "screenlink" + secrets.token_hex(6)

        t = token()
        res = self._request("CreateSession", "a{sv}", ({
            "handle_token": ("s", t), "session_handle_token": ("s", token())},), t)
        self.session = res["session_handle"][1]

        cursor_modes = self._property("AvailableCursorModes", default=CURSOR_HIDDEN)
        t = token()
        options = {
            "handle_token": ("s", t),
            "types": ("u", SOURCE_MONITOR),
            "multiple": ("b", True),
            "cursor_mode": ("u", CURSOR_EMBEDDED if cursor_modes & CURSOR_EMBEDDED else CURSOR_HIDDEN),
        }
        if self._property("version", default=1) >= 4:  # remember the choice for next time
            options["persist_mode"] = ("u", PERSIST_UNTIL_REVOKED)
            if restore_token:
                options["restore_token"] = ("s", restore_token)
        self._request("SelectSources", "oa{sv}", (self.session, options), t)

        t = token()
        res = self._request("Start", "osa{sv}", (self.session, "", {"handle_token": ("s", t)}), t)
        self.restore_token = res.get("restore_token", (None, None))[1]
        streams = []
        for node, props in res.get("streams", ("", []))[1]:
            x, y = props.get("position", ("(ii)", (0, 0)))[1]
            w, h = props.get("size", ("(ii)", (0, 0)))[1]
            streams.append(Stream(int(node), int(x), int(y), int(w), int(h)))
        if not streams:
            raise PortalError("The portal shared no screens.")
        return streams

    def open_remote(self) -> int:
        (fd,) = self._call("OpenPipeWireRemote", "oa{sv}", (self.session, {}))
        return fd.to_raw_fd() if hasattr(fd, "to_raw_fd") else int(fd)

    def _property(self, name: str, default):
        try:
            from jeepney import DBusAddress, Properties
            addr = DBusAddress(PORTAL_PATH, bus_name=PORTAL_BUS, interface=SCREENCAST)
            reply = self._conn.send_and_get_reply(Properties(addr).get(name), timeout=5)
            return reply.body[0][1]
        except Exception:
            return default


# ---------------------------------------------------------------- frames (GStreamer)
class GstFrameReader:
    """Runs gst-launch and keeps the newest raw BGRx frame from its stdout."""

    def __init__(self, source: list[str], width: int, height: int, pass_fds: tuple[int, ...] = ()):
        self.width, self.height = width - width % 2, height - height % 2
        self.frame_size = self.width * self.height * 4
        self.cmd = ["gst-launch-1.0", "-q", *source, "!", "videoconvert", "!", "videoscale", "!",
                    f"video/x-raw,format=BGRx,width={self.width},height={self.height}",
                    "!", "fdsink", "fd=1", "sync=false"]
        self.pass_fds = pass_fds
        self.latest: np.ndarray | None = None
        self.count = 0
        self.error: str | None = None
        self._ready = threading.Event()
        self._proc: subprocess.Popen | None = None

    def start(self) -> None:
        self._proc = subprocess.Popen(self.cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      pass_fds=self.pass_fds, bufsize=0)
        threading.Thread(target=self._read, name="screenlink-gst", daemon=True).start()

    def _read(self) -> None:
        out = self._proc.stdout
        size = self.frame_size
        while True:
            buf = bytearray(size)
            view, got = memoryview(buf), 0
            while got < size:
                n = out.readinto(view[got:])
                if not n:
                    err = self._proc.stderr.read().decode(errors="replace").strip()
                    self.error = err or "the capture pipeline stopped"
                    self._ready.set()
                    return
                got += n
            self.latest = np.frombuffer(buf, np.uint8).reshape(self.height, self.width, 4)
            self.count += 1
            self._ready.set()

    def wait_first(self, timeout: float = 5.0) -> bool:
        self._ready.wait(timeout)
        return self.latest is not None

    def stop(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(2)
            except subprocess.TimeoutExpired:
                self._proc.kill()


def token_path() -> Path:
    from .tls import config_dir
    return config_dir() / "portal-restore-token"


class PortalSource(Source):
    """Monitors shared through the portal, read with GStreamer."""

    cursor_in_picture = True  # we ask the portal to draw the pointer into the stream

    def __init__(self, client: PortalClient | None = None, element=None):
        self.client = client or PortalClient()
        # GStreamer source for one stream; tests swap in videotestsrc
        element = element or (lambda fd, node: ["pipewiresrc", f"fd={fd}", f"path={node}",
                                                "always-copy=true"])
        path = token_path()
        saved = path.read_text().strip() if path.exists() else None
        log.info("Asking the desktop for screen access (a sharing dialog may appear)...")
        streams = self.client.start(saved)
        if self.client.restore_token:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(self.client.restore_token)
        fd = self.client.open_remote()
        self._mons: list[Monitor] = []
        self._readers: dict[int, GstFrameReader] = {}
        x_next = 0
        for i, st in enumerate(sorted(streams, key=lambda s: (s.x, s.y))):
            x = st.x if (st.x or st.y or i == 0) else x_next  # some portals omit positions
            mon = Monitor(i + 1, x, st.y, st.width, st.height)
            x_next = x + st.width
            reader = GstFrameReader(element(fd, st.node_id), st.width, st.height, pass_fds=(fd,))
            reader.start()
            self._mons.append(mon)
            self._readers[mon.index] = reader
        for idx, reader in self._readers.items():
            if not reader.wait_first(10):
                raise PortalError(f"No picture from monitor {idx}: {reader.error or 'timed out'}")

    def monitors(self) -> list[Monitor]:
        return list(self._mons)

    def grab(self, monitor: Monitor) -> Frame:
        reader = self._readers[monitor.index]
        if reader.latest is None:
            reader.wait_first(1)
        if reader.latest is None:
            raise RuntimeError(reader.error or "no frame yet")
        return Frame(reader.latest, "BGRX", reader.count)

    def close(self) -> None:
        for r in self._readers.values():
            r.stop()

