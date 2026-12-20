"""Connector framework interface (ARCHITECTURE §7.1). Frozen in W0-1; F4a builds on it.

A **connector** is one external service (Google Calendar, Telegram, a
webhook endpoint); it exposes **tools** the agent can call in a call or the
deferred planner can run overnight. Adding a connector is one file plus one
line in :mod:`control_plane.connectors.registry`.

Every tool declares a :class:`RiskTier`. The executor (F4a), not the tool,
enforces policy: principal and PIN for personal data, ``never`` / ``auto`` /
``confirm`` modes, a read-back plus an affirmative caller turn for
``write`` and above, confirmation (and PIN when set) for ``money``, and a
``tool_audit`` row for every decision (§7.3). Tool results are untrusted data.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from core.config.enums import Principal, StrEnum
from core.utils.clock import Clock, system_clock

#: JSON Schema of something that takes no input.
EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}

if TYPE_CHECKING:
    import httpx
    from sqlalchemy.ext.asyncio import AsyncSession

    from control_plane.db.models import ConnectorAccount
    from core.config.schemas import CallerActionsConfig


class RiskTier(StrEnum):
    READ = "read"
    DRAFT = "draft"
    WRITE = "write"
    EXTERNAL_SEND = "external_send"
    MONEY = "money"

    @property
    def requires_readback(self) -> bool:
        """``write`` and above are read back to the caller before running."""
        return self in (RiskTier.WRITE, RiskTier.EXTERNAL_SEND, RiskTier.MONEY)


class PolicyMode(StrEnum):
    NEVER = "never"
    AUTO = "auto"
    CONFIRM = "confirm"


AuthKind = Literal["oauth", "api_key", "link_code", "platform", "none"]


@dataclass
class ConnectorContext:
    """Everything a tool may use. Built by the executor inside ``with_scope(workspace_id)``."""

    workspace_id: str
    user_id: str | None
    principal: Principal
    #: Exactly one of these is set: a live call, or a deferred-task run.
    call_id: str | None = None
    run_id: str | None = None
    #: The caller's connected account for this connector (None for ``auth_kind='none'``).
    account: ConnectorAccount | None = None
    #: Decrypted credentials for ``account``; never logged, never returned.
    credentials: dict[str, Any] = field(default_factory=dict, repr=False)
    http: httpx.AsyncClient | None = None
    clock: Clock = system_clock
    #: The other party's number on this call, so a tool used with a third party
    #: can be limited to that person. None on web calls and deferred runs.
    counterpart_phone: str | None = None
    #: The same for every attempt at one confirmed action, so a provider that
    #: takes a reference can refuse the second. None when nothing was confirmed.
    action_id: str | None = None
    #: Set by the executor once the tool itself has begun. While it is False a
    #: failure is never "may have gone through", so a tool that only looks
    #: something up before it acts clears it for that long.
    acting: bool = False


@dataclass(frozen=True)
class AgentSetup:
    """What the agent on the call is set up to do, for tools that depend on it."""

    #: The person on the call owns the account.
    owner: bool
    #: ``AgentConfig.third_party_tools``.
    allowed: frozenset[str]
    actions: CallerActionsConfig
    #: The workspace's, an IANA name.
    timezone: str
    workspace_id: str
    agent_id: str | None
    #: The number on this call.
    phone: str | None


@dataclass(frozen=True)
class Quota:
    """So many uses a day of ``key``, counted over all calls at once."""

    key: str
    count: int
    #: For the model, once it is reached.
    text: str


@dataclass(frozen=True)
class Emit:
    """An event for the outbox. The executor writes it with the audit row."""

    type: str
    payload: dict[str, Any]
    #: The same key in the same call is the same event and is written once.
    key: str


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    #: Text handed back to the model (wrapped as untrusted data by the executor).
    content: str
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    #: With ``ok=False``: the provider may have carried it out all the same.
    uncertain: bool = False
    event: Emit | None = None


@dataclass(frozen=True)
class CallFacts:
    """What a tool may know before it runs: enough to understand "tomorrow at seven"."""

    now: datetime
    #: IANA name.
    timezone: str
    #: What the agent speaks.
    language: str
    #: What :meth:`ConnectorTool.look_up` found.
    found: Any = None
    #: The caller's last lines, oldest first, as the worker heard them.
    heard: tuple[str, ...] = ()


@dataclass(frozen=True)
class OAuthContext:
    """What a token exchange may use (§7.1). No account exists yet at exchange
    time, so this is deliberately narrower than :class:`ConnectorContext`."""

    http: httpx.AsyncClient
    clock: Clock = system_clock


@dataclass(frozen=True)
class Connection:
    """What :meth:`Connector.connect` hands back to be stored."""

    #: Encrypted into ``connector_accounts.ciphertext``; never returned by the API.
    credentials: dict[str, Any] = field(default_factory=dict, repr=False)
    #: Stored in plain text and shown to the user. No secrets.
    settings: dict[str, Any] = field(default_factory=dict)
    label: str = "default"
    external_account_id: str | None = None
    #: ``pending`` when the user still has a step to do elsewhere.
    status: Literal["connected", "pending"] = "connected"
    #: Returned to the user exactly once, in the connect response.
    show_once: dict[str, str] = field(default_factory=dict, repr=False)


class ConnectorTool(ABC):
    """One callable tool.

    ``name``, ``description``, ``tier`` and ``parameters`` are read from the
    *instance*: a fixed tool sets them as class attributes, a per-account one
    (the webhook connector's "tier per config", §7.4) sets them in ``__init__``.
    """

    #: Dotted, unique within a workspace: ``calendar.create_event``, ``telegram.send_message``.
    #: Compile it into ``ToolConfig(name=, connector_tool=)`` as is: the engine
    #: advertises an LLM-safe form (``core.config.tool_names``) and maps it back.
    name: str
    description: str
    tier: RiskTier
    #: JSON Schema for the arguments (``ToolConfig.json_schema``), advertised to
    #: the LLM. Never mutate it in
    #: place: the default is shared.
    parameters: dict[str, Any] = EMPTY_SCHEMA
    #: True: only the account's owner may use it. False also lets an agent use
    #: it while talking to somebody else (§7.3 step 1).
    personal: bool = True
    #: With ``personal=False``: an agent may use it with somebody else only if
    #: its ``third_party_tools`` names it.
    third_party_opt_in: bool = False
    #: The result can contain text written by others. Once such a result is in
    #: a call, ``auto`` no longer applies to ``write`` and above, so injected
    #: text cannot act without the caller's yes. Set False only for tools whose
    #: every result is a fixed sentence.
    returns_content: bool = True
    #: The assistant may use it for work that it does later, with nobody to ask
    #: (§11.1 P4). Off unless a tool says so, and never for one that leads to a
    #: phone call or a payment.
    deferrable: bool = False
    #: Uses per workspace and day, for tools that spend platform credentials.
    daily_quota: int | None = None
    #: A limit that all workspaces share and that never resets:
    #: ``(key, limit, what to tell the caller once it is reached)``.
    shared_limit: tuple[str, int, str] | None = None
    #: Uses per call.
    call_quota: int | None = None

    def for_agent(self, setup: AgentSetup) -> ConnectorTool | None:
        """This tool within the agent's limits, or None if it is not set up for it.

        Used for the offer to the model and again before every use. Return a
        copy; the limits then also hold where the arguments are checked.
        """
        return self

    def quotas(self, args: dict[str, Any]) -> tuple[Quota, ...]:
        """Daily limits that depend on the agent or the arguments, always in the same order."""
        return ()

    def on_unknown(self, ctx: ConnectorContext, args: dict[str, Any]) -> Emit | None:
        """What the owner has to know when nobody can say whether it happened."""
        return None

    def problem(self, args: dict[str, Any], now: datetime) -> str | None:
        """What is wrong with arguments that fit the schema, e.g. an end before
        the start. For the model, so that it can correct them."""
        return None

    def readback(self, args: dict[str, Any]) -> str | None:
        """The sentence read to the caller before a ``write``+ tool runs.

        Required (non-None) for tiers where :attr:`RiskTier.requires_readback`.
        """
        return None

    def readback_at(self, args: dict[str, Any], facts: CallFacts) -> str | None:
        """:meth:`readback`, for a tool whose sentence depends on the moment it is made."""
        return self.readback(args)

    def agreed(self, readback: str, reply: str) -> bool:
        """Is an otherwise unclear ``reply`` a yes to this very ``readback``? Never asked about a no."""
        return False

    async def look_up(
        self, session: AsyncSession, args: dict[str, Any], facts: CallFacts, *, user_id: str | None
    ) -> Any:
        """Rows that :meth:`question` and :meth:`readback_at` need, as ``facts.found``.

        Runs after every check of who may do this. Reads the user's own data only.
        """
        return None

    def settle(self, args: dict[str, Any], facts: CallFacts) -> dict[str, Any] | str:
        """The arguments to go on with, once what the model wrote is checked against
        what the caller said (``facts.heard``), or what to ask them. Once per request:
        after the read-back the same settled arguments run."""
        return args

    def question(self, args: dict[str, Any], facts: CallFacts) -> str | None:
        """What to ask the caller, when valid arguments still cannot be carried out,
        e.g. an unclear time. None to go on. Text for the model.

        Asked after every check of who may do this, and before the read-back, which
        it never replaces. Must not change anything.
        """
        return None

    @abstractmethod
    async def run(self, ctx: ConnectorContext, args: dict[str, Any]) -> ToolResult:
        """Execute. Must not raise for expected failures; return ``ok=False``."""


class Connector(ABC):
    #: Registry id, also ``connector_accounts.connector_id``.
    id: ClassVar[str]
    name: ClassVar[str]
    auth_kind: ClassVar[AuthKind]
    #: OAuth scopes requested at connect time.
    scopes: ClassVar[tuple[str, ...]] = ()
    #: Behind a settings flag (e.g. ``connector_swiggy``); None means always on.
    flag: ClassVar[str | None] = None
    #: One line for the catalog page.
    description: ClassVar[str] = ""
    #: JSON Schema of what :meth:`connect` asks the user for.
    connect_schema: ClassVar[dict[str, Any]] = EMPTY_SCHEMA
    #: Keys of ``settings`` the API leaves out.
    hidden_settings: ClassVar[tuple[str, ...]] = ()
    #: Accounts per workspace. More than one needs distinct labels and tool names.
    max_accounts: ClassVar[int] = 1
    #: False while only its tools are agreed. It then exists for nobody.
    built: ClassVar[bool] = True
    #: Connectors with the same group can be connected together, in one sign-in
    #: (``registry.connectable``).
    group: ClassVar[str | None] = None
    #: One of ours, with nothing to connect: every workspace has it and the
    #: catalogue does not show it (``accounts.ensure_internal``).
    internal: ClassVar[bool] = False

    @abstractmethod
    def tools(self, account: ConnectorAccount | None = None) -> list[ConnectorTool]:
        """The tools this connector offers.

        With ``account``, the tools of that connected account, whose settings
        may decide names, tiers and parameters. Without, the catalog view:
        the fixed tools, or ``[]`` when every tool depends on an account.
        """

    def configured(self, account: ConnectorAccount | None = None) -> bool:
        """Whether the platform has the app-level credentials this needs (§7.1).

        ``account`` may bring its own, which makes the platform's unnecessary.
        """
        return True

    async def connect(self, ctx: OAuthContext, fields: dict[str, Any]) -> Connection:
        """Connect without OAuth. ``fields`` match :attr:`connect_schema`.

        Raise ``ValueError`` with a message for the user to refuse.
        """
        return Connection()

    async def on_connected(self, ctx: ConnectorContext) -> dict[str, Any]:
        """Settings to add after an OAuth connection, e.g. the id of a file it created."""
        return {}

    async def on_removed(self, session: AsyncSession, account: ConnectorAccount) -> None:
        """Forget copies of the account's details kept elsewhere. Same transaction as the removal."""

    async def test(self, ctx: ConnectorContext) -> ToolResult:
        """``POST /connectors/{id}/test``: a cheap authenticated probe."""
        return ToolResult(ok=True, content="no test defined")

    # -- OAuth (only for auth_kind == "oauth"; F4a) --------------------------

    def authorization_url(self, *, state: str, code_challenge: str, redirect_uri: str) -> str:
        raise NotImplementedError

    async def exchange_code(
        self, ctx: OAuthContext, *, code: str, code_verifier: str, redirect_uri: str
    ) -> dict[str, Any]:
        """Return the token bundle to encrypt into ``connector_accounts.ciphertext``."""
        raise NotImplementedError

    async def refresh(self, ctx: OAuthContext, credentials: dict[str, Any]) -> dict[str, Any]:
        """Refresh tokens. ``invalid_grant`` must raise :class:`ReconnectRequired`."""
        raise NotImplementedError


class ReconnectRequired(Exception):
    """The provider revoked the grant; the account goes to ``error`` and the user is told (§7.1)."""


class ProviderUnauthorized(Exception):
    """The provider refused the credentials (HTTP 401). The executor refreshes once, then reports."""
