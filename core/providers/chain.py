"""Automatic provider failover.

A :class:`ProviderChainRuntime` wraps an ordered ladder of providers and makes
them look like a single provider to the engine. When a link fails, times out or
has an open circuit breaker, the next one takes over - mid-call, without
dropping audio.

Two subtleties that matter for voice, and that a naive retry wrapper gets wrong:

**Streaming must fail over before the first token is committed.** Once we have
handed a token to TTS the caller is already hearing it; switching providers at
that point would produce two half-sentences spliced together. So streaming
calls buffer until the first delta arrives - only then is the link committed.
After that, a mid-stream error truncates the turn rather than restarting it.

**Latency budgets are per-link, not global.** A three-link chain with 8s
timeouts must not take 24s to fail. Each link gets its own deadline and the
chain tracks a wall-clock budget across all attempts.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from core.config.enums import Modality, ProviderHealth
from core.config.schemas import ProviderChain, ProviderLink
from core.providers.base import (
    BaseProvider,
    ProviderError,
    ProviderNotConfigured,
    ProviderTimeout,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")
P = TypeVar("P", bound=BaseProvider)


# --------------------------------------------------------------------------- #
#  Circuit breaker
# --------------------------------------------------------------------------- #


@dataclass
class CircuitBreaker:
    """Per-provider breaker with a half-open probe state.

    Breakers are shared process-wide (see :data:`BREAKERS`) so a provider that
    is down for one call is already known-bad for the next. That is the whole
    point: the hundredth concurrent call should not have to rediscover that
    ElevenLabs is returning 503.
    """

    key: str
    threshold: int = 3
    cooldown_s: float = 30.0

    consecutive_failures: int = 0
    opened_at: float | None = None
    total_calls: int = 0
    total_failures: int = 0
    #: Exponential moving average of latency, ms.
    ema_latency_ms: float = 0.0
    last_error: str | None = None
    last_success_at: float | None = None

    @property
    def is_open(self) -> bool:
        """True while the breaker is benching this provider."""
        if self.opened_at is None:
            return False
        if time.monotonic() - self.opened_at >= self.cooldown_s:
            # Cooldown elapsed - allow one probe through (half-open).
            return False
        return True

    @property
    def is_half_open(self) -> bool:
        return (
            self.opened_at is not None
            and time.monotonic() - self.opened_at >= self.cooldown_s
        )

    @property
    def health(self) -> ProviderHealth:
        if self.is_open:
            return ProviderHealth.UNHEALTHY
        if self.consecutive_failures > 0:
            return ProviderHealth.DEGRADED
        return ProviderHealth.HEALTHY

    @property
    def success_rate(self) -> float:
        if not self.total_calls:
            return 1.0
        return 1.0 - (self.total_failures / self.total_calls)

    def record_success(self, latency_ms: float) -> None:
        self.total_calls += 1
        self.consecutive_failures = 0
        self.opened_at = None
        self.last_error = None
        self.last_success_at = time.time()
        # EMA with alpha=0.2 - smooth enough to be readable on a dashboard,
        # responsive enough to show a provider degrading within a few calls.
        self.ema_latency_ms = (
            latency_ms if self.ema_latency_ms == 0 else 0.8 * self.ema_latency_ms + 0.2 * latency_ms
        )

    def record_failure(self, error: str) -> None:
        self.total_calls += 1
        self.total_failures += 1
        self.consecutive_failures += 1
        self.last_error = error
        if self.consecutive_failures >= self.threshold and self.opened_at is None:
            self.opened_at = time.monotonic()
            logger.warning(
                "circuit breaker OPEN for %s after %d consecutive failures (%s)",
                self.key,
                self.consecutive_failures,
                error,
            )

    def reset(self) -> None:
        self.consecutive_failures = 0
        self.opened_at = None
        self.last_error = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "health": str(self.health),
            "is_open": self.is_open,
            "consecutive_failures": self.consecutive_failures,
            "total_calls": self.total_calls,
            "total_failures": self.total_failures,
            "success_rate": round(self.success_rate, 4),
            "avg_latency_ms": round(self.ema_latency_ms, 1),
            "last_error": self.last_error,
            "last_success_at": self.last_success_at,
        }


class BreakerRegistry:
    """Process-wide breaker store, keyed by ``modality:provider:model``."""

    def __init__(self) -> None:
        self._breakers: dict[str, CircuitBreaker] = {}

    def get(self, modality: str, link: ProviderLink, chain: ProviderChain) -> CircuitBreaker:
        key = f"{modality}:{link.provider}:{link.model or 'default'}"
        breaker = self._breakers.get(key)
        if breaker is None:
            breaker = CircuitBreaker(
                key=key, threshold=chain.breaker_threshold, cooldown_s=chain.breaker_cooldown_s
            )
            self._breakers[key] = breaker
        return breaker

    def all(self) -> dict[str, CircuitBreaker]:
        return dict(self._breakers)

    def snapshot(self) -> list[dict[str, Any]]:
        return [b.snapshot() for b in self._breakers.values()]

    def reset(self, key: str | None = None) -> None:
        if key is None:
            for b in self._breakers.values():
                b.reset()
        elif key in self._breakers:
            self._breakers[key].reset()


#: Shared across the worker process. The control plane exposes it at
#: ``GET /api/v1/providers/health``.
BREAKERS = BreakerRegistry()


# --------------------------------------------------------------------------- #
#  Attempt bookkeeping
# --------------------------------------------------------------------------- #


@dataclass
class Attempt:
    provider: str
    model: str | None
    latency_ms: float
    ok: bool
    error: str | None = None
    skipped_reason: str | None = None


@dataclass
class ChainResult(Generic[T]):
    """What the chain returned, plus how it got there."""

    value: T
    provider: str
    model: str | None
    latency_ms: float
    attempts: list[Attempt] = field(default_factory=list)

    @property
    def failed_over(self) -> bool:
        """True when the primary did not serve this request."""
        return any(not a.ok or a.skipped_reason for a in self.attempts[:-1])


class AllProvidersFailed(ProviderError):
    """Every link in the chain failed."""

    def __init__(self, modality: str, attempts: list[Attempt]) -> None:
        detail = "; ".join(
            f"{a.provider}={a.skipped_reason or a.error or 'unknown'}" for a in attempts
        ) or "no links attempted"
        super().__init__(f"all {modality} providers failed: {detail}")
        self.attempts = attempts


# --------------------------------------------------------------------------- #
#  Chain runtime
# --------------------------------------------------------------------------- #

#: Called as ``(event_name, payload)`` on every failover-relevant transition, so
#: the live monitor can show "switched Deepgram → OpenAI" as it happens.
ChainObserver = Callable[[str, dict[str, Any]], None]


class ProviderChainRuntime(Generic[P]):
    """Executes calls against an ordered provider ladder.

    ``factory`` turns a :class:`ProviderLink` into a live provider instance;
    instances are cached for the lifetime of the runtime so we do not rebuild an
    HTTP session on every turn.
    """

    def __init__(
        self,
        chain: ProviderChain,
        modality: Modality,
        factory: Callable[[ProviderLink], P],
        *,
        observer: ChainObserver | None = None,
    ) -> None:
        self.chain = chain
        self.modality = modality
        self._factory = factory
        self._observer = observer
        self._instances: dict[str, P] = {}
        #: Index of the link currently serving, honouring ``sticky_failover``.
        self._pinned: int | None = None

    # -- lifecycle ---------------------------------------------------------

    def _instance(self, link: ProviderLink) -> P:
        key = f"{link.provider}:{link.model or 'default'}"
        inst = self._instances.get(key)
        if inst is None:
            inst = self._factory(link)
            self._instances[key] = inst
        return inst

    async def aclose(self) -> None:
        await asyncio.gather(
            *(inst.aclose() for inst in self._instances.values()), return_exceptions=True
        )
        self._instances.clear()

    def _emit(self, event: str, **payload: Any) -> None:
        if self._observer:
            try:
                self._observer(event, {"modality": str(self.modality), **payload})
            except Exception:  # observers must never break the call path
                logger.exception("chain observer raised")

    # -- link selection ----------------------------------------------------

    def _ordered_links(self) -> list[tuple[int, ProviderLink]]:
        """Links to try, in order, respecting sticky failover.

        When sticky and already failed over, the pinned link goes first and the
        ones before it are dropped entirely - re-probing a known-dead primary
        costs a full timeout on every single turn, which the caller hears.
        """
        links = [(i, l) for i, l in enumerate(self.chain.links) if l.enabled]
        if self.chain.sticky_failover and self._pinned is not None:
            pinned = [(i, l) for i, l in links if i >= self._pinned]
            if pinned:
                return pinned
        return links

    @property
    def active_provider(self) -> str | None:
        """Provider currently serving, for the live monitor."""
        idx = self._pinned if self._pinned is not None else 0
        links = self.chain.enabled_links()
        if not links:
            return None
        if self._pinned is not None and idx < len(self.chain.links):
            return self.chain.links[idx].provider
        return links[0].provider

    def serving_model(self, provider: str) -> str | None:
        """The model of the link that ``provider`` serves from: a chain may hold several of one provider."""
        if self._pinned is not None and self.chain.links[self._pinned].provider == provider:
            return self.chain.links[self._pinned].model
        return next((link.model for link in self.chain.enabled_links() if link.provider == provider), None)

    def advance(self) -> None:
        """Serve from the next link on; after the last one, start over.

        For a link that accepts connections and then drops them: to
        :meth:`execute` each of those looks like a success.
        """
        serving = self._pinned if self._pinned is not None else 0
        later = [i for i, link in enumerate(self.chain.links) if link.enabled and i > serving]
        self._pinned = later[0] if later else None

    def reset_stickiness(self) -> None:
        """Un-pin so the next call retries the primary. Called between calls."""
        self._pinned = None

    # -- execution ---------------------------------------------------------

    async def execute(
        self,
        operation: Callable[[P, ProviderLink], Awaitable[T]],
        *,
        budget_ms: float | None = None,
        max_retries: int | None = None,
        last_resort: bool = False,
    ) -> ChainResult[T]:
        """Run ``operation`` against the ladder until one link succeeds.

        ``budget_ms`` caps total wall-clock across every attempt. Without it, a
        long ladder of slow links can blow the caller's patience even though no
        single link exceeded its own timeout. ``max_retries`` replaces each link's
        own; the budget is only checked between links.

        ``last_resort`` gives every link its turn, whatever happened before: the
        pinned one first, benched ones too, and none more than its share of the
        budget (or 3 s), so that a hanging one leaves time for the next.
        """
        attempts: list[Attempt] = []
        started = time.perf_counter()
        links = self._ordered_links()
        share_s: float | None = None
        if last_resort:
            links += [(i, l) for i, l in enumerate(self.chain.links) if l.enabled and (i, l) not in links]
            if budget_ms is not None:
                share_s = min(3.0, budget_ms / 1000 / len(links))
        # Skipping a benched provider is for getting to the next one sooner. With
        # nobody left it would only prolong the outage by the cooldown.
        last_resort = last_resort or all(
            BREAKERS.get(str(self.modality), link, self.chain).is_open for _, link in links
        )

        for index, link in links:
            breaker = BREAKERS.get(str(self.modality), link, self.chain)

            if breaker.is_open and not last_resort:
                attempts.append(
                    Attempt(link.provider, link.model, 0.0, ok=False, skipped_reason="circuit_open")
                )
                self._emit("provider.skipped", provider=link.provider, reason="circuit_open")
                continue

            if budget_ms is not None:
                spent = (time.perf_counter() - started) * 1000
                if spent >= budget_ms:
                    attempts.append(
                        Attempt(link.provider, link.model, 0.0, ok=False, skipped_reason="budget_exhausted")
                    )
                    break

            provider = self._instance(link)
            timeout_s = link.timeout_ms / 1000.0
            if budget_ms is not None:
                remaining = (budget_ms - (time.perf_counter() - started) * 1000) / 1000.0
                timeout_s = max(0.25, min(timeout_s, remaining, share_s or remaining))

            retries = link.max_retries if max_retries is None else max_retries
            for retry in range(retries + 1):
                attempt_start = time.perf_counter()
                try:
                    value = await asyncio.wait_for(operation(provider, link), timeout=timeout_s)
                except asyncio.TimeoutError:
                    latency = (time.perf_counter() - attempt_start) * 1000
                    err = f"timeout after {timeout_s * 1000:.0f}ms"
                    breaker.record_failure(err)
                    attempts.append(Attempt(link.provider, link.model, latency, ok=False, error=err))
                    logger.warning("%s %s timed out (attempt %d)", self.modality, link.provider, retry + 1)
                    self._emit("provider.timeout", provider=link.provider, latency_ms=latency)
                    if retry < retries:
                        continue
                    break
                except asyncio.CancelledError:
                    raise
                except ProviderError as exc:
                    latency = (time.perf_counter() - attempt_start) * 1000
                    breaker.record_failure(str(exc))
                    attempts.append(Attempt(link.provider, link.model, latency, ok=False, error=str(exc)))
                    logger.warning("%s %s failed: %s", self.modality, link.provider, exc)
                    self._emit("provider.error", provider=link.provider, error=str(exc))
                    # Non-retryable errors (auth, bad request) skip in-link
                    # retries but still advance to the next provider - a dead
                    # credential on one vendor says nothing about the next.
                    if not exc.retryable or retry >= retries:
                        break
                except Exception as exc:  # noqa: BLE001 - adapter bug, treat as failure
                    latency = (time.perf_counter() - attempt_start) * 1000
                    breaker.record_failure(repr(exc))
                    attempts.append(Attempt(link.provider, link.model, latency, ok=False, error=repr(exc)))
                    logger.exception("%s %s raised unexpectedly", self.modality, link.provider)
                    break
                else:
                    latency = (time.perf_counter() - attempt_start) * 1000
                    breaker.record_success(latency)
                    attempts.append(Attempt(link.provider, link.model, latency, ok=True))

                    if index != (self._pinned if self._pinned is not None else 0):
                        self._emit(
                            "provider.failover",
                            from_provider=self.chain.links[
                                self._pinned if self._pinned is not None else 0
                            ].provider,
                            to_provider=link.provider,
                        )
                    if self.chain.sticky_failover and (index > 0 or self._pinned is not None):
                        self._pinned = index

                    return ChainResult(
                        value=value,
                        provider=link.provider,
                        model=link.model,
                        latency_ms=latency,
                        attempts=attempts,
                    )

        raise AllProvidersFailed(str(self.modality), attempts)

    async def stream(
        self,
        operation: Callable[[P, ProviderLink], AsyncIterator[T]],
        *,
        first_chunk_timeout_ms: float | None = None,
    ) -> AsyncIterator[tuple[T, str]]:
        """Stream from the ladder, yielding ``(chunk, provider_id)``.

        Failover only happens *before the first chunk*. Once the caller is
        hearing audio derived from a provider's output, switching would splice
        two different generations together; a mid-stream failure ends the turn
        instead, and the engine recovers on the next one.
        """
        attempts: list[Attempt] = []

        for index, link in self._ordered_links():
            breaker = BREAKERS.get(str(self.modality), link, self.chain)
            if breaker.is_open:
                attempts.append(
                    Attempt(link.provider, link.model, 0.0, ok=False, skipped_reason="circuit_open")
                )
                self._emit("provider.skipped", provider=link.provider, reason="circuit_open")
                continue

            provider = self._instance(link)
            ttfb_budget = (first_chunk_timeout_ms or link.timeout_ms) / 1000.0
            started = time.perf_counter()
            iterator = operation(provider, link).__aiter__()

            # --- phase 1: time-to-first-chunk, still failover-eligible -----
            try:
                first = await asyncio.wait_for(iterator.__anext__(), timeout=ttfb_budget)
            except StopAsyncIteration:
                # Empty but successful response - nothing to stream.
                latency = (time.perf_counter() - started) * 1000
                breaker.record_success(latency)
                attempts.append(Attempt(link.provider, link.model, latency, ok=True))
                return
            except asyncio.TimeoutError:
                latency = (time.perf_counter() - started) * 1000
                err = f"no first chunk within {ttfb_budget * 1000:.0f}ms"
                breaker.record_failure(err)
                attempts.append(Attempt(link.provider, link.model, latency, ok=False, error=err))
                self._emit("provider.timeout", provider=link.provider, latency_ms=latency)
                await _aclose_iterator(iterator)
                continue
            except asyncio.CancelledError:
                await _aclose_iterator(iterator)
                raise
            except Exception as exc:  # noqa: BLE001
                latency = (time.perf_counter() - started) * 1000
                breaker.record_failure(repr(exc))
                attempts.append(Attempt(link.provider, link.model, latency, ok=False, error=repr(exc)))
                self._emit("provider.error", provider=link.provider, error=str(exc))
                logger.warning("%s %s stream failed to start: %s", self.modality, link.provider, exc)
                await _aclose_iterator(iterator)
                continue

            # --- committed to this provider -------------------------------
            latency = (time.perf_counter() - started) * 1000
            breaker.record_success(latency)
            attempts.append(Attempt(link.provider, link.model, latency, ok=True))

            previous = self._pinned if self._pinned is not None else 0
            if index != previous:
                self._emit(
                    "provider.failover",
                    from_provider=self.chain.links[previous].provider,
                    to_provider=link.provider,
                )
            if self.chain.sticky_failover and index > 0:
                self._pinned = index

            self._emit("provider.ttfb", provider=link.provider, latency_ms=latency)

            try:
                yield first, link.provider
                async for chunk in iterator:
                    yield chunk, link.provider
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                # Mid-stream failure: the turn is truncated, not retried.
                breaker.record_failure(repr(exc))
                logger.warning(
                    "%s %s stream broke mid-utterance: %s", self.modality, link.provider, exc
                )
                self._emit("provider.stream_broken", provider=link.provider, error=str(exc))
            finally:
                await _aclose_iterator(iterator)
            return

        raise AllProvidersFailed(str(self.modality), attempts)

    # -- introspection -----------------------------------------------------

    def status(self) -> list[dict[str, Any]]:
        """Per-link health, for the Providers page."""
        out: list[dict[str, Any]] = []
        for i, link in enumerate(self.chain.links):
            breaker = BREAKERS.get(str(self.modality), link, self.chain)
            out.append(
                {
                    "rank": i,
                    "role": "primary" if i == 0 else f"fallback_{i}",
                    "provider": link.provider,
                    "model": link.model,
                    "enabled": link.enabled,
                    "active": i == (self._pinned if self._pinned is not None else 0),
                    **breaker.snapshot(),
                }
            )
        return out


async def _aclose_iterator(iterator: Any) -> None:
    """Close an async generator, swallowing shutdown noise."""
    aclose = getattr(iterator, "aclose", None)
    if aclose is None:
        return
    try:
        await aclose()
    except (asyncio.CancelledError, GeneratorExit):
        raise
    except Exception:  # noqa: BLE001
        logger.debug("error closing provider iterator", exc_info=True)
