import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from screenlink import wayland
from screenlink.wayland import GstFrameReader, PortalClient, PortalSource, Stream

needs_gst = pytest.mark.skipif(not shutil.which("gst-launch-1.0"), reason="GStreamer not installed")


@needs_gst
def test_gst_reader_delivers_bgrx_frames():
    r = GstFrameReader(["videotestsrc", "is-live=true", "pattern=red"], 64, 48)
    r.start()
    try:
        assert r.wait_first(10), r.error
        assert r.latest.shape == (48, 64, 4)
        b, g, rr, _ = r.latest[10, 10]
        assert rr > 200 and g < 40 and b < 40          # red, in BGRx order
    finally:
        r.stop()


@needs_gst
def test_gst_reader_reports_a_broken_pipeline():
    r = GstFrameReader(["no-such-element"], 64, 48)
    r.start()
    assert not r.wait_first(10)
    assert r.error


class FakeClient(PortalClient):
    def start(self, restore_token=None):
        self.restore_token = "tok"
        return [Stream(5, 1920, 0, 320, 200), Stream(4, 0, 0, 640, 360)]

    def open_remote(self):
        return os.open(os.devnull, os.O_RDONLY)


@needs_gst
def test_portal_source_maps_streams_to_monitors(tmp_path, monkeypatch):
    monkeypatch.setattr(wayland, "token_path", lambda: tmp_path / "token")
    def element(fd, node):
        return ["videotestsrc", "is-live=true", f"pattern={'blue' if node == 4 else 'green'}"]
    src = PortalSource(FakeClient(), element=element)
    try:
        mons = src.monitors()
        assert [(m.index, m.left, m.width) for m in mons] == [(1, 0, 640), (2, 1920, 320)]
        f = src.grab(mons[0])
        assert f.mode == "BGRX" and f.pixels.shape == (360, 640, 4)
        assert f.pixels[5, 5, 0] > 200                     # monitor 1 is the blue stream
        assert (tmp_path / "token").read_text() == "tok"   # remembered for next time
    finally:
        src.close()


@pytest.fixture
def private_bus(monkeypatch):
    if not shutil.which("dbus-daemon"):
        pytest.skip("dbus-daemon not installed")
    pytest.importorskip("jeepney")
    daemon = subprocess.Popen(["dbus-daemon", "--session", "--nofork", "--print-address=1"],
                              stdout=subprocess.PIPE, text=True)
    address = daemon.stdout.readline().strip()
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", address)
    portal = subprocess.Popen([sys.executable, str(Path(__file__).with_name("fake_portal.py"))],
                              stdout=subprocess.PIPE, text=True, env={**os.environ})
    assert portal.stdout.readline().strip() == "ready"
    yield
    portal.terminate()
    daemon.terminate()


def test_portal_conversation_over_dbus(private_bus):
    client = PortalClient()
    streams = client.start("saved-token")
    assert client.session.endswith("/session/x/s1")
    assert client.restore_token == "new-token"
    got = [(s.node_id, s.x, s.width, s.height) for s in streams]
    assert got == [(57, 1920, 1280, 720), (42, 0, 1920, 1080)]
    fd = client.open_remote()
    assert isinstance(fd, int) and fd > 2
    os.close(fd)
