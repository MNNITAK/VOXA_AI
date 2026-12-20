"""Provider registry and factory.

Adapters register themselves here; everything else looks providers up by id.
This is what makes "add a provider" a self-contained change: write the adapter,
decorate it with :func:`register`, import it in ``core/providers/__init__.py``.
The dashboard, the failover chain and the credential vault all pick it up
automatically because they enumerate the registry rather than a hardcoded list.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from typing import Any, Protocol, TypeVar

from core.config.enums import Modality
from core.config.schemas import ProviderChain, ProviderLink
from core.providers.base import (
    BaseProvider,
    LLMProvider,
    ProviderInfo,
    STTProvider,
    TTSProvider,
)
from core.providers.chain import ChainObserver, ProviderChainRuntime

logger = logging.getLogger(__name__)

P = TypeVar("P", bound=BaseProvider)

_REGISTRY: dict[tuple[str, str], type[BaseProvider]] = {}


def register(cls: type[P]) -> type[P]:
    """Class decorator adding a provider adapter to the registry."""
    info = cls.info
    key = (str(info.modality), info.id)
    if key in _REGISTRY:
        logger.warning("provider %s/%s registered twice - overwriting", *key)
    _REGISTRY[key] = cls
    return cls


def get_class(modality: Modality | str, provider_id: str) -> type[BaseProvider]:
    key = (str(modality), provider_id.lower())
    try:
        return _REGISTRY[key]
    except KeyError:
        known = sorted(p for (m, p) in _REGISTRY if m == str(modality))
        raise LookupError(
            f"unknown {modality} provider '{provider_id}'. Registered: {', '.join(known) or 'none'}"
        ) from None


def catalogue(modality: Modality | str | None = None) -> list[ProviderInfo]:
    """Every registered provider's static description, for the dashboard."""
    items = [
        cls.info
        for (m, _), cls in sorted(_REGISTRY.items())
        if modality is None or m == str(modality)
    ]
    return items


def is_registered(modality: Modality | str, provider_id: str) -> bool:
    return (str(modality), provider_id.lower()) in _REGISTRY


# --------------------------------------------------------------------------- #
#  Credentials
# --------------------------------------------------------------------------- #


class CredentialResolver(Protocol):
    """Supplies API keys to provider adapters.

    The control plane implements this against the encrypted vault. The worker
    receives credentials over the dispatch payload. Tests pass a dict.
    """

    def get(self, provider_id: str, modality: str | None = None) -> str | None: ...


class EnvCredentialResolver:
    """Bootstrap resolver reading the process environment.

    Kept so an existing ``.env`` works without migration, and so the worker can
    run standalone. The vault takes precedence wherever both are available.
    """

    def get(self, provider_id: str, modality: str | None = None) -> str | None:
        for m, pid in _REGISTRY:
            if pid != provider_id.lower():
                continue
            if modality and m != modality:
                continue
            for env_key in _REGISTRY[(m, pid)].info.credential_keys:
                value = os.getenv(env_key)
                if value:
                    return value
        # Last-ditch conventional name, e.g. DEEPGRAM_API_KEY.
        return os.getenv(f"{provider_id.upper()}_API_KEY")


class DictCredentialResolver:
    """Resolver over a plain ``{provider_id: secret}`` mapping."""

    def __init__(self, values: dict[str, str] | None = None) -> None:
        self._values = {k.lower(): v for k, v in (values or {}).items()}

    def get(self, provider_id: str, modality: str | None = None) -> str | None:
        return self._values.get(provider_id.lower())


class ChainedCredentialResolver:
    """Try each resolver in order; first non-empty wins."""

    def __init__(self, *resolvers: CredentialResolver) -> None:
        self._resolvers = resolvers

    def get(self, provider_id: str, modality: str | None = None) -> str | None:
        for resolver in self._resolvers:
            value = resolver.get(provider_id, modality)
            if value:
                return value
        return None


# --------------------------------------------------------------------------- #
#  Factory
# --------------------------------------------------------------------------- #


def link_options(link: ProviderLink) -> dict[str, Any]:
    """A link's options without the ones that choose which server gets the key.

    Options come from agent configs, which any user writes, while the keys are
    the platform's. Honouring ``base_url`` here would send them to whoever asks;
    Azure's ``region`` is part of a host name and has the same effect.
    """
    options = {
        k: v for k, v in link.options.items() if k not in {"base_url", "credential", "model"}
    }
    if "region" in options and not re.fullmatch(r"[a-z0-9]{1,32}", str(options["region"])):
        logger.warning("ignored an invalid region for %s", link.provider)
        del options["region"]
    return options


def build(
    modality: Modality | str,
    link: ProviderLink,
    resolver: CredentialResolver,
) -> BaseProvider:
    """Instantiate one provider from a chain link."""
    cls = get_class(modality, link.provider)
    credential = resolver.get(link.provider, str(modality))
    return cls(credential=credential, model=link.model, **link_options(link))


def build_chain(
    chain: ProviderChain,
    modality: Modality,
    resolver: CredentialResolver,
    *,
    observer: ChainObserver | None = None,
) -> ProviderChainRuntime[Any]:
    """Turn a configured ladder into an executable failover runtime.

    Unknown providers are dropped with a warning rather than raising: one bad
    entry in a fallback list must not prevent a call from starting when the
    primary is perfectly fine.
    """
    valid = [l for l in chain.links if is_registered(modality, l.provider)]
    dropped = [l.provider for l in chain.links if l not in valid]
    if dropped:
        logger.warning("dropping unregistered %s providers: %s", modality, ", ".join(dropped))
    if not valid:
        raise LookupError(f"no registered {modality} providers in chain: {[l.provider for l in chain.links]}")

    # A link without a key can only fail, and a failed link is not harmless: after
    # the primary drops, a chain pinned to its keyless backup never returns.
    if usable := [l for l in valid if resolver.get(l.provider, str(modality))]:
        valid = usable

    effective = chain.model_copy(update={"links": valid})
    factory: Callable[[ProviderLink], Any] = lambda link: build(modality, link, resolver)
    return ProviderChainRuntime(effective, modality, factory, observer=observer)


def build_stt_chain(
    chain: ProviderChain, resolver: CredentialResolver, *, observer: ChainObserver | None = None
) -> ProviderChainRuntime[STTProvider]:
    return build_chain(chain, Modality.STT, resolver, observer=observer)


def build_tts_chain(
    chain: ProviderChain, resolver: CredentialResolver, *, observer: ChainObserver | None = None
) -> ProviderChainRuntime[TTSProvider]:
    return build_chain(chain, Modality.TTS, resolver, observer=observer)


def build_llm_chain(
    chain: ProviderChain, resolver: CredentialResolver, *, observer: ChainObserver | None = None
) -> ProviderChainRuntime[LLMProvider]:
    return build_chain(chain, Modality.LLM, resolver, observer=observer)
