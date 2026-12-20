"""Database schema, one module per domain.

Postgres 16 (+ pgvector) is the only supported database, and Alembic
(``migrations/``) is the authority on the schema: every model change ships with a
revision, and ``tests/test_migrations.py`` runs ``alembic check`` to prove the
two agree. Agent configuration is stored as JSON rather than exploded into
columns: the config contract lives in :mod:`core.config.schemas`, and
duplicating it in DDL would guarantee the two drift apart.

Everything is re-exported here so ``from control_plane.db.models import Call``
keeps working; new code may import from the domain module directly.
"""

from control_plane.db.models.base import (
    DEFAULT_WORKSPACE_ID,
    PLATFORM_WORKSPACE_ID,
    Base,
    PlatformMixin,
    TimestampMixin,
    Vector,
    OptionalWorkspaceMixin,
    WorkspaceMixin,
    _now,
    _uuid,
)
from control_plane.db.models.briefs import BriefAttempt, CallBrief
from control_plane.db.models.calls import Call
from control_plane.db.models.campaigns import Campaign, CampaignContact
from control_plane.db.models.compliance import (
    ComplianceAudit,
    ConsentRecord,
    DncEntry,
    DndRegistry,
    PlatformDnc,
)
from control_plane.db.models.connectors import (
    ConnectorAccount,
    OAuthState,
    PendingConfirmation,
    ToolAudit,
    ToolPolicy,
)
from control_plane.db.models.core import Agent, Credential, ProviderProfile, User, Workspace
from control_plane.db.models.crm import Contact, PhoneNumber
from control_plane.db.models.events import (
    Event,
    WebhookDelivery,
    WebhookReceipt,
    WebhookSubscription,
)
from control_plane.db.models.jobs import Job, RateLimit, SystemFlag
from control_plane.db.models.knowledge import AgentFactSheet, KnowledgeChunk, KnowledgeSource
from control_plane.db.models.leads import FollowUpRun, Lead, LeadPolicy, LeadScoreHistory
from control_plane.db.models.personal import (
    DeferredBatch,
    DeferredTaskRun,
    Note,
    PinAttempt,
    Task,
    UserPhone,
    UserProfile,
)
from control_plane.db.models.sim import SimResult, SimRun
from control_plane.db.models.usage import UsageLedger
from control_plane.db.models.vad import VadChunk, VadSession

__all__ = [
    "DEFAULT_WORKSPACE_ID",
    "PLATFORM_WORKSPACE_ID",
    "Agent",
    "Base",
    "AgentFactSheet",
    "BriefAttempt",
    "Call",
    "CallBrief",
    "Campaign",
    "CampaignContact",
    "ComplianceAudit",
    "ConnectorAccount",
    "ConsentRecord",
    "Contact",
    "Credential",
    "DeferredBatch",
    "DeferredTaskRun",
    "DncEntry",
    "DndRegistry",
    "Event",
    "FollowUpRun",
    "Job",
    "KnowledgeChunk",
    "KnowledgeSource",
    "Lead",
    "LeadPolicy",
    "LeadScoreHistory",
    "Note",
    "OAuthState",
    "PendingConfirmation",
    "PhoneNumber",
    "PinAttempt",
    "PlatformDnc",
    "PlatformMixin",
    "ProviderProfile",
    "RateLimit",
    "SimResult",
    "SimRun",
    "SystemFlag",
    "Task",
    "TimestampMixin",
    "ToolAudit",
    "ToolPolicy",
    "UsageLedger",
    "User",
    "UserPhone",
    "UserProfile",
    "VadChunk",
    "VadSession",
    "Vector",
    "WebhookDelivery",
    "WebhookReceipt",
    "WebhookSubscription",
    "Workspace",
    "OptionalWorkspaceMixin",
    "WorkspaceMixin",
    "_now",
    "_uuid",
]
