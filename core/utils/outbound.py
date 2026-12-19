"""HTTP requests to URLs a user typed in, without SSRF (ARCHITECTURE §8).

A user-supplied URL can name an internal service, or a public name whose DNS
answer changes between the check and the connection. So: HTTPS only, resolve
**once**, refuse unless *every* answer is a public address, then connect to the
address that was checked while TLS still verifies the original host name. No
redirects, no proxy from the environment, and the time and size are bounded.

The one implementation: agent webhook tools use it in the worker, the
``webhook`` connector (F4) and event deliveries (F5) in the control plane.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

TIMEOUT_S = 10.0
MAX_RESPONSE_BYTES = 1_000_000
MAX_URL_LENGTH = 2_000

#: ``host, port -> addresses``. Replaced in tests.
Resolver = Callable[[str, int], Awaitable[list[str]]]

#: Ours to set. A caller's ``Host`` would pick another site behind the same address.
_OWN_HEADERS = {"host", "content-length", "transfer-encoding", "connection", "accept-encoding"}

#: Ranges that embed an IPv4 address, so a public-looking IPv6 answer could
#: still reach a private IPv4 one through a gateway.
_EMBEDDING = tuple(
    ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32")
)

#: Retired ranges that ``is_global`` calls public: site-local IPv6, which old
#: networks still route internally, and the 6to4 relay anycast addresses.
_RETIRED = tuple(ipaddress.ip_network(n) for n in ("fec0::/10", "192.88.99.0/24"))

#: Replaces the network in tests.
_transport: httpx.AsyncBaseTransport | None = None


class UnsafeURL(ValueError):
    """The URL may not be called. The message is safe to show its owner."""


class ResponseTooLarge(Exception):
    """The endpoint answered with more than :data:`MAX_RESPONSE_BYTES`."""


def is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.partition("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return is_public(str(ip.ipv4_mapped))
        if any(ip in network for network in _EMBEDDING):
            return False
    if any(ip in network for network in _RETIRED):
        return False
    # ``is_global`` is False for private, loopback, link-local (cloud metadata),
    # CGNAT, documentation and reserved ranges.
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def check_url(url: str) -> httpx.URL:
    """Parse and check everything that needs no DNS."""
    if len(url) > MAX_URL_LENGTH:
        raise UnsafeURL("The URL is too long.")
    try:
        parsed = httpx.URL(url.strip())
    except (httpx.InvalidURL, UnicodeError, TypeError) as exc:
        raise UnsafeURL("That is not a valid URL.") from exc
    if parsed.scheme != "https":
        raise UnsafeURL("The URL must start with https://.")
    if not parsed.host:
        raise UnsafeURL("The URL has no host name.")
    if parsed.userinfo:
        raise UnsafeURL("The URL must not contain a user name or password.")
    if parsed.fragment:
        raise UnsafeURL("The URL must not contain a #fragment.")
    return parsed


async def _system_resolver(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


async def resolve_public(url: httpx.URL, resolver: Resolver | None = None) -> str:
    """One public address of the URL's host, or :class:`UnsafeURL`."""
    host = url.host.strip("[]")
    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        try:
            addresses = await (resolver or _system_resolver)(url.raw_host.decode("ascii"), url.port or 443)
        except (OSError, UnicodeError) as exc:
            raise UnsafeURL("The host name could not be found.") from exc
    # One private answer is enough to refuse: a mixed answer is how rebinding starts.
    if not addresses or not all(is_public(a) for a in addresses):
        raise UnsafeURL("The URL must point to a public internet address.")
    return addresses[0]


@dataclass(frozen=True)
class Response:
    status: int
    content: bytes
    content_type: str


async def post(
    url: str,
    *,
    body: bytes,
    headers: dict[str, str],
    resolver: Resolver | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_s: float = TIMEOUT_S,
) -> Response:
    """POST ``body`` to a user-supplied URL, pinned to the address that was checked.

    Raises :class:`UnsafeURL`, :class:`ResponseTooLarge`, ``TimeoutError`` or
    ``httpx.HTTPError``. ``transport`` replaces the network in tests.
    """
    parsed = check_url(url)
    async with asyncio.timeout(timeout_s):
        address = await resolve_public(parsed, resolver)
        pinned = parsed.copy_with(host=address)
        host_header = parsed.netloc.decode("ascii")
        async with httpx.AsyncClient(
            transport=transport or _transport, follow_redirects=False, trust_env=False, timeout=timeout_s
        ) as client:
            request = client.build_request(
                "POST",
                pinned,
                content=body,
                # ``identity``: a compressed body could expand past the cap.
                headers={
                    **{k: v for k, v in headers.items() if k.strip().lower() not in _OWN_HEADERS},
                    "Host": host_header,
                    "Accept-Encoding": "identity",
                },
                # The certificate is checked against the real name, not the address.
                extensions={"sni_hostname": parsed.raw_host.decode("ascii").strip("[]")},
            )
            response = await client.send(request, stream=True)
            try:
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_raw():
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise ResponseTooLarge
                    chunks.append(chunk)
            finally:
                await response.aclose()
    return Response(response.status_code, b"".join(chunks), response.headers.get("content-type", ""))


def sign(secret: str, timestamp: int, body: bytes) -> dict[str, str]:
    """Headers that prove a request came from us: HMAC-SHA256 over ``"{t}.{body}"`` (§8)."""
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return {"X-Voxa-Timestamp": str(timestamp), "X-Voxa-Signature": f"v1={digest}"}
