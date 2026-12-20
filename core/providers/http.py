"""Shared HTTP/WebSocket plumbing for provider adapters.

Centralising this is what keeps the adapters short and consistent: every one of
them gets the same connection pooling, the same timeout handling, and - most
importantly - the same mapping from HTTP status codes onto the
:class:`ProviderError` hierarchy that drives failover. An adapter that raised a
bare ``aiohttp.ClientError`` would look like a bug to the chain rather than a
retryable outage.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from typing import Any

import aiohttp

from core.providers.base import (
    ProviderAuthError,
    ProviderBadRequest,
    ProviderError,
    ProviderRateLimited,
    ProviderTimeout,
)

logger = logging.getLogger(__name__)

_PATH_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def path_segment(value: object, *, what: str, provider: str) -> str:
    """``value`` if it can stand in a URL path as one name, else an error.

    Model and voice ids are free text from users, and the request carries our
    API key: ``../../user?`` would call another endpoint of the vendor with it.
    Every adapter that puts one in a path has to pass it through here.
    """
    if not _PATH_SEGMENT.fullmatch(str(value)):
        raise ProviderBadRequest(f"{what} is not a valid id", provider=provider)
    return str(value)


def raise_for_status(provider: str, status: int, body: str, retry_after: str | None = None) -> None:
    """Translate an HTTP status into the right :class:`ProviderError`.

    The distinction matters: 4xx (except 408/429) means *our* request was wrong,
    so retrying it elsewhere wastes a turn. 5xx and 429 mean the vendor is
    struggling, which is exactly when failover earns its keep.
    """
    if status < 300:
        return
    if status < 400:  # only if the client does not follow them
        raise ProviderBadRequest(f"redirected ({status}), not followed", provider=provider, status=status)

    snippet = body[:400].replace("\n", " ").strip()

    if status in (401, 403):
        raise ProviderAuthError(
            f"authentication rejected ({status}): {snippet}", provider=provider, status=status
        )
    if status == 429:
        seconds = float(retry_after) if re.fullmatch(r"\d{1,6}(\.\d+)?", retry_after or "") else None
        raise ProviderRateLimited(f"rate limited: {snippet}", provider=provider, retry_after_s=seconds)
    if status == 408:
        raise ProviderTimeout(f"upstream timeout: {snippet}", provider=provider, status=status)
    if 400 <= status < 500:
        raise ProviderBadRequest(
            f"request rejected ({status}): {snippet}", provider=provider, status=status
        )
    raise ProviderError(f"upstream error ({status}): {snippet}", provider=provider, status=status)


class HTTPClient:
    """Lazily-created ``aiohttp`` session scoped to one provider instance.

    Created lazily because a provider may be instantiated at config-load time on
    a thread with no running event loop; ``aiohttp`` binds to the loop that
    creates it, so building the session in ``__init__`` is a latent bug.
    """

    def __init__(
        self,
        provider: str,
        *,
        base_url: str = "",
        headers: dict[str, str] | None = None,
        total_timeout_s: float = 30.0,
        connect_timeout_s: float = 5.0,
        follow_redirects: bool = True,
    ) -> None:
        self.provider = provider
        self.base_url = base_url.rstrip("/")
        self._headers = headers or {}
        self._follow = follow_redirects
        self._timeout = aiohttp.ClientTimeout(total=total_timeout_s, connect=connect_timeout_s)
        self._session: aiohttp.ClientSession | None = None
        self._lock = asyncio.Lock()

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            async with self._lock:
                if self._session is None or self._session.closed:
                    self._session = aiohttp.ClientSession(
                        timeout=self._timeout,
                        headers=self._headers,
                        # Keepalive matters here: re-doing TLS on every turn adds
                        # 50-150ms to time-to-first-audio on a live call, and far
                        # more when the provider is on another continent.
                        #
                        # `keepalive_timeout` is set explicitly because aiohttp
                        # defaults it to 15s, which is *shorter than a pause in a
                        # conversation*. Measured on a real call: TTS TTFB sat at
                        # ~420ms while turns were close together and jumped to
                        # 1700-2600ms after any longer gap — the cost of a fresh
                        # handshake, paid at exactly the moment the caller has
                        # just finished speaking and is waiting.
                        connector=aiohttp.TCPConnector(
                            limit=64, ttl_dns_cache=300, keepalive_timeout=120
                        ),
                    )
        return self._session

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return f"{self.base_url}/{path.lstrip('/')}"

    # -- requests ----------------------------------------------------------

    async def post_json(
        self, path: str, payload: dict[str, Any], *, headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        session = await self.session()
        try:
            async with session.post(
                self._url(path), json=payload, headers=headers, allow_redirects=self._follow
            ) as resp:
                text = await resp.text()
                raise_for_status(self.provider, resp.status, text, resp.headers.get("Retry-After"))
                return await _parse_json(text, self.provider)
        except aiohttp.ClientError as exc:
            raise ProviderError(f"connection failed: {exc}", provider=self.provider) from exc
        except asyncio.TimeoutError as exc:
            raise ProviderTimeout("request timed out", provider=self.provider) from exc

    async def get_json(
        self, path: str, *, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        session = await self.session()
        try:
            async with session.get(
                self._url(path), params=params, headers=headers, allow_redirects=self._follow
            ) as resp:
                text = await resp.text()
                raise_for_status(self.provider, resp.status, text)
                return await _parse_json(text, self.provider)
        except aiohttp.ClientError as exc:
            raise ProviderError(f"connection failed: {exc}", provider=self.provider) from exc
        except asyncio.TimeoutError as exc:
            raise ProviderTimeout("request timed out", provider=self.provider) from exc

    async def post_bytes(
        self,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        data: Any = None,
        headers: dict[str, str] | None = None,
    ) -> bytes:
        """POST returning a binary body - the TTS non-streaming path."""
        session = await self.session()
        try:
            async with session.post(
                self._url(path), json=payload, data=data, headers=headers, allow_redirects=self._follow
            ) as resp:
                if resp.status >= 300:
                    raise_for_status(self.provider, resp.status, await resp.text())
                return await resp.read()
        except aiohttp.ClientError as exc:
            raise ProviderError(f"connection failed: {exc}", provider=self.provider) from exc
        except asyncio.TimeoutError as exc:
            raise ProviderTimeout("request timed out", provider=self.provider) from exc

    async def stream_bytes(
        self,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        data: Any = None,
        headers: dict[str, str] | None = None,
        chunk_size: int = 4_096,
    ) -> AsyncIterator[bytes]:
        """POST returning a chunked binary body - the TTS streaming path."""
        session = await self.session()
        try:
            async with session.post(
                self._url(path), json=payload, data=data, headers=headers, allow_redirects=self._follow
            ) as resp:
                if resp.status >= 300:
                    raise_for_status(self.provider, resp.status, await resp.text())
                async for chunk in resp.content.iter_chunked(chunk_size):
                    if chunk:
                        yield chunk
        except aiohttp.ClientError as exc:
            raise ProviderError(f"stream failed: {exc}", provider=self.provider) from exc
        except asyncio.TimeoutError as exc:
            raise ProviderTimeout("stream timed out", provider=self.provider) from exc

    async def stream_sse(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> AsyncIterator[str]:
        """POST returning ``text/event-stream``; yields raw ``data:`` payloads.

        Used by every LLM adapter. ``[DONE]`` sentinels are filtered out here so
        adapters only see real events.
        """
        session = await self.session()
        try:
            async with session.post(
                self._url(path), json=payload, headers=headers, allow_redirects=self._follow
            ) as resp:
                if resp.status >= 300:
                    raise_for_status(
                        self.provider, resp.status, await resp.text(), resp.headers.get("Retry-After")
                    )
                async for raw in resp.content:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line or line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        return
                    yield data
        except aiohttp.ClientError as exc:
            raise ProviderError(f"stream failed: {exc}", provider=self.provider) from exc
        except asyncio.TimeoutError as exc:
            raise ProviderTimeout("stream timed out", provider=self.provider) from exc

    async def ws_connect(self, url: str, **kwargs: Any) -> aiohttp.ClientWebSocketResponse:
        """Open a WebSocket - the realtime STT path."""
        session = await self.session()
        try:
            return await session.ws_connect(url, **kwargs)
        except aiohttp.WSServerHandshakeError as exc:
            raise_for_status(self.provider, exc.status or 500, str(exc))
            raise ProviderError(f"websocket handshake failed: {exc}", provider=self.provider) from exc
        except aiohttp.ClientError as exc:
            raise ProviderError(f"websocket connect failed: {exc}", provider=self.provider) from exc

    async def aclose(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None


async def _parse_json(text: str, provider: str) -> dict[str, Any]:
    import json

    try:
        parsed = json.loads(text) if text else {}
    except json.JSONDecodeError as exc:
        raise ProviderError(
            f"malformed JSON response: {text[:200]}", provider=provider
        ) from exc
    return parsed if isinstance(parsed, dict) else {"data": parsed}
