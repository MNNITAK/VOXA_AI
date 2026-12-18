"""Identity verification.

The Clerk provider is exercised against a locally generated RSA key rather than
mocked, so signature verification, expiry, issuer checks and algorithm pinning
are all genuinely tested without needing a provider account. Only the JWKS
*fetch* is stubbed - that is HTTP transport, not the logic worth proving.
"""

from __future__ import annotations

import base64
import json
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from control_plane.auth.base import AuthError, AuthIdentity
from control_plane.auth.clerk import ClerkAuthProvider
from control_plane.auth.stub import StubAuthProvider

# --------------------------------------------------------------------------- #
#  Stub provider
# --------------------------------------------------------------------------- #


def _b64(payload: dict) -> str:
    raw = json.dumps(payload).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


async def test_stub_accepts_base64_and_raw_json():
    provider = StubAuthProvider()
    payload = {
        "sub": "user_a",
        "org_id": "org_a",
        "org_role": "admin",
        "email": "a@example.com",
        "name": "Ann",
    }

    for token in (_b64(payload), json.dumps(payload)):
        identity = await provider.verify(token)
        assert identity == AuthIdentity(
            external_id="user_a",
            email="a@example.com",
            name="Ann",
            org_id="org_a",
            org_role="admin",
        )


async def test_stub_treats_missing_org_as_no_org():
    """Signed in without selecting an organisation is a real onboarding state.

    It must read as "no org", not as an org whose id is the empty string - the
    latter would go on to match a workspace lookup on a falsy value.
    """
    provider = StubAuthProvider()
    identity = await provider.verify(_b64({"sub": "user_a", "org_id": ""}))
    assert identity.org_id is None


@pytest.mark.parametrize(
    "token",
    ["", "   ", "not-base64-at-all!!", _b64({"no_sub": 1}), base64.urlsafe_b64encode(b'["a"]').decode()],
)
async def test_stub_rejects_unusable_tokens(token):
    provider = StubAuthProvider()
    with pytest.raises(AuthError):
        await provider.verify(token)


# --------------------------------------------------------------------------- #
#  JWKS provider — real signatures
# --------------------------------------------------------------------------- #

ISSUER = "https://test.example.com"
KID = "test-key-1"


@pytest.fixture(scope="module")
def keypair():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private, private.public_key()


@pytest.fixture
def provider(keypair):
    """A provider with the public key pre-loaded, bypassing only the HTTP fetch."""
    _, public = keypair
    p = ClerkAuthProvider(jwks_url="https://unused.example/jwks.json", issuer=ISSUER)
    p._keys = {KID: public}
    p._fetched_at = time.monotonic()
    return p


def _sign(private, claims: dict, *, kid: str = KID, algorithm: str = "RS256") -> str:
    body = {"iss": ISSUER, "sub": "user_a", "exp": int(time.time()) + 300, **claims}
    return jwt.encode(body, private, algorithm=algorithm, headers={"kid": kid})


async def test_valid_token_verifies(provider, keypair):
    private, _ = keypair
    token = _sign(private, {"org_id": "org_a", "org_role": "admin", "email": "a@example.com"})

    identity = await provider.verify(token)

    assert identity.external_id == "user_a"
    assert identity.org_id == "org_a"
    assert identity.org_role == "admin"
    assert identity.email == "a@example.com"


async def test_nested_org_claim_shape_is_accepted(provider, keypair):
    """Newer tokens nest the org as `o: {id, rol}` instead of flat claims.

    Both shapes exist in the wild, so a token-format change at the provider must
    not read as "user belongs to no organisation" - that would silently strip
    every customer's access rather than failing loudly.
    """
    private, _ = keypair
    token = _sign(private, {"o": {"id": "org_b", "rol": "member"}})

    identity = await provider.verify(token)

    assert identity.org_id == "org_b"
    assert identity.org_role == "member"


async def test_signature_from_a_different_key_is_rejected(provider):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = _sign(other, {})

    with pytest.raises(AuthError):
        await provider.verify(token)


async def test_expired_token_is_rejected(provider, keypair):
    private, _ = keypair
    token = _sign(private, {"exp": int(time.time()) - 10})

    with pytest.raises(AuthError):
        await provider.verify(token)


async def test_wrong_issuer_is_rejected(provider, keypair):
    private, _ = keypair
    token = jwt.encode(
        {"iss": "https://evil.example", "sub": "user_a", "exp": int(time.time()) + 300},
        private,
        algorithm="RS256",
        headers={"kid": KID},
    )

    with pytest.raises(AuthError):
        await provider.verify(token)


async def test_token_without_subject_is_rejected(provider, keypair):
    private, _ = keypair
    token = jwt.encode(
        {"iss": ISSUER, "exp": int(time.time()) + 300},
        private,
        algorithm="RS256",
        headers={"kid": KID},
    )

    with pytest.raises(AuthError):
        await provider.verify(token)


async def test_alg_none_is_rejected(provider):
    """The classic JWT confusion attack: an unsigned token asking to be trusted."""
    token = jwt.encode({"iss": ISSUER, "sub": "user_a"}, key=None, algorithm="none", headers={"kid": KID})

    with pytest.raises(AuthError):
        await provider.verify(token)


