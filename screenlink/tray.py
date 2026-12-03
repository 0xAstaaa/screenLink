"""System tray icon (Windows, macOS, Linux) for running ScreenLink without a terminal.

The web server runs on a background thread with its own event loop; the tray
icon owns the main thread, which macOS requires.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import webbrowser
from collections.abc import Callable
from typing import TYPE_CHECKING

from PIL import Image, ImageDraw

if TYPE_CHECKING:
    from .server import ScreenLinkServer

log = logging.getLogger(__name__)


def make_icon(size: int = 64, paused: bool = False) -> Image.Image:
    """Two overlapping screens, like the app logo (drawn so no image file is needed)."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    u = size / 64
    if paused:
        a, b = (150, 150, 160, 255), (110, 110, 120, 255)
    else:
        a, b = (91, 140, 255, 255), (139, 108, 255, 255)
    d.rounded_rectangle([4 * u, 8 * u, 40 * u, 34 * u], radius=4 * u, outline=a, width=max(2, round(5 * u)))
    d.rounded_rectangle([22 * u, 26 * u, 60 * u, 54 * u], radius=4 * u, fill=b)
    if paused:
        d.rectangle([34 * u, 32 * u, 39 * u, 48 * u], fill=(255, 255, 255, 255))
        d.rectangle([44 * u, 32 * u, 49 * u, 48 * u], fill=(255, 255, 255, 255))
    return img


class TrayApp:
    def __init__(self, server: ScreenLinkServer, loop: asyncio.AbstractEventLoop,
                 dashboard_url: str, receiver_url: Callable[[], str], on_quit: Callable[[], None]):
        self.server = server
        self.loop = loop
        self.dashboard_url = dashboard_url
        self.receiver_url = receiver_url
        self.on_quit = on_quit
        self.icon = None
        server.listeners.append(self._on_event)

    # ------------------------------------------------------------ actions
    def _call(self, coro) -> None:
        asyncio.run_coroutine_threadsafe(coro, self.loop)

    def open_dashboard(self, *_):
        webbrowser.open(self.dashboard_url)

    def copy_link(self, *_):
        from .clipboard import detect
        clip = detect()
        if clip:
            try:
                clip.set(self.receiver_url())
                self.notify("Link copied. Paste it into the other laptop's browser.")
                return
            except OSError:
                pass
        self.open_dashboard()

    def new_pin(self, *_):
        from .pairing import Pairing
        self.server.pairing = Pairing()
        self.refresh()
        self.notify(f"New PIN: {self.server.pairing.pin}")

    def toggle_pause(self, *_):
        async def flip():
            await self.server.set_paused(not self.server.paused)
            self.refresh()
        self._call(flip())

    def quit(self, *_):
        if self.icon:
            self.icon.stop()
        self.on_quit()

    # ------------------------------------------------------------ menu
    def title(self) -> str:
        n = len(self.server.sessions)
        state = "paused" if self.server.paused else f"{n} device{'s' if n != 1 else ''} connected"
        return f"ScreenLink · {state}"

    def menu_items(self):
        """(label, action, enabled, checked) rows; kept separate so it can be tested without a tray."""
        pin = self.server.pairing.pin
        return [
            (self.title(), None, False, None),
            (f"PIN: {pin}", None, False, None),
            ("Open dashboard", self.open_dashboard, True, None),
            ("Copy connection link", self.copy_link, True, None),
            ("New PIN", self.new_pin, True, None),
            ("Pause sharing", self.toggle_pause, True, self.server.paused),
            ("Quit ScreenLink", self.quit, True, None),
        ]

    def _menu(self):
        import pystray
        items = []
        for i, (label, action, enabled, checked) in enumerate(self.menu_items()):
            if i == 2:
                items.append(pystray.Menu.SEPARATOR)
            kwargs = {"enabled": enabled, "default": label == "Open dashboard"}
            if checked is not None:
                kwargs["checked"] = (lambda _item, c=checked: c)
            items.append(pystray.MenuItem(label, action or (lambda *_: None), **kwargs))
        return pystray.Menu(*items)

    def refresh(self) -> None:
        if self.icon:
            self.icon.icon = make_icon(paused=self.server.paused)
            self.icon.title = self.title()
            self.icon.menu = self._menu()
            self.icon.update_menu()

    def notify(self, text: str) -> None:
        if self.icon and getattr(self.icon, "HAS_NOTIFICATION", False):
            try:
                self.icon.notify(text, "ScreenLink")
            except Exception:
                log.debug("notification failed", exc_info=True)

    def _on_event(self, event: str, session) -> None:
        if event == "connected":
            self.notify(f"{session.device} connected")
        self.refresh()

    def run(self) -> None:
        """Blocks until Quit. Raises RuntimeError if no tray is available."""
        try:
            import pystray
        except Exception as e:  # no display, no backend, not installed
            raise RuntimeError(f"no system tray available ({e})") from e
        self.icon = pystray.Icon("screenlink", make_icon(), self.title(), self._menu())
        self.icon.run()


def run_server_in_thread(app, host: str, port: int,
                         ssl_context) -> tuple[asyncio.AbstractEventLoop, Callable]:
    """Start the aiohttp app on a background thread. Returns (loop, stop)."""
    from aiohttp import web

    loop = asyncio.new_event_loop()
    ready = threading.Event()
    runner = web.AppRunner(app)
    errors: list[BaseException] = []

    def serve():
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(runner.setup())
            loop.run_until_complete(web.TCPSite(runner, host, port, ssl_context=ssl_context).start())
        except BaseException as e:
            errors.append(e)
            ready.set()
            return
        ready.set()
        loop.run_forever()
        loop.run_until_complete(runner.cleanup())
        loop.close()

    thread = threading.Thread(target=serve, name="screenlink-server", daemon=True)
    thread.start()
    ready.wait()
    if errors:
        raise errors[0]

    def stop():
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)

    return loop, stop
