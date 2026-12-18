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
    Base,
    TimestampMixin,
    WorkspaceMixin,
    _now,
    _uuid,
)
from control_plane.db.models.calls import Call
from control_plane.db.models.campaigns import Campaign, CampaignContact
from control_plane.db.models.core import Agent, Credential, ProviderProfile, User, Workspace
from control_plane.db.models.crm import Contact, PhoneNumber
from control_plane.db.models.vad import VadChunk, VadSession

__all__ = [
    "DEFAULT_WORKSPACE_ID",
    "Agent",
    "Base",
    "Call",
    "Campaign",
    "CampaignContact",
    "Contact",
    "Credential",
    "PhoneNumber",
    "ProviderProfile",
    "TimestampMixin",
    "User",
    "VadChunk",
    "VadSession",
    "Workspace",
    "WorkspaceMixin",
    "_now",
    "_uuid",
]
