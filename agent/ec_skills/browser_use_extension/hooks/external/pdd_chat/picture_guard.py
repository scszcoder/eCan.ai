"""What a buyer's picture link may reach, and what counts as a picture.

The link comes out of the buyer's message, so it is not trusted: it may name the
merchant's own PC or network (directly, through DNS, or by a redirect), and it may
answer with something that is no picture at all.
"""
from __future__ import annotations

import base64
import errno
import io
import ipaddress
import socket
from typing import Any, Optional, Set

from utils.logger_helper import logger_helper as logger

# Proxies and VPNs in fake-IP mode answer every DNS query with an address from here
# and connect to the real host themselves, so the address says nothing about where the
# request ends up. It is accepted only for names under Pinduoduo's own domains, which
# a buyer cannot point at the merchant's network. (Not a list of picture hosts: with
# ordinary DNS any host on a public address is fine.)
_FAKE_IP = ipaddress.ip_network("198.18.0.0/15")
_PDD_DOMAINS = ("pddugc.com", "pddpic.com", "pinduoduo.com", "yangkeduo.com")

_IPV6_UNICAST = ipaddress.ip_network("2000::/3")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")      # an IPv4 address as IPv6-only networks see it

# The kinds the model steps accept (browser_node/multimodal.py). MPO is a phone's
# JPEG with a second picture (depth, HDR) behind the first.
_MIME = {"JPEG": "image/jpeg", "MPO": "image/jpeg", "PNG": "image/png", "GIF": "image/gif", "WEBP": "image/webp"}
_MAX_DECODED_PIXELS = 50_000_000                   # a small file can unpack to gigabytes


def is_public(address: str) -> bool:
    """Whether *address* is on the internet, not this PC, its network or a reserved range."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.version == 6:
        if ip not in _NAT64:
            return ip.is_global and ip in _IPV6_UNICAST
        ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast


def public_only_connector() -> Any:
    """An aiohttp connector that opens no socket to a non-public address. The check
    is on the address being connected to, so it covers literal addresses, host names
    (with no second lookup to disagree with the first) and every redirect."""
    import aiohttp

    fake_ips: Set[str] = set()                     # what Pinduoduo's own names resolved to in _FAKE_IP

    class Resolver(aiohttp.ThreadedResolver):
        async def resolve(self, host: str, port: int = 0, family: Any = socket.AF_INET) -> Any:
            found = await super().resolve(host, port, family)
            if host.lower().rstrip(".").endswith(tuple("." + d for d in _PDD_DOMAINS)):
                fake_ips.update(r["host"] for r in found
                                if r["family"] == socket.AF_INET and ipaddress.ip_address(r["host"]) in _FAKE_IP)
            return found

    def open_socket(addr_info: Any) -> socket.socket:
        family, kind, proto, _, sockaddr = addr_info
        address = str(sockaddr[0])
        if not is_public(address) and address not in fake_ips:
            logger.warning(f"[PDD-WS] picture request to non-public address {address} refused")
            raise OSError(errno.EACCES, "non-public address refused")
        return socket.socket(family=family, type=kind, proto=proto)

    return aiohttp.TCPConnector(resolver=Resolver(), socket_factory=open_socket)


def verified_picture(data_uri: str) -> Optional[str]:
    """*data_uri* labelled with what its bytes really are, or None if they are not a
    whole picture of a kind the model accepts. Decodes it: call off the event loop."""
    from PIL import Image

    encoded = data_uri.partition(",")[2]
    try:
        with Image.open(io.BytesIO(base64.b64decode(encoded)), formats=("JPEG", "PNG", "GIF", "WEBP")) as im:
            mime = _MIME[im.format]
            im.draft("RGB", (1, 1))                # JPEG only: decode at 1/8 size, enough to prove it whole
            if im.width * im.height > _MAX_DECODED_PIXELS:
                return None
            im.load()
    except Exception as exc:
        logger.debug(f"[PDD-WS] picture not decodable: {type(exc).__name__}: {exc}")
        return None
    return f"data:{mime};base64,{encoded}"
