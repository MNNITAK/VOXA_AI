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
    Pricing,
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


def key_id(provider_id: str, modality: str | None = None) -> str:
    """The name under which the vault has this provider's key."""
    provider_id = provider_id.lower()
    cls = _REGISTRY.get((str(modality), provider_id)) if modality else None
    return cls.info.credential_id or provider_id if cls else provider_id


def classes_of_key(name: str) -> list[type[BaseProvider]]:
    """The adapters that use the vault's key ``name``."""
    return [cls for (m, pid), cls in sorted(_REGISTRY.items()) if key_id(pid, m) == name.lower()]


def options_of(resolver: CredentialResolver, modality: Modality | str, provider_id: str) -> dict[str, Any]:
    """What is stored with the key and this adapter asks for."""
    cls = get_class(modality, provider_id)
    stored = getattr(resolver, "options_for", None)
    if not cls.stored_options or stored is None:
        return {}
    found = stored(provider_id, str(modality))
    return {name: found[name] for name in cls.stored_options if name in found}


def models_of(info: ProviderInfo, options: dict[str, dict[str, Any]]) -> list[str]:
    """The models to offer, given what is stored with every key (key id → options)."""
    stored = options.get(info.credential_id or info.id) or {}
    return get_class(info.modality, info.id).models_of(stored)


def price_of(
    modality: Modality | str, provider_id: str, model: str | None, resolver: CredentialResolver
) -> Pricing:
    return get_class(modality, provider_id).price(model, options_of(resolver, modality, provider_id))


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
        return os.getenv(f"{key_id(provider_id, modality).upper()}_API_KEY")


class DictCredentialResolver:
    """Resolver over plain ``{key_id: secret}`` and ``{key_id: options}`` mappings."""

    def __init__(
        self, values: dict[str, str] | None = None, options: dict[str, dict[str, Any]] | None = None
    ) -> None:
        self._values = {k.lower(): v for k, v in (values or {}).items()}
        self._options = options or {}

    def get(self, provider_id: str, modality: str | None = None) -> str | None:
        return self._values.get(key_id(provider_id, modality))

    def options_for(self, provider_id: str, modality: str | None = None) -> dict[str, Any]:
        return self._options.get(key_id(provider_id, modality)) or {}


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

    def options_for(self, provider_id: str, modality: str | None = None) -> dict[str, Any]:
        """From the resolver that has the key: they belong together."""
        for resolver in self._resolvers:
            if resolver.get(provider_id, modality):
                stored = getattr(resolver, "options_for", None)
                return stored(provider_id, modality) if stored else {}
        return {}


# --------------------------------------------------------------------------- #
#  Factory
# --------------------------------------------------------------------------- #


def link_options(link: ProviderLink) -> dict[str, Any]:
    """A link's options without the ones that choose which server gets the key.

    Options come from agent configs, which any user writes, while the keys are
    the platform's. Honouring ``base_url`` here would send them to whoever asks;
    Azure's ``region`` is part of a host name and has the same effect.
    """
    kept = {"base_url", "credential", "model", "endpoint", "deployments"}
    options = {k: v for k, v in link.options.items() if k not in kept}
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
    stored = options_of(resolver, modality, link.provider)
    return cls(credential=credential, model=link.model, **{**link_options(link), **stored})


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
