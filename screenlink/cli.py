"""Command line interface (used by `python -m screenlink` and the `screenlink` command)."""

from __future__ import annotations

import argparse
import logging
import re
import sys
import webbrowser
from pathlib import Path

from aiohttp import web

from . import __version__
from .capture import MssSource, TestPatternSource
from .clipboard import MemoryClipboard, detect, install_hint
from .devices import TrustedDevices
from .discovery import Advertiser
from .files import FileStore
from .input_control import try_create
from .pairing import Pairing, lan_ip, terminal_qr
from .server import ScreenLinkServer, StreamSettings
from .video import SPECS, pick_encoder


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="screenlink",
        description="Use another laptop (any OS, just a browser) as a screen for this one.")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--bind", default="0.0.0.0", help="address to listen on (default: all)")
    p.add_argument("--monitor", type=int, default=None,
                   help="monitor to share by default (see --list-monitors; default: last one)")
    p.add_argument("--fps", type=int, default=60, help="max frames per second (5-60)")
    p.add_argument("--quality", type=int, default=75, help="JPEG quality 20-95")
    p.add_argument("--codec", choices=["auto", "h264", "jpeg"], default="auto",
                   help="video codec: H.264 when the receiver supports it (auto), or always JPEG tiles")
    p.add_argument("--encoder", choices=["auto", *SPECS], default="auto",
                   help="H.264 encoder (default: a hardware encoder if one works, else x264)")
    p.add_argument("--no-adaptive", action="store_true",
                   help="keep quality fixed instead of lowering it when the network is slow")
    p.add_argument("--max-width", type=int, default=1920,
                   help="downscale frames wider than this (0 = never)")
    p.add_argument("--pin", default=None, help="fixed 6-digit PIN (default: random)")
    p.add_argument("--webrtc", action="store_true",
                   help="offer WebRTC (UDP) video, smoother on busy Wi-Fi (falls back to the WebSocket)")
    p.add_argument("--audio", action="store_true",
                   help="stream this laptop's sound to receivers (they turn it on with the speaker button)")
    p.add_argument("--audio-device", metavar="NAME", default=None,
                   help="record this device instead of the speakers (on macOS: a loopback such as BlackHole)")
    p.add_argument("--tray", action="store_true",
                   help="run with an icon in the system tray (PIN, dashboard, pause, quit)")
    p.add_argument("--files", action="store_true",
                   help="let receivers send files here, and send files to them from the dashboard")
    p.add_argument("--downloads", metavar="DIR", default=None,
                   help="where received files go (default: Downloads/ScreenLink)")
    p.add_argument("--forget-devices", action="store_true",
                   help="stop trusting every remembered device (they need the PIN again)")
    p.add_argument("--clipboard", action="store_true",
                   help="sync copied text between this laptop and receivers")
    p.add_argument("--allow-input", action="store_true",
                   help="give every new receiver mouse/keyboard control "
                        "(otherwise allow devices one by one on the dashboard)")
    p.add_argument("--capture", choices=["auto", "x11", "portal"], default="auto",
                   help="screen capture: 'portal' = Wayland (PipeWire), 'x11' = mss (Windows, macOS, X11); "
                        "auto picks portal on Wayland")
    p.add_argument("--source", choices=["screen", "test"], default="screen",
                   help="'test' streams an animated pattern instead of the real screen")
    p.add_argument("--https", action="store_true",
                   help="encrypt the connection with a self-signed certificate (browsers warn once)")
    p.add_argument("--name", default="screenlink",
                   help="network name: receivers can open http://NAME.local:PORT (default: screenlink)")
    p.add_argument("--no-mdns", action="store_true", help="don't announce NAME.local on the network")
    p.add_argument("--no-browser", action="store_true",
                   help="don't open the host dashboard in a browser on start")
    p.add_argument("--list-monitors", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p.parse_args(argv)


def _screen_source(capture: str):
    """mss everywhere except Wayland, where only the desktop portal can see the whole screen."""
    from . import wayland
    use_portal = capture == "portal" or (capture == "auto" and wayland.is_wayland_session())
    if not use_portal:
        return MssSource()
    missing = wayland.missing_requirements()
    if missing:
        msg = "Wayland screen capture needs " + ", ".join(missing) + "."
        if capture == "portal":
            print(f"  {msg}", file=sys.stderr)
            return None
        print(f"  {msg}\n  Falling back to X11 capture, which only shows X11 apps on Wayland.",
              file=sys.stderr)
        return MssSource()
    try:
        return wayland.PortalSource()
    except Exception as e:
        print(f"  Wayland screen capture failed: {e}", file=sys.stderr)
        return None


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")

    source = TestPatternSource() if args.source == "test" else _screen_source(args.capture)
    if source is None:
        return 1
    monitors = source.monitors()

    if args.list_monitors:
        for m in monitors:
            print(f"  monitor {m.index}: {m.width}x{m.height} at ({m.left},{m.top})")
        return 0
    if not monitors:
        print("No monitors found.", file=sys.stderr)
        return 1

    name = args.name.lower()
    if not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", name):
        print("--name may only use letters, digits and hyphens.", file=sys.stderr)
        return 2

    pairing = Pairing(pin=args.pin)
    settings = StreamSettings(
        fps=max(5, min(60, args.fps)), quality=max(20, min(95, args.quality)),
        max_width=args.max_width or None, default_monitor=args.monitor,
        allow_input=args.allow_input, adaptive=not args.no_adaptive, codec=args.codec)
    controller = try_create() if args.source == "screen" else None
    video_spec = None if args.codec == "jpeg" else pick_encoder(args.encoder)
    clipboard = None
    if args.clipboard:
        clipboard = detect() if args.source == "screen" else MemoryClipboard()
        if clipboard is None:
            print(f"  Clipboard sync is unavailable: {install_hint()}.", file=sys.stderr)
    webrtc = False
    if args.webrtc:
        from .webrtc import available as webrtc_available
        webrtc = webrtc_available()
        if not webrtc:
            print("  WebRTC needs aiortc: pip install aiortc", file=sys.stderr)
    audio = None
    if args.audio:
        from .audio import AudioHub, LoopbackSource, ToneSource
        if args.source == "test" and not args.audio_device:
            audio = AudioHub(ToneSource)
        else:
            audio = AudioHub(lambda: LoopbackSource(args.audio_device))
    files = FileStore(Path(args.downloads).expanduser() if args.downloads else None) if args.files else None
    from .tls import config_dir
    devices = TrustedDevices(config_dir() / "devices.json")
    if args.forget_devices:
        devices.clear()
        print("  Forgot all trusted devices.")
    server = ScreenLinkServer(source, pairing, settings, controller, video_spec=video_spec,
                              clipboard=clipboard, webrtc=webrtc, audio=audio,
                              files=files, devices=devices)
    server.port = args.port
    ssl_context = None
    if args.https:
        from .tls import ensure_certificate, server_context
        cert, key, server.fingerprint = ensure_certificate(hostname=name)
        ssl_context = server_context(cert, key)
        server.scheme = "https"
    ip = lan_ip()
    advertiser = None if args.no_mdns else Advertiser(name, ip, args.port, args.https)
    server.advertiser = advertiser
    dashboard = f"{server.scheme}://127.0.0.1:{args.port}/host"

    url = f"{server.scheme}://{ip}:{args.port}/#pin={pairing.pin}"
    print()
    print("  ScreenLink is running.")
    print("  Monitors:", ", ".join(f"{m.index}={m.width}x{m.height}" for m in monitors))
    print()
    print("  On the other laptop, open this in a browser (or scan the QR code):")
    print(f"     {url}")
    if advertiser:
        print(f"  or simply: {advertiser.url}")
    print(f"  PIN: {pairing.pin}")
    print(terminal_qr(url))
    if video_spec:
        print(f"  Video: H.264 with {video_spec.label}")
        if not args.https:
            print("     Add --https to use it: browsers only decode video on secure pages.")
            print("     Until then receivers get JPEG tiles.")
    elif args.codec == "jpeg":
        print("  Video: JPEG tiles")
    else:
        print("  Video: JPEG tiles (for H.264 install PyAV: pip install av)")
    if server.fingerprint:
        print("  HTTPS is on. The browser will warn that the certificate is self-signed;")
        print("  it's safe to continue if this fingerprint matches what the browser shows:")
        print(f"     SHA-256 {server.fingerprint}")
    print(f"  Dashboard (this laptop only): {dashboard}")
    if args.allow_input:
        print("  Input from receivers is ENABLED.")
    if clipboard:
        print(f"  Clipboard sync is on ({clipboard.name}).")
    if webrtc:
        print("  WebRTC is on: receivers get the picture over UDP when their browser allows it.")
    if audio:
        what = "a test tone" if args.source == "test" and not args.audio_device else \
            (args.audio_device or "this laptop's speakers")
        codecs = " or ".join({"opus": "Opus", "pcm": "PCM"}[c] for c in audio.codecs())
        print(f"  Sound: streaming {what} ({codecs}) to receivers that switch it on.")
    if files:
        print(f"  File transfer is on. Received files go to {files.folder}")
    print("  Press Ctrl+C to stop.\n")

    app = server.build_app()
    if advertiser:
        async def announce(_app):
            await advertiser.start()

        async def unannounce(_app):
            await advertiser.stop()
        app.on_startup.append(announce)
        app.on_cleanup.append(unannounce)
    if not args.no_browser:
        async def open_dashboard(_app):
            try:
                webbrowser.open(dashboard)
            except Exception:
                pass
        app.on_startup.append(open_dashboard)
    if args.tray:
        return _run_with_tray(server, app, args, ssl_context, dashboard)
    web.run_app(app, host=args.bind, port=args.port, ssl_context=ssl_context, print=None)
    return 0


def _run_with_tray(server, app, args, ssl_context, dashboard: str) -> int:
    import threading

    from .dashboard import receiver_url
    from .tray import TrayApp, run_server_in_thread

    loop, stop = run_server_in_thread(app, args.bind, args.port, ssl_context)
    done = threading.Event()
    tray = TrayApp(server, loop, dashboard, lambda: receiver_url(server), done.set)
    try:
        try:
            print("  ScreenLink is in the system tray. Use its menu to quit.")
            print(f"  No icon? (GNOME needs the AppIndicator extension.) Use {dashboard} and Ctrl+C here.")
            tray.run()
        except RuntimeError as e:
            print(f"  Tray icon unavailable: {e}. Running in this terminal instead.")
            while not done.wait(0.5):
                pass
    except KeyboardInterrupt:
        pass
    finally:
        stop()
    return 0

