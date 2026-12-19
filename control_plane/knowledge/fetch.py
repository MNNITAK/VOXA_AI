"""Reading one public web page (§11.2 B1).

The rules are those of :mod:`core.utils.outbound`: HTTPS, every DNS answer must
be public, and the connection goes to the address that was checked. Here they are
applied again to every redirect.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import httpx

from core.utils import outbound
from core.utils.outbound import UnsafeURL

TIMEOUT_S = 20.0
MAX_REDIRECTS = 5
_HEADERS = {
    "User-Agent": "VoxaKnowledge/1.0",
    "Accept": "text/html,application/pdf,text/plain,text/markdown;q=0.9,*/*;q=0.1",
    # A compressed body could expand past the limit.
    "Accept-Encoding": "identity",
}


class FetchFailed(Exception):
    """The message is for the owner."""

    def __init__(self, message: str, *, again: bool = False) -> None:
        super().__init__(message)
        #: Trying again in a moment may help.
        self.again = again


@dataclass(frozen=True)
class Page:
    url: str
    content: bytes
    content_type: str


def normalise(url: str) -> str:
    """What somebody typed as an address we may read. Raises :class:`UnsafeURL`."""
    url = url.strip().partition("#")[0]
    scheme, found, rest = url.partition("://")
    if not found:
        url = f"https://{url}"
    elif scheme.lower() == "http":
        url = f"https://{rest}"
    parsed = outbound.check_url(url)
    if parsed.port not in (None, 443):
        raise UnsafeURL("The URL must not name a port.")
    return str(parsed)


async def fetch(url: str, *, max_bytes: int) -> Page:
    """Raises :class:`UnsafeURL` or :class:`FetchFailed`."""
    try:
        async with asyncio.timeout(TIMEOUT_S):
            for _ in range(MAX_REDIRECTS + 1):
                url = normalise(url)
                answer = await _get(url, max_bytes)
                if isinstance(answer, Page):
                    return answer
                url = answer
    except TimeoutError:
        raise FetchFailed("The website took too long to answer.", again=True) from None
    except httpx.InvalidURL:
        raise FetchFailed("The page forwards to an address that cannot be read.") from None
    except httpx.HTTPError:
        raise FetchFailed("The website could not be reached.", again=True) from None
    raise FetchFailed("The page forwards too many times.")


async def _get(url: str, max_bytes: int) -> Page | str:
    """The page, or where it redirects to."""
    parsed = httpx.URL(url)
    address = await outbound.resolve_public(parsed)
    async with (
        httpx.AsyncClient(
            transport=outbound._transport, follow_redirects=False, trust_env=False, timeout=TIMEOUT_S
        ) as client,
        client.stream(
            "GET",
            parsed.copy_with(host=address),
            headers={**_HEADERS, "Host": parsed.netloc.decode("ascii")},
            # The certificate is checked against the real name, not the address.
            extensions={"sni_hostname": parsed.raw_host.decode("ascii").strip("[]")},
        ) as response,
    ):
        if response.status_code in (301, 302, 303, 307, 308) and (to := response.headers.get("location")):
            return str(parsed.join(to))
        if response.status_code != 200:
            raise FetchFailed(
                f"The website answered with an error ({response.status_code}).",
                again=response.status_code == 429 or response.status_code >= 500,
            )
        if response.headers.get("content-encoding", "identity").lower() not in ("", "identity"):
            raise FetchFailed("The website sent the page in a form that cannot be read.")
        content = bytearray()
        async for part in response.aiter_raw():
            content += part
            if len(content) > max_bytes:
                raise FetchFailed(f"The page is larger than {max_bytes // (1024 * 1024)} MB.")
        return Page(url, bytes(content), response.headers.get("content-type", ""))
