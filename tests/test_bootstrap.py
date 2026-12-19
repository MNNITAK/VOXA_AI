"""First sign-in, and the two operator scripts that act on accounts."""

from __future__ import annotations

import asyncio
import os
import uuid

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest
from sqlalchemy import select

from control_plane.auth.base import AuthIdentity
from control_plane.db.models import (
    DEFAULT_WORKSPACE_ID,
    Agent,
    Call,
    Contact,
    ToolPolicy,
    User,
    UserProfile,
    Workspace,
)
from control_plane.db.session import init_db, session_scope
from control_plane.services.bootstrap import DEFAULT_POLICIES, valid_timezone
from control_plane.services.users import personal_org_id, resolve_user, workspace_for_identity
from control_plane.tenancy import system_scope
from scripts.claim_default_workspace import ClaimRefused, claim
from scripts.make_admin import set_admin
from tests.db import system_session


@pytest.fixture(autouse=True)
async def _database():
    await init_db()


async def _sign_in(sub: str, timezone: str | None = None, **identity) -> str | None:
    """What ``api/deps.py`` does with a verified token."""
    who = AuthIdentity(external_id=sub, **identity)
    with system_scope("test"):
        async with session_scope() as session:
            user = await resolve_user(session, who)
            workspace = await workspace_for_identity(
                session, who, user, auto_provision=True, timezone=timezone
            )
            return workspace.id if workspace else None


async def _all(model, workspace_id: str) -> list:
    async with system_session() as session:
        rows = await session.execute(select(model).where(model.workspace_id == workspace_id))
        return list(rows.scalars())


def _sub() -> str:
    return f"user_{uuid.uuid4().hex}"


async def test_a_new_workspace_starts_with_the_minimum():
    sub = _sub()
    workspace_id = await _sign_in(sub, "Asia/Kolkata", name="Asha", email="a@example.com")

    [assistant] = await _all(Agent, workspace_id)
    [profile] = await _all(UserProfile, workspace_id)
    assert profile.personal_agent_id == assistant.id
    assert (profile.display_name, profile.timezone) == ("Asha", "Asia/Kolkata")
    policies = {p.tier: p.mode for p in await _all(ToolPolicy, workspace_id)}
    assert policies == DEFAULT_POLICIES
    assert policies["money"] == "confirm"
    async with system_session() as session:
        workspace = await session.get(Workspace, workspace_id)
        assert (workspace.trust_level, workspace.timezone) == ("sandbox", "Asia/Kolkata")


async def test_many_first_requests_at_once_make_one_of_everything():
    sub = _sub()
    ids = await asyncio.gather(*(_sign_in(sub, "Asia/Kolkata") for _ in range(12)))
    assert len(set(ids)) == 1
    assert len(await _all(Agent, ids[0])) == len(await _all(UserProfile, ids[0])) == 1
    assert len(await _all(ToolPolicy, ids[0])) == len(DEFAULT_POLICIES)


async def test_signing_in_again_changes_nothing_the_user_changed():
    sub = _sub()
    workspace_id = await _sign_in(sub)
    async with system_session() as session:
        [agent] = (
            await session.execute(select(Agent).where(Agent.workspace_id == workspace_id))
        ).scalars()
        await session.delete(agent)
    assert await _sign_in(sub) == workspace_id
    assert await _all(Agent, workspace_id) == []


async def test_the_timezone_is_filled_once_and_only_with_a_real_one():
    sub = _sub()
    workspace_id = await _sign_in(sub, None)
    for zone in ("Asia/Dubai", "Asia/Kolkata"):
        await _sign_in(sub, zone)
    [profile] = await _all(UserProfile, workspace_id)
    assert profile.timezone == "Asia/Dubai"
    assert valid_timezone("Asia/Kolkata") == "Asia/Kolkata"
    for junk in (None, "", "../etc/passwd", "Mars/Base", "x" * 500):
        assert valid_timezone(junk) is None


async def test_a_suspended_workspace_is_left_alone():
    sub = _sub()
    async with system_session() as session:
        session.add(Workspace(id=sub[:36], name="x", clerk_org_id=personal_org_id(sub), is_active=False))
    assert await _sign_in(sub) == sub[:36]
    assert await _all(Agent, sub[:36]) == []


