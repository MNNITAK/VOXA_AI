"""Tenant scope resolution.

The security-critical question this file answers: can a request ever end up
scoped to a workspace that is not the caller's? Every branch of
:func:`resolve_scope` is exercised, including the ones that must *refuse* rather
than fall back to a default - guessing a tenant is exactly how one customer ends
up reading another's data.

``resolve_scope`` is called directly rather than through the app: it is a plain
async function, and driving it that way makes the settings and identity provider
trivially substitutable.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# DATABASE_URL points at the per-process Postgres database (tests/conftest.py).
os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from control_plane.api import deps  # noqa: E402
from control_plane.auth.base import AuthError, AuthIdentity, AuthProvider  # noqa: E402
from control_plane.crypto import hash_api_key  # noqa: E402
from control_plane.db.models import DEFAULT_WORKSPACE_ID, User, Workspace  # noqa: E402
from control_plane.db.session import SessionLocal, init_db  # noqa: E402
from core.config.settings import Settings  # noqa: E402

_db_ready = False


@pytest.fixture(autouse=True)
async def _database():
    global _db_ready
    if not _db_ready:
        await init_db()
        _db_ready = True
    yield


@pytest.fixture
async def session():
    async with SessionLocal() as s:
        yield s
        await s.rollback()


def _settings(**kwargs) -> Settings:
    base = {"admin_api_key": None, "auth_provider": "none", "environment": "development"}
    return Settings(**{**base, **kwargs})


def _use(monkeypatch, *, settings: Settings, provider: AuthProvider | None = None) -> None:
    monkeypatch.setattr(deps, "get_settings", lambda: settings)
    monkeypatch.setattr(deps, "get_auth_provider", lambda: provider)


class FakeProvider(AuthProvider):
    """Returns a fixed identity, or raises for a token we want rejected."""

    name = "fake"

    def __init__(self, identity: AuthIdentity | None) -> None:
        self._identity = identity

    async def verify(self, token: str) -> AuthIdentity:
        if self._identity is None or token == "bad":
            raise AuthError("nope")
        return self._identity


async def _workspace(session, wid: str, *, raw_key=None, org=None, active=True) -> Workspace:
    ws = Workspace(
        id=wid,
        name=wid,
        api_key_hash=hash_api_key(raw_key) if raw_key else None,
        clerk_org_id=org,
        is_active=active,
    )
    session.add(ws)
    await session.flush()
    return ws


# --------------------------------------------------------------------------- #
#  No identity — the operator key and local development
# --------------------------------------------------------------------------- #


async def test_local_development_without_a_provider_is_open(session, monkeypatch):
    """No Clerk account is needed to run the stack on a laptop."""
    _use(monkeypatch, settings=_settings(admin_api_key=None))

    scope = await deps.resolve_scope(session=session, x_api_key=None, authorization=None)

    assert scope.workspace_id == DEFAULT_WORKSPACE_ID
    assert scope.source == deps.SOURCE_OPEN
    assert scope.is_platform_admin is True


@pytest.mark.parametrize(
    "settings",
    [
        {"environment": "production"},
        {"environment": "prodution"},  # a typo must not read as development
        {"environment": "staging"},
        {"auth_provider": "clerk"},  # chosen but not usable: provider is None
        {"auth_provider": "clrek"},
        {"admin_api_key": "operator-key"},
    ],
)
async def test_nothing_else_is_open(session, monkeypatch, settings):
    _use(monkeypatch, settings=_settings(**settings))

    with pytest.raises(HTTPException) as exc:
        await deps.resolve_scope(session=session, x_api_key=None, authorization=None)
    assert exc.value.status_code == 401


async def test_retired_api_key_is_worth_nothing(session, monkeypatch):
    """The old dashboard handed API_KEY to browsers, so it is public by now."""
    _use(monkeypatch, settings=_settings(api_key="old-key", environment="production"))

    with pytest.raises(HTTPException) as exc:
        await deps.resolve_scope(session=session, x_api_key="old-key", authorization=None)
    assert exc.value.status_code == 401


async def test_admin_api_key_is_the_operator(session, monkeypatch):
    _use(monkeypatch, settings=_settings(admin_api_key="operator-key"))

    scope = await deps.resolve_scope(
        session=session, x_api_key="operator-key", authorization=None
    )

    assert scope.workspace_id == DEFAULT_WORKSPACE_ID
    assert scope.source == deps.SOURCE_ADMIN_KEY
    assert scope.is_platform_admin is True


@pytest.mark.parametrize("presented", [None, "", "wrong-key"])
async def test_wrong_admin_api_key_is_rejected(session, monkeypatch, presented):
    _use(monkeypatch, settings=_settings(admin_api_key="operator-key"))

    with pytest.raises(HTTPException) as exc:
        await deps.resolve_scope(session=session, x_api_key=presented, authorization=None)
    assert exc.value.status_code == 401


# --------------------------------------------------------------------------- #
#  Workspace API keys — the column that was dead until now
# --------------------------------------------------------------------------- #


async def test_workspace_key_scopes_to_its_own_workspace(session, monkeypatch):
    await _workspace(session, "ws_key_a", raw_key="tenant-a-secret")
    _use(monkeypatch, settings=_settings(admin_api_key="operator-key"))

    scope = await deps.resolve_scope(
        session=session, x_api_key="tenant-a-secret", authorization=None
    )

    assert scope.workspace_id == "ws_key_a"
    assert scope.source == deps.SOURCE_WORKSPACE_KEY


async def test_workspace_key_is_not_platform_admin(session, monkeypatch):
    """A tenant credential must never reach cross-tenant routes.

    If a workspace key granted admin, every customer could read every other
    customer - the exact failure the scoping work exists to prevent.
    """
    await _workspace(session, "ws_key_b", raw_key="tenant-b-secret")
    _use(monkeypatch, settings=_settings(admin_api_key=None))

    scope = await deps.resolve_scope(
        session=session, x_api_key="tenant-b-secret", authorization=None
    )

    assert scope.is_platform_admin is False
    with pytest.raises(HTTPException) as exc:
        await deps.require_platform_admin(scope=scope)
    assert exc.value.status_code == 403


async def test_suspended_workspace_is_refused(session, monkeypatch):
    await _workspace(session, "ws_key_dead", raw_key="dead-secret", active=False)
    _use(monkeypatch, settings=_settings(admin_api_key=None))

    with pytest.raises(HTTPException) as exc:
        await deps.resolve_scope(session=session, x_api_key="dead-secret", authorization=None)
    assert exc.value.status_code == 403


async def test_api_key_is_stored_hashed_not_recoverable(session):
    """A database leak must not hand over live tenant credentials."""
    ws = await _workspace(session, "ws_hash", raw_key="plaintext-secret")

    assert ws.api_key_hash is not None
    assert "plaintext-secret" not in ws.api_key_hash
    assert len(ws.api_key_hash) == 64
    assert ws.api_key_hash == hash_api_key("plaintext-secret")


# --------------------------------------------------------------------------- #
#  Identity
# --------------------------------------------------------------------------- #


async def test_identity_resolves_org_to_its_workspace(session, monkeypatch):
    await _workspace(session, "ws_org_a", org="org_a")
    identity = AuthIdentity(external_id="u_a", org_id="org_a", org_role="admin", email="a@x.com")
    _use(monkeypatch, settings=_settings(auth_provider="stub"), provider=FakeProvider(identity))

    scope = await deps.resolve_scope(
        session=session, x_api_key=None, authorization="Bearer anything"
    )

    assert scope.workspace_id == "ws_org_a"
    assert scope.source == deps.SOURCE_IDENTITY
    assert scope.role == "admin"
    assert scope.user_id is not None
    assert scope.is_platform_admin is False


async def test_unmapped_org_is_refused_never_defaulted(session, monkeypatch):
    """The most important assertion in this file.

    A signed-in customer whose organisation has no workspace must be refused. If
    this ever fell back to the default workspace, every new signup would land in
    - and read - the workspace holding existing customer data.
    """
    identity = AuthIdentity(external_id="u_orphan", org_id="org_nonexistent")
    _use(monkeypatch, settings=_settings(auth_provider="stub"), provider=FakeProvider(identity))

    with pytest.raises(HTTPException) as exc:
        await deps.resolve_scope(session=session, x_api_key=None, authorization="Bearer t")
    assert exc.value.status_code == 403


async def test_signed_in_with_no_org_selected_is_refused(session, monkeypatch):
    """No organisation selected is a real onboarding state, not a free pass."""
    identity = AuthIdentity(external_id="u_no_org", org_id=None)
    _use(monkeypatch, settings=_settings(auth_provider="stub"), provider=FakeProvider(identity))

    with pytest.raises(HTTPException) as exc:
        await deps.resolve_scope(session=session, x_api_key=None, authorization="Bearer t")
    assert exc.value.status_code == 403


async def test_platform_admin_without_an_org_is_allowed(session, monkeypatch):
    """Staff have no organisation of their own but still need to sign in."""
    identity = AuthIdentity(external_id="u_staff", org_id=None)
    _use(monkeypatch, settings=_settings(auth_provider="stub"), provider=FakeProvider(identity))

    # First call creates the row; grant staff and re-resolve.
    from control_plane.services.users import resolve_user

    user = await resolve_user(session, identity)
    user.is_platform_admin = True
    await session.flush()

    scope = await deps.resolve_scope(session=session, x_api_key=None, authorization="Bearer t")

    assert scope.is_platform_admin is True
    assert scope.workspace_id == DEFAULT_WORKSPACE_ID
    await deps.require_platform_admin(scope=scope)  # must not raise


async def test_disabled_user_is_refused(session, monkeypatch):
    identity = AuthIdentity(external_id="u_disabled", org_id="org_disabled")
    await _workspace(session, "ws_disabled", org="org_disabled")
    _use(monkeypatch, settings=_settings(auth_provider="stub"), provider=FakeProvider(identity))

    from control_plane.services.users import resolve_user

    user = await resolve_user(session, identity)
    user.is_active = False
    await session.flush()

    with pytest.raises(HTTPException) as exc:
        await deps.resolve_scope(session=session, x_api_key=None, authorization="Bearer t")
    assert exc.value.status_code == 403


# --------------------------------------------------------------------------- #
#  First-time sign-in provisioning
# --------------------------------------------------------------------------- #


async def test_provisioning_is_off_by_default(session, monkeypatch):
    """A self-hosted install must not mint workspaces for unknown tokens."""
    identity = AuthIdentity(external_id="u_default_off", org_id="org_default_off")
    _use(monkeypatch, settings=_settings(auth_provider="stub"), provider=FakeProvider(identity))

    with pytest.raises(HTTPException) as exc:
        await deps.resolve_scope(session=session, x_api_key=None, authorization="Bearer t")
    assert exc.value.status_code == 403


async def test_first_sign_in_gets_its_own_workspace(session, monkeypatch):
    identity = AuthIdentity(external_id="u_new", org_id="org_new", name="Asha")
    _use(
        monkeypatch,
        settings=_settings(auth_provider="stub", auto_provision_workspace=True),
        provider=FakeProvider(identity),
    )

    scope = await deps.resolve_scope(session=session, x_api_key=None, authorization="Bearer t")

    assert scope.workspace_id != DEFAULT_WORKSPACE_ID
    assert scope.source == deps.SOURCE_IDENTITY
    workspace = await session.get(Workspace, scope.workspace_id)
    assert workspace.clerk_org_id == "org_new"


async def test_provisioned_workspace_is_empty_not_someone_elses(session, monkeypatch):
    """The whole safety argument for provisioning.

    A3 refuses an unmapped org so nobody is handed a workspace holding another
    customer's data. Creating a *new* one is only safe while it is genuinely
    new - so assert it is neither the default workspace nor a pre-existing one.
    """
    await _workspace(session, "ws_incumbent", org="org_incumbent")
    identity = AuthIdentity(external_id="u_fresh", org_id="org_fresh")
    _use(
        monkeypatch,
        settings=_settings(auth_provider="stub", auto_provision_workspace=True),
        provider=FakeProvider(identity),
    )

    scope = await deps.resolve_scope(session=session, x_api_key=None, authorization="Bearer t")

    assert scope.workspace_id not in {DEFAULT_WORKSPACE_ID, "ws_incumbent"}


async def test_second_sign_in_returns_the_same_workspace(session, monkeypatch):
    """Re-login must not strand the first workspace and everything in it."""
    identity = AuthIdentity(external_id="u_repeat", org_id="org_repeat")
    _use(
        monkeypatch,
        settings=_settings(auth_provider="stub", auto_provision_workspace=True),
        provider=FakeProvider(identity),
    )

    first = await deps.resolve_scope(session=session, x_api_key=None, authorization="Bearer t")
    again = await deps.resolve_scope(session=session, x_api_key=None, authorization="Bearer t")

    assert first.workspace_id == again.workspace_id


async def test_one_tap_signup_with_no_org_still_gets_a_workspace(session, monkeypatch):
    """The public funnel's actual case: one-tap Google creates no organisation.

    Clerk reports ``org_id=None``, which A3 refuses. A personal workspace keyed
    to the verified subject is what makes signup → configure work at all.
    """
    from control_plane.services.users import personal_org_id

    identity = AuthIdentity(external_id="u_solo", org_id=None, email="solo@x.com")
    _use(
        monkeypatch,
        settings=_settings(auth_provider="stub", auto_provision_workspace=True),
        provider=FakeProvider(identity),
    )

    first = await deps.resolve_scope(session=session, x_api_key=None, authorization="Bearer t")
    again = await deps.resolve_scope(session=session, x_api_key=None, authorization="Bearer t")

    assert first.workspace_id == again.workspace_id
    workspace = await session.get(Workspace, first.workspace_id)
    assert workspace.clerk_org_id == personal_org_id("u_solo")
    assert workspace.id != DEFAULT_WORKSPACE_ID


async def test_two_signups_never_share_a_workspace(session, monkeypatch):
    """The isolation property, asserted directly on the provisioning path."""
    settings = _settings(auth_provider="stub", auto_provision_workspace=True)

    _use(monkeypatch, settings=settings, provider=FakeProvider(AuthIdentity(external_id="u_one")))
    one = await deps.resolve_scope(session=session, x_api_key=None, authorization="Bearer t")

    _use(monkeypatch, settings=settings, provider=FakeProvider(AuthIdentity(external_id="u_two")))
    two = await deps.resolve_scope(session=session, x_api_key=None, authorization="Bearer t")

    assert one.workspace_id != two.workspace_id


async def test_platform_admin_is_not_given_a_personal_workspace(session, monkeypatch):
    """Staff reach comes from the admin dependency, not from owning a tenant."""
    identity = AuthIdentity(external_id="u_staff_prov", org_id=None)
    _use(
        monkeypatch,
        settings=_settings(auth_provider="stub", auto_provision_workspace=True),
        provider=FakeProvider(identity),
    )

    from control_plane.services.users import resolve_user

    user = await resolve_user(session, identity)
    user.is_platform_admin = True
    await session.flush()

    scope = await deps.resolve_scope(session=session, x_api_key=None, authorization="Bearer t")

    assert scope.workspace_id == DEFAULT_WORKSPACE_ID
    assert scope.is_platform_admin is True


async def test_personal_org_id_cannot_collide_with_a_real_one(session):
    """Clerk organisations are ``org_…``; the synthetic key is namespaced."""
    from control_plane.services.users import PERSONAL_ORG_PREFIX, personal_org_id

    assert personal_org_id("user_123").startswith(PERSONAL_ORG_PREFIX)
    assert not personal_org_id("user_123").startswith("org_")


async def test_bad_token_is_401_without_leaking_why(session, monkeypatch):
    identity = AuthIdentity(external_id="u_x", org_id="org_x")
    _use(monkeypatch, settings=_settings(auth_provider="stub"), provider=FakeProvider(identity))

    with pytest.raises(HTTPException) as exc:
        await deps.resolve_scope(session=session, x_api_key=None, authorization="Bearer bad")

    assert exc.value.status_code == 401
    # "expired" vs "bad signature" helps an attacker probe the setup and helps a
    # legitimate client not at all - it can only re-authenticate either way.
    assert "expired" not in exc.value.detail.lower() or "invalid" in exc.value.detail.lower()


async def test_identity_outranks_a_stray_global_key(session, monkeypatch):
    """Ordering guarantee.

    Once a customer signs in, a global API key sitting in an environment
    variable must not widen their scope to the operator's workspace.
    """
    await _workspace(session, "ws_precedence", org="org_precedence")
    identity = AuthIdentity(external_id="u_p", org_id="org_precedence")
    _use(
        monkeypatch,
        settings=_settings(admin_api_key="operator-key", auth_provider="stub"),
        provider=FakeProvider(identity),
    )

    scope = await deps.resolve_scope(
        session=session, x_api_key="operator-key", authorization="Bearer good"
    )

    assert scope.workspace_id == "ws_precedence"
    assert scope.is_platform_admin is False


async def test_bearer_token_ignored_when_identity_is_disabled(session, monkeypatch):
    """With no provider configured a bearer token proves nothing.

    It must fall through to key authentication rather than being trusted.
    """
    _use(monkeypatch, settings=_settings(admin_api_key="operator-key"), provider=None)

    with pytest.raises(HTTPException) as exc:
        await deps.resolve_scope(
            session=session, x_api_key=None, authorization="Bearer whatever"
        )
    assert exc.value.status_code == 401


@pytest.mark.parametrize("header", ["Basic abc", "Bearer", "Bearer   ", "token abc", ""])
async def test_malformed_authorization_headers_fall_through(session, monkeypatch, header):
    _use(monkeypatch, settings=_settings(admin_api_key=None), provider=FakeProvider(None))

    scope = await deps.resolve_scope(session=session, x_api_key=None, authorization=header)

    assert scope.source == deps.SOURCE_OPEN


# --------------------------------------------------------------------------- #
#  User resolution
# --------------------------------------------------------------------------- #


async def test_user_resolution_is_idempotent(session):
    from control_plane.services.users import resolve_user

    identity = AuthIdentity(external_id="u_twice", email="first@x.com", name="First")

    first = await resolve_user(session, identity)
    again = await resolve_user(session, identity)

    assert first.id == again.id


async def test_blank_claims_do_not_erase_stored_profile(session):
    """A token without email/name means "not in this token", not "cleared".

    Clerk omits both unless the session template is customised, so overwriting
    would wipe the details on every subsequent sign-in.
    """
    from control_plane.services.users import resolve_user

    await resolve_user(session, AuthIdentity(external_id="u_keep", email="e@x.com", name="Ellen"))
    kept = await resolve_user(session, AuthIdentity(external_id="u_keep"))

    assert kept.email == "e@x.com"
    assert kept.name == "Ellen"


async def test_token_cannot_grant_itself_platform_admin(session):
    """`is_platform_admin` is granted locally and must be unreachable from a token."""
    from control_plane.services.users import resolve_user

    user = await resolve_user(session, AuthIdentity(external_id="u_escalate"))
    assert user.is_platform_admin is False

    # Even a token claiming it changes nothing: the field is not read from claims.
    again = await resolve_user(session, AuthIdentity(external_id="u_escalate", org_role="admin"))
    assert again.is_platform_admin is False


async def test_service_routes_accept_only_the_service_token(monkeypatch):
    monkeypatch.setattr(
        deps,
        "get_settings",
        lambda: _settings(admin_api_key="operator-key", service_token="svc-secret"),
    )
    await deps.require_service_token(x_service_token="svc-secret")

    for wrong in (None, "", "operator-key", "svc-secret\u00e9"):
        with pytest.raises(HTTPException) as exc:
            await deps.require_service_token(x_service_token=wrong)
        assert exc.value.status_code == 401


async def test_service_routes_stay_closed_without_a_configured_token(monkeypatch):
    """They return provider keys, so local development is no exception."""
    monkeypatch.setattr(deps, "get_settings", lambda: _settings(service_token=None))
    for presented in (None, "", "anything"):
        with pytest.raises(HTTPException) as exc:
            await deps.require_service_token(x_service_token=presented)
        assert exc.value.status_code == 401


async def test_user_model_is_shared_across_workspaces(session):
    """One person, one row - workspace membership lives in the token, not here."""
    from control_plane.services.users import resolve_user

    user = await resolve_user(session, AuthIdentity(external_id="u_shared", org_id="org_1"))
    same = await resolve_user(session, AuthIdentity(external_id="u_shared", org_id="org_2"))

    assert user.id == same.id
    assert not hasattr(User, "workspace_id")
