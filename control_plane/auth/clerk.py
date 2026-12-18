"""Clerk-issued JWT verification.

Nothing here is Clerk-specific beyond claim *names*: it is ordinary asymmetric
JWT verification against a published JWKS, so any OIDC provider works by
pointing ``AUTH_ISSUER`` elsewhere and adjusting the claim map.

Verification is local. The signing keys are public and cached, so a request
costs no network round trip to the identity provider - which matters because
this runs on the path of every dashboard call, and a provider outage must not
take the API down with it.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from typing import Any

import aiohttp
import jwt
from jwt.exceptions import PyJWTError

from control_plane.auth.base import AuthError, AuthIdentity, AuthProvider

logger = logging.getLogger(__name__)

#: How long a fetched key set is trusted before refetching.
_JWKS_TTL_S = 3600.0
#: Floor between refetches triggered by an unknown key id. Without it, a stream
#: of tokens carrying a bogus `kid` becomes a request amplifier against the
#: provider - and the provider rate-limiting us would break real sign-ins.
_JWKS_REFETCH_COOLDOWN_S = 30.0
#: Clock skew tolerated between us and the provider. Session tokens are used
#: within a second of being issued, so with none a slightly slow host rejects
#: them as not valid yet.
_LEEWAY_S = 5.0
_ALGORITHMS = frozenset({"RS256", "RS384", "RS512", "ES256", "ES384"})


class ClerkAuthProvider(AuthProvider):
    name = "clerk"

    def __init__(
        self,
        *,
        jwks_url: str,
        issuer: str | None = None,
        audience: str | None = None,
        authorized_parties: Sequence[str] = (),
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        if not jwks_url:
            raise ValueError("jwks_url is required")
        self._jwks_url = jwks_url
        self._issuer = issuer
        self._audience = audience
        #: Origins whose tokens we accept. Empty skips the check, which
        #: ``get_auth_provider`` allows only in local development.
        self._authorized_parties = frozenset(p.rstrip("/") for p in authorized_parties)
        self._session = session
        self._owns_session = session is None

        self._keys: dict[str, Any] = {}
        self._fetched_at = 0.0
        self._last_attempt = 0.0

    # -- key management ----------------------------------------------------

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
            self._owns_session = True
        return self._session

    async def _fetch_keys(self) -> None:
        session = await self._http()
        self._last_attempt = time.monotonic()
        try:
            async with session.get(self._jwks_url, timeout=aiohttp.ClientTimeout(total=10)) as r:
                r.raise_for_status()
                document = await r.json()
        except Exception as exc:  # noqa: BLE001 - any transport failure is the same to us
            raise AuthError(f"could not fetch JWKS from {self._jwks_url}: {exc}") from exc

        try:
            keyset = jwt.PyJWKSet.from_dict(document)
        except (PyJWTError, AttributeError, TypeError, KeyError) as exc:
            raise AuthError(f"JWKS at {self._jwks_url} is not usable: {exc}") from exc

        keys = {k.key_id: k.key for k in keyset.keys if k.key_id}
        if not keys:
            raise AuthError(f"JWKS at {self._jwks_url} contained no usable keys")

        self._keys = keys
        self._fetched_at = time.monotonic()
        logger.info("loaded %d signing key(s) from %s", len(keys), self._jwks_url)

    async def _key_for(self, kid: str) -> Any:
        expired = (time.monotonic() - self._fetched_at) > _JWKS_TTL_S
        if not self._keys or expired:
            await self._fetch_keys()

        if kid in self._keys:
            return self._keys[kid]

        # Unknown kid usually means the provider rotated keys mid-TTL, so one
        # refetch is worth trying - rate-limited, per the cooldown above.
        if (time.monotonic() - self._last_attempt) > _JWKS_REFETCH_COOLDOWN_S:
            await self._fetch_keys()
            if kid in self._keys:
                return self._keys[kid]

        raise AuthError(f"token signed by unknown key id {kid!r}")

    # -- verification ------------------------------------------------------

    async def verify(self, token: str) -> AuthIdentity:
        if not token or not token.strip():
            raise AuthError("empty token")

        try:
            header = jwt.get_unverified_header(token)
        except PyJWTError as exc:
            raise AuthError(f"malformed token header: {exc}") from exc

        kid = header.get("kid")
        if not kid:
            raise AuthError("token header carries no key id")

        algorithm = header.get("alg", "RS256")
        # Pin to asymmetric algorithms. Honouring the token's own `alg` is the
        # classic JWT confusion attack: `none` accepts anything, and `HS256`
        # would let an attacker sign with the *public* key as an HMAC secret.
        # The header is unverified JSON, so `alg` may not even be a string.
        if not isinstance(algorithm, str) or algorithm not in _ALGORITHMS:
            raise AuthError(f"unsupported token algorithm {algorithm!r}")

        key = await self._key_for(kid)

        options: dict[str, Any] = {"require": ["exp", "sub"]}
        if self._audience is None:
            # Clerk session tokens carry no `aud` by default, so demanding one
            # would reject every legitimate token.
            options["verify_aud"] = False

        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=[algorithm],
                issuer=self._issuer,
                audience=self._audience,
                options=options,
                leeway=_LEEWAY_S,
            )
        except (PyJWTError, TypeError, ValueError) as exc:
            # PyJWT raises TypeError when `alg` does not fit the key type, e.g.
            # ES256 with the id of an RSA key.
            raise AuthError(f"token rejected: {exc}") from exc

        # `azp` is the origin the token was issued to. Every site on the same
        # Clerk instance gets tokens with the same issuer and signature, so this
        # is the only claim that tells ours apart. A token without one is
        # refused as well: it does not say where it came from.
        if self._authorized_parties and claims.get("azp") not in self._authorized_parties:
            raise AuthError(f"token issued to unauthorised party {claims.get('azp')!r}")

        return _identity_from(claims)

    async def close(self) -> None:
        if self._session is not None and self._owns_session and not self._session.closed:
            await self._session.close()
        self._session = None


def _identity_from(claims: dict[str, Any]) -> AuthIdentity:
    """Map provider claims onto :class:`AuthIdentity`.

    Email and name are optional: Clerk omits them from session tokens unless the
    token template is customised, and a missing display detail must not fail a
    sign-in. The organisation claims are absent whenever the user has not
    selected one, which is a normal state during onboarding.
    """
    # Two token shapes are in the wild: flat `org_id`/`org_role`, and the newer
    # nested `o` object using `id`/`rol`. Accept either so a token-version
    # change at the provider is not an outage here.
    nested = claims.get("o") if isinstance(claims.get("o"), dict) else {}
    org_id = claims.get("org_id") or nested.get("id")
    org_role = claims.get("org_role") or nested.get("rol") or ""

    return AuthIdentity(
        external_id=str(claims["sub"]),
        email=str(claims.get("email") or claims.get("email_address") or ""),
        name=str(claims.get("name") or claims.get("full_name") or ""),
        org_id=str(org_id) if org_id else None,
        org_role=str(org_role),
    )