# --------------------------------------------------------------------------- #
#  make_admin
# --------------------------------------------------------------------------- #


async def _is_admin(sub: str) -> bool:
    async with system_session() as session:
        query = select(User.is_platform_admin).where(User.external_id == sub)
        return (await session.execute(query)).scalar_one()


async def test_make_admin_grants_and_revokes():
    sub = _sub()
    with pytest.raises(LookupError):
        await set_admin(sub)
    await _sign_in(sub)
    await set_admin(sub)
    assert await _is_admin(sub)
    await set_admin(sub, admin=False)
    assert not await _is_admin(sub)


# --------------------------------------------------------------------------- #
#  claim_default_workspace (§16.3 step 7)
# --------------------------------------------------------------------------- #


@pytest.fixture
async def unclaimed():
    """The ``default`` workspace as a migrated database has it, then put back."""

    async def reset() -> None:
        async with system_session() as session:
            default = await session.get(Workspace, DEFAULT_WORKSPACE_ID)
            if default is None:
                session.add(Workspace(id=DEFAULT_WORKSPACE_ID, name="Default", settings={}))
            else:
                default.clerk_org_id = default.owner_user_id = None
                default.settings = {}
                default.trust_level = "sandbox"

    await reset()
    yield
    await reset()


async def test_claiming_hands_over_the_default_workspace(unclaimed):
    sub = _sub()
    own = await _sign_in(sub)
    async with system_session() as session:
        call = Call(workspace_id=DEFAULT_WORKSPACE_ID, direction="web")
        session.add(call)
        await session.flush()
        call_id = call.id

    await claim(sub)
    await claim(sub)  # again: nothing to do

    async with system_session() as session:
        assert await session.get(Workspace, own) is None
        default = await session.get(Workspace, DEFAULT_WORKSPACE_ID)
        assert default.clerk_org_id == personal_org_id(sub)
        assert default.trust_level == "approved"
        assert (await session.get(Call, call_id)).workspace_id == DEFAULT_WORKSPACE_ID
    for model in (Agent, UserProfile, ToolPolicy):
        assert await _all(model, own) == []
    assert await _is_admin(sub)

    # The next sign-in leads there, and completes what default never had.
    assert await _sign_in(sub) == DEFAULT_WORKSPACE_ID
    assert len(await _all(UserProfile, DEFAULT_WORKSPACE_ID)) == 1
    async with system_session() as session:
        for row in await _all(UserProfile, DEFAULT_WORKSPACE_ID):
            await session.delete(row)


async def _assert_nothing_changed(sub: str, own: str) -> None:
    async with system_session() as session:
        assert (await session.get(Workspace, own)).clerk_org_id == personal_org_id(sub)
        assert (await session.get(Workspace, DEFAULT_WORKSPACE_ID)).clerk_org_id != personal_org_id(sub)
    assert len(await _all(UserProfile, own)) == 1
    assert not await _is_admin(sub)


@pytest.mark.parametrize("used", ["contact", "extra agent", "edited assistant", "pin"])
async def test_claiming_refuses_to_delete_a_workspace_in_use(unclaimed, used):
    sub = _sub()
    own = await _sign_in(sub)
    async with system_session() as session:
        if used == "contact":
            session.add(Contact(workspace_id=own, phone_number="+919800000009"))
        elif used == "extra agent":
            session.add(Agent(workspace_id=own, name="mine", config={}))
        else:
            model = Agent if used == "edited assistant" else UserProfile
            [row] = (await session.execute(select(model).where(model.workspace_id == own))).scalars()
            if model is Agent:
                row.config = {**row.config, "goal": "changed"}
            else:
                row.pin_hash = "x"
    with pytest.raises(ClaimRefused, match="in use"):
        await claim(sub)
    await _assert_nothing_changed(sub, own)


async def test_claiming_refuses_strangers_and_taken_workspaces(unclaimed):
    with pytest.raises(ClaimRefused, match="never signed in"):
        await claim(_sub())
    owner, other = _sub(), _sub()
    await _sign_in(owner)
    own = await _sign_in(other)
    await claim(owner)
    with pytest.raises(ClaimRefused, match="already belongs"):
        await claim(other)
    await _assert_nothing_changed(other, own)
