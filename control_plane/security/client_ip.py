"""Which address a request really came from (ARCHITECTURE §9.2).

Rate limits key on this, so it must not be settable by the caller. Two sources
are believed, and only from a peer that proves itself:

* ``X-Client-IP`` when ``X-Proxy-Auth`` carries ``PROXY_SECRET`` - the
  dashboard's server-side proxy;
* ``X-Forwarded-For`` when the TCP peer is in ``TRUSTED_PROXIES`` - Caddy.

Anything else is the TCP peer itself.
"""

from __future__ import annotations

import ipaddress
import logging
from collections.abc import Iterable, Mapping

from control_plane.security.service import secret_matches

logger = logging.getLogger(__name__)


def _parse(raw: str | None) -> str | None:
    try:
        return str(ipaddress.ip_address((raw or "").strip()))
    except ValueError:
        return None


def _is_trusted(peer: str | None, trusted: Iterable[str]) -> bool:
    address = _parse(peer)
    if address is None:
        return False
    for entry in trusted:
        try:
            if ipaddress.ip_address(address) in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            logger.error("TRUSTED_PROXIES entry %r is not an address or CIDR range", entry)
    return False


def resolve_client_ip(
    headers: Mapping[str, str],
    peer: str | None,
    *,
    proxy_secret: str | None,
    trusted_proxies: Iterable[str],
) -> str | None:
    if secret_matches(headers.get("x-proxy-auth"), proxy_secret):
        if forwarded := _parse(headers.get("x-client-ip")):
            return forwarded

    if _is_trusted(peer, trusted_proxies):
        # The last entry is the one the trusted proxy added itself; earlier
        # ones arrive from the client and can say anything.
        if forwarded := _parse(headers.get("x-forwarded-for", "").rpartition(",")[2]):
            return forwarded

    return peer
