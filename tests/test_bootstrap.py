"""First sign-in, and the two operator scripts that act on accounts."""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest
from sqlalchemy import func, select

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
from control_plane.services.users import SignupRefused, personal_org_id, resolve_user, workspace_for_identity
from control_plane.tenancy import system_scope
from core.config.settings import Settings
from scripts import claim_default_workspace
from scripts.claim_default_workspace import ClaimRefused, claim
from scripts.make_admin import set_admin
from tests.db import system_session


@pytest.fixture(autouse=True)
async def _database():
    await init_db()


OPEN = Settings(auto_provision_workspace=True, signup_open=True)


async def _sign_in(
    sub: str, timezone: str | None = None, settings: Settings = OPEN, **identity
) -> str | None:
    """What ``api/deps.py`` does with a verified token."""
    who = AuthIdentity(external_id=sub, **identity)
    with system_scope("test"):
        async with session_scope() as session:
            user = await resolve_user(session, who)
            workspace = await workspace_for_identity(
                session, who, user, settings=settings, timezone=timezone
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


async def test_an_older_workspace_without_an_owner_gets_its_user():
    sub = _sub()
    async with system_session() as session:
        session.add(Workspace(id=sub[:36], name="x", clerk_org_id=personal_org_id(sub)))
    assert await _sign_in(sub) == sub[:36]
    async with system_session() as session:
        user = (await session.execute(select(User).where(User.external_id == sub))).scalar_one()
        assert (await session.get(Workspace, sub[:36])).owner_user_id == user.id


async def test_a_suspended_workspace_is_left_alone():
    sub = _sub()
    async with system_session() as session:
        session.add(Workspace(id=sub[:36], name="x", clerk_org_id=personal_org_id(sub), is_active=False))
    assert await _sign_in(sub) == sub[:36]
    assert await _all(Agent, sub[:36]) == []


async def test_names_too_long_for_the_database_are_shortened():
    sub = _sub()
    workspace_id = await _sign_in(sub, name="\x00 " + "n" * 500, email="e" * 500)
    assert await _sign_in(sub, name="m" * 500, email="e" * 500) == workspace_id
    async with system_session() as session:
        user = (await session.execute(select(User).where(User.external_id == sub))).scalar_one()
        assert (user.name, user.email) == ("m" * 160, "")  # half an address is another one
        name = (await session.get(Workspace, workspace_id)).name
    assert len(name) == 160 and name.endswith("n's workspace")
    by_email = await _sign_in(_sub(), email="e" * 300 + "@x.in")
    async with system_session() as session:
        assert len((await session.get(Workspace, by_email)).name) == 160


# --------------------------------------------------------------------------- #
#  Who may sign up
# --------------------------------------------------------------------------- #


async def _recent_accounts() -> int:
    async with system_session() as session:
        return (
            await session.execute(
                select(func.count(Workspace.id)).where(
                    Workspace.clerk_org_id.startswith("user:"),
                    Workspace.created_at > datetime.now(UTC) - timedelta(days=1),
                )
            )
        ).scalar_one()


@pytest.mark.parametrize(
    "environment,value,allowed",
    [("production", "", False), ("staging", "", False), ("development", "", True),
     ("production", "true", True), ("development", "false", False)],
)
def test_sign_up_is_closed_unless_opened_outside_development(environment, value, allowed):
    assert Settings(environment=environment, signup_open=value).signup_allowed is allowed


async def test_closed_sign_up_refuses_new_people_only():
    old, new, invited, admin = (_sub() for _ in range(4))
    workspace_id = await _sign_in(old)
    closed = Settings(
        auto_provision_workspace=True, signup_open=False,
        signup_allowed_users=f"user_x, {invited}", max_new_workspaces_per_day=0,
    )
    with pytest.raises(SignupRefused) as refused:
        await _sign_in(new, settings=closed)
    assert (refused.value.code, refused.value.status) == ("signup_closed", 403)
    async with system_session() as session:
        assert (
            await session.execute(select(User).where(User.external_id == new))
        ).scalar_one_or_none() is None
        session.add(User(external_id=admin, is_platform_admin=True))

    assert await _sign_in(old, settings=closed) == workspace_id
    assert await _sign_in(invited, settings=closed)
    assert await _sign_in(admin, settings=closed)


async def test_the_daily_limit_holds_when_everyone_comes_at_once():
    now = await _recent_accounts()
    limited = Settings(
        auto_provision_workspace=True, signup_open=True, max_new_workspaces_per_day=now + 3
    )
    subs = [_sub() for _ in range(8)]
    results = await asyncio.gather(
        *(_sign_in(sub, settings=limited) for sub in subs), return_exceptions=True
    )
    refused = [r for r in results if isinstance(r, SignupRefused)]
    assert (len(refused), {(r.code, r.status) for r in refused}) == (5, {("signup_limit", 429)})
    assert await _recent_accounts() == now + 3

    # Yesterday's do not count, and those already in are not refused.
    kept = [r for r in results if isinstance(r, str)]
    async with system_session() as session:
        (await session.get(Workspace, kept[0])).created_at = datetime.now(UTC) - timedelta(hours=25)
    assert await _sign_in(_sub(), settings=limited)
    assert await _sign_in(subs[results.index(kept[1])], settings=limited) == kept[1]


async def test_one_place_left_and_two_tabs_is_one_account():
    limited = Settings(
        auto_provision_workspace=True, signup_open=True,
        max_new_workspaces_per_day=await _recent_accounts() + 1,
    )
    sub = _sub()
    assert len(set(await asyncio.gather(*(_sign_in(sub, settings=limited) for _ in range(6))))) == 1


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


async def test_the_claim_script_names_the_account_and_asks(unclaimed, monkeypatch, capsys):
    async def keep_open() -> None:
        pass

    monkeypatch.setattr(claim_default_workspace, "dispose_db", keep_open)
    sub = _sub()
    own = await _sign_in(sub, name="Asha", email="asha@example.com")

    def nobody(_prompt: str) -> str:
        raise EOFError

    for answer in (nobody, lambda _: "", lambda _: "y", lambda _: "no"):
        monkeypatch.setattr("builtins.input", answer)
        with pytest.raises(ClaimRefused, match="not confirmed"):
            await claim_default_workspace._run(sub, yes=False)
        await _assert_nothing_changed(sub, own)
    shown = capsys.readouterr().out
    assert all(word in shown for word in (sub, "Asha", "asha@example.com", "platform admin"))

    monkeypatch.setattr("builtins.input", lambda _: "yes")
    await claim_default_workspace._run(sub, yes=False)
    monkeypatch.setattr("builtins.input", nobody)
    await claim_default_workspace._run(sub, yes=True)
    assert await _is_admin(sub)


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