async def test_hs256_signed_with_the_public_key_is_rejected(provider, keypair):
    """The other half of algorithm confusion.

    Signing keys are public. If the verifier honoured the token's own `alg`, an
    attacker could HMAC-sign with the public key as the shared secret and be
    believed. Pinning to asymmetric algorithms is what prevents it.

    The token is assembled by hand because PyJWT refuses to *encode* this shape -
    a guard on its own side, which does nothing to protect a verifier that
    accepts whatever `alg` a token asks for.
    """
    import hashlib
    import hmac

    from cryptography.hazmat.primitives import serialization

    _, public = keypair
    pem = public.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )

    def seg(data: bytes) -> bytes:
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    header = seg(json.dumps({"alg": "HS256", "kid": KID, "typ": "JWT"}).encode())
    payload = seg(json.dumps({"iss": ISSUER, "sub": "user_a", "exp": int(time.time()) + 300}).encode())
    signing_input = header + b"." + payload
    signature = seg(hmac.new(pem, signing_input, hashlib.sha256).digest())
    token = (signing_input + b"." + signature).decode()

    with pytest.raises(AuthError):
        await provider.verify(token)


async def test_unknown_key_id_is_rejected_without_hammering_the_provider(provider, monkeypatch, keypair):
    """An unknown `kid` triggers at most one refetch, then gives up.

    Without the cooldown, a stream of tokens carrying a bogus key id turns this
    service into a request amplifier against the identity provider - and being
    rate-limited there would break real sign-ins.
    """
    private, _ = keypair
    calls = 0

    async def counting_fetch():
        nonlocal calls
        calls += 1

    monkeypatch.setattr(provider, "_fetch_keys", counting_fetch)
    token = _sign(private, {}, kid="rotated-key")

    with pytest.raises(AuthError):
        await provider.verify(token)
    assert calls <= 1


@pytest.mark.parametrize(
    "azp,accepted",
    [
        ("https://app.example.com", True),
        ("https://evil.example.com", False),
        ("https://app.example.com.evil.com", False),
        ("", False),
        (None, False),
    ],
)
async def test_azp_must_be_an_authorised_party(keypair, azp, accepted):
    """Another site on the same Clerk instance gets validly signed tokens too."""
    private, public = keypair
    provider = ClerkAuthProvider(
        jwks_url="https://unused.example/jwks.json",
        issuer=ISSUER,
        # A trailing slash in the setting must not lock everyone out.
        authorized_parties=["https://app.example.com/", "http://localhost:3000"],
    )
    provider._keys = {KID: public}
    provider._fetched_at = time.monotonic()
    token = _sign(private, {} if azp is None else {"azp": azp})

    if accepted:
        assert (await provider.verify(token)).external_id == "user_a"
    else:
        with pytest.raises(AuthError):
            await provider.verify(token)


async def test_a_token_issued_moments_ahead_of_our_clock_is_accepted(provider, keypair):
    private, _ = keypair
    now = int(time.time())
    token = _sign(private, {"iat": now + 2, "nbf": now + 2})
    assert (await provider.verify(token)).external_id == "user_a"


# --------------------------------------------------------------------------- #
#  Provider selection
# --------------------------------------------------------------------------- #


def test_stub_provider_is_refused_in_production():
    """A stub that accepts unsigned tokens is a total authentication bypass.

    Reaching production with AUTH_PROVIDER=stub must lose sign-in loudly rather
    than accept forged identities silently.
    """
    from core.config.settings import Settings

    assert Settings(auth_provider="stub", environment="development").auth_mode == "stub"
    assert Settings(auth_provider="stub", environment="production").auth_mode == "none"


def test_unknown_auth_provider_falls_back_to_none():
    from core.config.settings import Settings

    assert Settings(auth_provider="wat").auth_mode == "none"
    assert Settings().auth_mode == "none"


def test_clerk_without_issuer_disables_identity(monkeypatch):
    """Misconfiguration must disable identity, never accept everything."""
    from control_plane import auth
    from core.config import settings as settings_module

    monkeypatch.setattr(
        settings_module,
        "get_settings",
        lambda: settings_module.Settings(auth_provider="clerk", auth_issuer="", auth_jwks_url=""),
    )
    monkeypatch.setattr(auth, "get_settings", settings_module.get_settings)
    auth.reset_auth_provider()
    try:
        assert auth.get_auth_provider() is None
    finally:
        auth.reset_auth_provider()


def test_clerk_needs_authorised_parties_outside_development(monkeypatch):
    from control_plane import auth
    from core.config.settings import Settings

    def provider_for(**kwargs):
        settings = Settings(auth_provider="clerk", auth_issuer=ISSUER, **kwargs)
        monkeypatch.setattr(auth, "get_settings", lambda: settings)
        auth.reset_auth_provider()
        return auth.get_auth_provider()

    try:
        assert provider_for(environment="production") is None
        assert provider_for(environment="production", auth_authorized_parties="https://a.b")
        assert provider_for(environment="development")
    finally:
        auth.reset_auth_provider()


def test_jwks_url_is_derived_from_issuer():
    from control_plane.auth import _jwks_url_for

    assert _jwks_url_for("https://x.clerk.accounts.dev/", None) == (
        "https://x.clerk.accounts.dev/.well-known/jwks.json"
    )
    assert _jwks_url_for("https://x", "https://explicit/jwks") == "https://explicit/jwks"
    assert _jwks_url_for(None, None) is None
