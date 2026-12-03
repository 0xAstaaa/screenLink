"""Trusted devices: receivers that paired once can reconnect without the PIN.

After a correct PIN the host gives the receiver a random token. Only a hash of
it is stored, in devices.json next to the HTTPS certificate. Forgetting a
device on the dashboard deletes it, and its token stops working at once.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from dataclasses import asdict, dataclass
from pathlib import Path

MAX_DEVICES = 50


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class Device:
    id: str
    name: str
    token_hash: str
    created: float
    last_seen: float

    def public(self) -> dict:
        return {"id": self.id, "name": self.name, "created": round(self.created),
                "lastSeen": round(self.last_seen)}


class TrustedDevices:
    def __init__(self, path: Path | None = None):
        self.path = path  # None keeps everything in memory (tests, --no-remember)
        self._devices: dict[str, Device] = {}
        self._load()

    def _load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text())
            for d in data.get("devices", []):
                dev = Device(**{k: d[k] for k in Device.__dataclass_fields__})
                self._devices[dev.id] = dev
        except (OSError, ValueError, KeyError, TypeError):
            self._devices = {}  # a damaged file only means pairing again

    def _save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"devices": [asdict(d) for d in self._devices.values()]}, indent=1))
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.path)

    def issue(self, name: str) -> tuple[Device, str]:
        """Trust a new device; returns it and its token (shown only this once)."""
        if len(self._devices) >= MAX_DEVICES:  # drop the least recently used
            oldest = min(self._devices.values(), key=lambda d: d.last_seen)
            del self._devices[oldest.id]
        token = secrets.token_urlsafe(32)
        now = time.time()
        dev = Device(secrets.token_hex(6), name[:60] or "Browser", _hash(token), now, now)
        self._devices[dev.id] = dev
        self._save()
        return dev, token

    def check(self, token: str) -> Device | None:
        if not isinstance(token, str) or not token:
            return None
        h = _hash(token)
        for dev in self._devices.values():
            if secrets.compare_digest(dev.token_hash, h):
                dev.last_seen = time.time()
                self._save()
                return dev
        return None

    def forget(self, device_id: str) -> bool:
        if self._devices.pop(device_id, None) is None:
            return False
        self._save()
        return True

    def clear(self) -> None:
        self._devices.clear()
        self._save()

    def list(self) -> list[Device]:
        return sorted(self._devices.values(), key=lambda d: d.last_seen, reverse=True)
