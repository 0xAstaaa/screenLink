import asyncio
import urllib.request

from screenlink.capture import StaticSource
from screenlink.pairing import Pairing
from screenlink.server import ScreenLinkServer, StreamSettings
from screenlink.tray import TrayApp, make_icon, run_server_in_thread


def _server():
    return ScreenLinkServer(StaticSource(), Pairing(pin="246810"), StreamSettings())


def test_icon_images():
    for paused in (False, True):
        img = make_icon(64, paused)
        assert img.size == (64, 64) and img.getbbox() is not None


def test_server_thread_and_menu_actions():
    srv = _server()
    loop, stop = run_server_in_thread(srv.build_app(), "127.0.0.1", 0, None)
    try:
        quit_called = []
        tray = TrayApp(srv, loop, "http://127.0.0.1/host", lambda: "http://x/#pin=1",
                       lambda: quit_called.append(1))
        labels = [row[0] for row in tray.menu_items()]
        assert labels[0] == "ScreenLink · 0 devices connected" and "PIN: 246810" in labels

        tray.toggle_pause()
        for _ in range(50):
            if srv.paused:
                break
            asyncio.run(asyncio.sleep(0.02))
        assert srv.paused and tray.title() == "ScreenLink · paused"
        assert dict((r[0], r[3]) for r in tray.menu_items())["Pause sharing"] is True

        tray.new_pin()
        assert srv.pairing.pin != "246810"
        tray.quit()
        assert quit_called == [1]
    finally:
        stop()


def test_server_thread_serves_requests():
    srv = _server()
    app = srv.build_app()
    loop, stop = run_server_in_thread(app, "127.0.0.1", 8823, None)
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never via a proxy
        with opener.open("http://127.0.0.1:8823/", timeout=5) as r:
            assert r.status == 200 and b"ScreenLink" in r.read()
    finally:
        stop()
