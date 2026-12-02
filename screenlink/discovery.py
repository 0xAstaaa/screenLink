"""Announce the host on the local network with mDNS (Bonjour/Avahi).

Receivers can then open http://screenlink.local:8765 instead of typing an IP
address. Windows 10+, macOS, iOS, Android and most Linux desktops resolve
`.local` names. If anything goes wrong we just log it: the IP link still works.
"""

from __future__ import annotations

import logging
import socket

log = logging.getLogger(__name__)
SERVICE_TYPE = "_http._tcp.local."


def build_service_info(name: str, ip: str, port: int, https: bool):
    from zeroconf import ServiceInfo

    return ServiceInfo(
        SERVICE_TYPE,
        f"ScreenLink ({name}).{SERVICE_TYPE}",
        addresses=[socket.inet_aton(ip)],
        port=port,
        properties={"path": "/", "app": "screenlink", "scheme": "https" if https else "http"},
        server=f"{name}.local.",
    )


class Advertiser:
    def __init__(self, name: str, ip: str, port: int, https: bool):
        self.name, self.ip, self.port, self.https = name, ip, port, https
        self._zc = None
        self._info = None
        self.active = False

    @property
    def url(self) -> str:
        scheme = "https" if self.https else "http"
        return f"{scheme}://{self.name}.local:{self.port}"

    async def start(self) -> bool:
        if self.ip.startswith("127."):
            log.info("No LAN address found; skipping %s.local announcement", self.name)
            return False
        try:
            from zeroconf import IPVersion
            from zeroconf.asyncio import AsyncZeroconf

            self._info = build_service_info(self.name, self.ip, self.port, self.https)
            self._zc = AsyncZeroconf(interfaces=[self.ip], ip_version=IPVersion.V4Only)
            await self._zc.async_register_service(self._info, allow_name_change=True)
            self.active = True
            log.info("Announced on the network as %s", self.url)
        except Exception as exc:  # zeroconf missing, no multicast, name clash...
            log.warning("Could not announce %s.local (%s); use the IP address link instead.", self.name, exc)
            await self.stop()
        return self.active

    async def stop(self) -> None:
        if self._zc is None:
            return
        try:
            if self.active and self._info is not None:
                await self._zc.async_unregister_service(self._info)
            await self._zc.async_close()
        except Exception:
            pass
        self._zc = None
        self.active = False
