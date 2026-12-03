"""File transfer between receivers and the host.

Receiver -> host: the browser uploads to /api/upload with its session key, and
the file is saved in the downloads folder (never overwriting anything).
Host -> receiver: the dashboard uploads a file, the receiver gets an offer and
downloads it from /api/files/<id> with its session key.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

MAX_FILE = 4 * 1024 ** 3        # 4 GB per file
OFFER_TTL = 15 * 60             # seconds an offered file stays downloadable
CHUNK = 1 << 20

_BAD = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
             *(f"LPT{i}" for i in range(1, 10))}


def safe_name(name: str) -> str:
    """A file name that is safe on Windows, macOS and Linux (no paths, no tricks)."""
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = _BAD.sub("_", name).strip().strip(".")
    stem = name.split(".", 1)[0].upper()
    if not name or stem in _RESERVED:
        name = f"file_{name}" if name else "file"
    if len(name) > 180:
        base, dot, ext = name.rpartition(".")
        name = (base[:170] + dot + ext[:9]) if dot and len(ext) < 10 else name[:180]
    return name


def unique_path(folder: Path, name: str) -> Path:
    path = folder / name
    if not path.exists():
        return path
    base, dot, ext = name.rpartition(".")
    if not dot or not base:
        base, ext = name, ""
    for i in range(2, 10_000):
        candidate = folder / (f"{base} ({i}).{ext}" if ext else f"{base} ({i})")
        if not candidate.exists():
            return candidate
    raise OSError("too many files with the same name")


def default_downloads() -> Path:
    home = Path.home()
    downloads = home / "Downloads"
    return (downloads if downloads.is_dir() else home) / "ScreenLink"


def open_folder(path: Path) -> None:
    if sys.platform == "win32":
        os.startfile(path)  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    elif shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", str(path)])


@dataclass
class Received:
    name: str
    size: int
    device: str
    at: float

    def to_dict(self) -> dict:
        return {"name": self.name, "size": self.size, "device": self.device, "at": round(self.at)}


@dataclass
class Offer:
    id: str
    name: str
    size: int
    path: Path
    session_id: int
    expires: float


class FileStore:
    def __init__(self, folder: Path | None = None):
        self.folder = folder or default_downloads()
        self.received: list[Received] = []
        self.offers: dict[str, Offer] = {}
        self._tmp = Path(tempfile.mkdtemp(prefix="screenlink-"))

    async def save_upload(self, name: str, chunks, device: str) -> Received:
        """Write an incoming stream (async iterator of bytes) to the downloads folder."""
        self.folder.mkdir(parents=True, exist_ok=True)
        final = unique_path(self.folder, safe_name(name))
        part = final.with_name(final.name + ".part")
        size = 0
        try:
            with open(part, "xb") as f:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > MAX_FILE:
                        raise ValueError("file too large")
                    f.write(chunk)
            final = unique_path(self.folder, final.name)  # in case it appeared meanwhile
            os.replace(part, final)
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        item = Received(final.name, size, device, time.time())
        self.received.insert(0, item)
        del self.received[20:]
        return item

    async def add_offer(self, name: str, chunks, session_id: int) -> Offer:
        self.expire()
        oid = secrets.token_urlsafe(12)
        path = self._tmp / oid
        size = 0
        with open(path, "wb") as f:
            async for chunk in chunks:
                size += len(chunk)
                if size > MAX_FILE:
                    f.close()
                    path.unlink(missing_ok=True)
                    raise ValueError("file too large")
                f.write(chunk)
        offer = Offer(oid, safe_name(name), size, path, session_id, time.time() + OFFER_TTL)
        self.offers[oid] = offer
        return offer

    def get_offer(self, oid: str, session_id: int) -> Offer | None:
        self.expire()
        offer = self.offers.get(oid)
        return offer if offer and offer.session_id == session_id else None

    def drop_session(self, session_id: int) -> None:
        for oid in [o.id for o in self.offers.values() if o.session_id == session_id]:
            self.offers.pop(oid).path.unlink(missing_ok=True)

    def expire(self) -> None:
        now = time.time()
        for oid in [o.id for o in self.offers.values() if o.expires < now]:
            self.offers.pop(oid).path.unlink(missing_ok=True)

    def close(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)
