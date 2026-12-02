"""Command line entry point: `python -m screenlink`."""

from __future__ import annotations

import argparse
import logging
import sys

from aiohttp import web

from . import __version__
from .capture import MssSource, TestPatternSource
from .input_control import try_create
from .pairing import Pairing, lan_ip, terminal_qr
from .server import ScreenLinkServer, StreamSettings


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="screenlink",
        description="Use another laptop (any OS, just a browser) as a screen for this one.")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--bind", default="0.0.0.0", help="address to listen on (default: all)")
    p.add_argument("--monitor", type=int, default=None,
                   help="monitor to share by default (see --list-monitors; default: last one)")
    p.add_argument("--fps", type=int, default=30)
    p.add_argument("--quality", type=int, default=70, help="JPEG quality 1-95")
    p.add_argument("--max-width", type=int, default=1920,
                   help="downscale frames wider than this (0 = never)")
    p.add_argument("--pin", default=None, help="fixed 6-digit PIN (default: random)")
    p.add_argument("--allow-input", action="store_true",
                   help="let receivers control this machine's mouse/keyboard")
    p.add_argument("--source", choices=["screen", "test"], default="screen",
                   help="'test' streams an animated pattern instead of the real screen")
    p.add_argument("--list-monitors", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")

    source = TestPatternSource() if args.source == "test" else MssSource()
    monitors = source.monitors()

    if args.list_monitors:
        for m in monitors:
            print(f"  monitor {m.index}: {m.width}x{m.height} at ({m.left},{m.top})")
        return 0
    if not monitors:
        print("No monitors found.", file=sys.stderr)
        return 1

    pairing = Pairing(pin=args.pin)
    settings = StreamSettings(
        fps=args.fps, quality=max(1, min(95, args.quality)),
        max_width=args.max_width or None, default_monitor=args.monitor,
        allow_input=args.allow_input)
    controller = try_create() if args.source == "screen" else None
    server = ScreenLinkServer(source, pairing, settings, controller)

    url = f"http://{lan_ip()}:{args.port}/#pin={pairing.pin}"
    print()
    print("  ScreenLink is running.")
    print("  Monitors:", ", ".join(f"{m.index}={m.width}x{m.height}" for m in monitors))
    print()
    print("  On the other laptop, open this in a browser (or scan the QR code):")
    print(f"     {url}")
    print(f"  PIN: {pairing.pin}")
    print(terminal_qr(url))
    if args.allow_input:
        print("  Input from receivers is ENABLED.")
    print("  Press Ctrl+C to stop.\n")

    web.run_app(server.build_app(), host=args.bind, port=args.port, print=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
