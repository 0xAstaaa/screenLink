"""Pairing: PIN generation, brute-force protection, LAN address and QR code."""

from __future__ import annotations

import io
import secrets
import socket
import time


class Pairing:
    """Holds the session PIN and locks out clients that guess wrong too often."""

    def __init__(self, pin: str | None = None, max_failures: int = 5, lockout_seconds: float = 30.0):
        self.pin = pin or f"{secrets.randbelow(10**6):06d}"
        self.max_failures = max_failures
        self.lockout_seconds = lockout_seconds
        self._failures: dict[str, tuple[int, float]] = {}

    def is_locked(self, client: str) -> bool:
        count, last = self._failures.get(client, (0, 0.0))
        if count < self.max_failures:
            return False
        if time.monotonic() - last > self.lockout_seconds:
            self._failures.pop(client, None)
            return False
        return True

    def check(self, pin: str, client: str) -> bool:
        if self.is_locked(client):
            return False
        if secrets.compare_digest(str(pin).strip(), self.pin):
            self._failures.pop(client, None)
            return True
        count, _ = self._failures.get(client, (0, 0.0))
        self._failures[client] = (count + 1, time.monotonic())
        return False


def lan_ip() -> str:
    """Best guess at this machine's LAN address (no packets are actually sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def terminal_qr(data: str) -> str:
    """Render a QR code as text for the terminal. Empty string if qrcode is missing."""
    try:
        import qrcode
    except ImportError:
        return ""
    qr = qrcode.QRCode(border=2)
    qr.add_data(data)
    qr.make(fit=True)
    buf = io.StringIO()
    qr.print_ascii(out=buf, invert=True)
    return buf.getvalue()


def qr_svg(data: str) -> bytes:
    """QR code as a standalone SVG (black on white)."""
    import qrcode
    import qrcode.image.svg

    img = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage, border=2, box_size=10)
    return img.to_string()
