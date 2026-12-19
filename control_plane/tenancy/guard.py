"""The isolation guard (ARCHITECTURE §2.2). Interface frozen in W0-1; built by W0-T.

Two layers, because one forgotten filter is one customer reading another's calls:

1. **ORM layer** (:class:`GuardedSession`) makes statements correct. In a tenant
   scope every SELECT, UPDATE and DELETE gets ``workspace_id = <scope>``, INSERT
   rows are inspected, new objects are stamped, and flushed rows may only point
   at rows of the same workspace.
2. **SQL layer** (``before_cursor_execute`` on the engine) proves it. It reads
   the final SQL of everything the engine runs and refuses a statement naming a
   tenant table unless each occurrence carries the filter with the right value.
   Core tables, raw SQL, ``session.connection()``, bulk helpers and whatever a
   future SQLAlchemy forgets to filter all end here, as an error and not a leak.

What each scope may do:

=================  =================================  ==========================
Scope              Tenant tables                      Platform tables
=================  =================================  ==========================
none               :class:`ScopeMissing`              :class:`ScopeMissing`
tenant             own rows only; raw SQL refused     read
``platform_read``  any row, SELECT only               read
system             unfiltered, writes must name the   read and write
                   ``workspace_id`` themselves
=================  =================================  ==========================

``workspaces`` and ``users`` behave like tenant tables holding one row each: the
scope's own workspace and user. ``OptionalWorkspaceMixin`` tables use the same
equality, so a tenant never sees a NULL-workspace row.
"""

from __future__ import annotations

import copy
import functools
import re
from collections.abc import Iterable, Iterator
from contextvars import ContextVar
from typing import Any

from sqlalchemy import and_, event, false, inspect, select
from sqlalchemy.dialects.postgresql.dml import OnConflictDoUpdate
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria
from sqlalchemy.sql import visitors
from sqlalchemy.sql.elements import BindParameter, TextClause

from control_plane.db.models import (
    Base,
    OptionalWorkspaceMixin,
    PlatformMixin,
    User,
    Workspace,
    WorkspaceMixin,
)
from control_plane.tenancy.platform import in_platform_read
from control_plane.tenancy.scope import Scope, ScopeMissing, SystemScope, current


class CrossTenantWrite(RuntimeError):
    """A write named a workspace other than the current scope's."""


class CrossTenantReference(CrossTenantWrite):
    """A row was about to point at something the current workspace does not have.

    The API answers 404, the same as for an id that does not exist anywhere.
    """


class UnguardedStatement(RuntimeError):
    """SQL touching tenant tables reached the database without its workspace filter."""


# --------------------------------------------------------------------------- #
#  What is guarded
# --------------------------------------------------------------------------- #

_TENANT = (WorkspaceMixin, OptionalWorkspaceMixin)
_IDENTITY = (Workspace, User)

_MODELS: dict[str, type] = {m.local_table.name: m.class_ for m in Base.registry.mappers}
_PLATFORM_TABLES = frozenset(n for n, m in _MODELS.items() if issubclass(m, PlatformMixin))
#: Table -> the column that confines it to a scope.
_FILTER_COLUMN = {
    name: "id" if model in _IDENTITY else "workspace_id"
    for name, model in _MODELS.items()
    if name not in _PLATFORM_TABLES
}

#: Columns that hold another tenant row's id without a database foreign key.
#: Real foreign keys are found by themselves. ``tests/isolation/test_guard.py``
#: fails on an ``*_id`` column of a tenant table that is neither here, a foreign
#: key, nor listed there as "not a reference".
SOFT_REFERENCES: dict[str, dict[str, str]] = {
    "calls": {
        "contact_id": "contacts", "brief_id": "call_briefs", "attempt_id": "brief_attempts",
        "principal_user_id": "users",
    },
    "call_briefs": {
        "user_id": "users", "parent_brief_id": "call_briefs", "root_brief_id": "call_briefs",
        "contact_id": "contacts",
    },
    "campaign_contacts": {"contact_id": "contacts", "last_call_id": "calls"},
    "connector_accounts": {"user_id": "users"},
    "consent_records": {"contact_id": "contacts"},
    "contacts": {"last_call_id": "calls"},
    "deferred_batches": {"user_id": "users", "call_id": "calls"},
    "dnc_entries": {"call_id": "calls"},
    "notes": {"user_id": "users", "call_id": "calls"},
    "oauth_states": {"user_id": "users"},
    "pending_confirmations": {"call_id": "calls"},
    "phone_numbers": {"fallback_agent_id": "agents"},
    "tasks": {"user_id": "users", "call_id": "calls", "remind_brief_id": "call_briefs"},
    "tool_policies": {"user_id": "users"},
    "user_phones": {"user_id": "users"},
    "user_profile": {"personal_agent_id": "agents", "escalation_phone_id": "user_phones"},
}


def _references(table_name: str) -> dict[str, str]:
    """Column -> table it points at, for the columns the guard verifies."""
    table = Base.metadata.tables[table_name]
    found = {
        fk.parent.name: fk.column.table.name
        for fk in table.foreign_keys
        if fk.column.table.name in _FILTER_COLUMN
    }
    return {**found, **SOFT_REFERENCES.get(table_name, {})}


REFERENCES: dict[str, dict[str, str]] = {name: _references(name) for name in _FILTER_COLUMN}


def _scope_value(table_name: str, scope: Scope) -> str | None:
    return scope.user_id if table_name == User.__tablename__ else scope.workspace_id


# --------------------------------------------------------------------------- #
#  ORM layer
# --------------------------------------------------------------------------- #

#: Execution option on statements the ORM layer has filtered or inspected.
_MARK = "voxa_guarded"
#: True while a flush runs; ``before_flush`` has vetted every row it writes.
_flushing: ContextVar[bool] = ContextVar("voxa_guard_flush", default=False)


def _criteria(scope: Scope) -> Iterator[Any]:
    # Locals, not attributes: SQLAlchemy turns a lambda's closure variables into
    # bound parameters, so cached SQL never carries another request's workspace.
    workspace_id, user_id = scope.workspace_id, scope.user_id
    for mixin in _TENANT:
        yield with_loader_criteria(
            mixin, lambda cls: cls.workspace_id == workspace_id, include_aliases=True
        )
    yield with_loader_criteria(Workspace, Workspace.id == workspace_id, include_aliases=True)
    yield with_loader_criteria(
        User, User.id == user_id if user_id else false(), include_aliases=True
    )


class GuardedSession(Session):
    """The only session class the application uses; see :func:`install_guard`."""

    def flush(self, objects: Any = None) -> None:
        token = _flushing.set(True)
        try:
            super().flush(objects)
        finally:
            _flushing.reset(token)

    def _identity_lookup(self, mapper: Any, *args: Any, **kwargs: Any) -> Any:
        """Hide rows this session loaded earlier under another scope.

        ``session.get`` and many-to-one loads answer from the identity map
        without any SQL, so no filter could catch them. Same extension point as
        SQLAlchemy's own ``ShardedSession``.
        """
        found = super()._identity_lookup(mapper, *args, **kwargs)
        scope = current.get()
        if isinstance(scope, Scope) and not in_platform_read() and not _visible(found, scope):
            return None  # falls through to a filtered SELECT
        return found


def _visible(obj: Any, scope: Scope) -> bool:
    if not isinstance(obj, (*_TENANT, *_IDENTITY)):
        return True
    table = obj.__tablename__
    column = _FILTER_COLUMN[table]
    # From the instance dict: reading an expired attribute would query.
    return inspect(obj).dict.get(column) == _scope_value(table, scope)


@event.listens_for(GuardedSession, "do_orm_execute")
def _on_execute(state: ORMExecuteState) -> None:
    scope = current.get()
    if not isinstance(scope, Scope):
        return  # no scope and system scope are settled by the SQL layer
    if in_platform_read():
        if not state.is_select:
            raise CrossTenantWrite("platform_read() allows SELECT only")
        return
    if not state.is_orm_statement:
        return  # unmarked: the SQL layer refuses it if it names a tenant table
    for element in visitors.iterate(state.statement):
        raw = element.text if isinstance(element, TextClause) else (
            element.name if getattr(element, "is_literal", False) else ""
        )
        if raw and _TABLE_NAME.search(raw):
            raise UnguardedStatement(f"raw SQL naming a tenant table inside a query: {raw[:80]!r}")

    if state.is_insert:
        state.statement = _checked_insert(state, scope)
    elif state.is_column_load:
        # refresh() and expired attributes: SQLAlchemy skips loader criteria here.
        model = state.bind_mapper.class_
        if issubclass(model, (*_TENANT, *_IDENTITY)):
            column = getattr(model, _FILTER_COLUMN[model.__tablename__])
            state.statement = state.statement.where(
                column == _scope_value(model.__tablename__, scope)
            )
    else:
        if state.is_update:
            _check_values(state, scope, [_plain(state.statement._values or {})])
        state.statement = state.statement.options(*_criteria(scope))
    state.update_execution_options(**{_MARK: scope.workspace_id})


def _plain(values: dict[Any, Any]) -> dict[str, Any]:
    """``{column name: value}`` from the key and value types SQLAlchemy accepts."""
    return {
        getattr(k, "key", k): v.value if isinstance(v, BindParameter) else v
        for k, v in values.items()
    }


def _checked_insert(state: ORMExecuteState, scope: Scope) -> Any:
    stmt = state.statement
    table = stmt.table.name
    if stmt.select is not None:
        raise UnguardedStatement(f"INSERT ... SELECT into {table}: its rows cannot be checked")

    base = _plain(stmt._values or {})
    columns = [c.key for c in stmt.table.columns]
    rows = [
        {**base, **(_plain(row) if isinstance(row, dict) else dict(zip(columns, row)))}
        for group in stmt._multi_values
        for row in group
    ] or [base]
    params = state.parameters or {}
    rows = [
        {**row, **_plain(extra)}
        for row in rows
        for extra in (params if isinstance(params, (list, tuple)) else [params])
    ]
    if table in _FILTER_COLUMN:
        if table in (Workspace.__tablename__, User.__tablename__):
            raise CrossTenantWrite(f"{table} rows are created in system_scope only")
        for row in rows:
            if row.get("workspace_id") != scope.workspace_id:
                raise CrossTenantWrite(
                    f"INSERT into {table} names workspace {row.get('workspace_id')!r}, "
                    f"not the current {scope.workspace_id!r}"
                )
        _check_values(state, scope, rows, table)

    conflict = getattr(stmt, "_post_values_clause", None)
    if isinstance(conflict, OnConflictDoUpdate) and table in _FILTER_COLUMN:
        # The conflicting row may be another workspace's: update only our own.
        mine = stmt.table.c.workspace_id == scope.workspace_id
        conflict = copy.copy(conflict)
        existing = conflict.update_whereclause
        conflict.update_whereclause = mine if existing is None else and_(existing, mine)
        stmt = stmt._generate()
        stmt._post_values_clause = conflict
    return stmt


def _check_values(
    state: ORMExecuteState, scope: Scope, rows: Iterable[dict[str, Any]], table: str | None = None
) -> None:
    table = table or state.statement.table.name
    wanted: set[tuple[str, Any]] = set()
    for row in rows:
        for column, target in REFERENCES.get(table, {}).items():
            value = row.get(column)
            if value is not None:
                if hasattr(value, "__clause_element__") or hasattr(value, "compile"):
                    raise UnguardedStatement(f"{table}.{column} is set from SQL; pass the id")
                wanted.add((target, value))
    _verify_references(state.session, scope, wanted)


@event.listens_for(GuardedSession, "before_flush")
def _before_flush(session: Session, _context: Any, _instances: Any) -> None:
    scope = current.get()
    if isinstance(scope, SystemScope):
        return
    pending, changed, deleted = list(session.new), list(session.dirty), list(session.deleted)
    if scope is None:
        if pending or changed or deleted:
            raise ScopeMissing("flush with no tenant or system scope set")
        return

    for obj in pending:
        if isinstance(obj, _TENANT) and obj.workspace_id is None:
            obj.workspace_id = scope.workspace_id
        elif isinstance(obj, _IDENTITY):
            raise CrossTenantWrite(f"{obj.__tablename__} rows are created in system_scope only")
    for obj in (*pending, *changed, *deleted):
        table = obj.__tablename__
        if isinstance(obj, PlatformMixin):
            raise CrossTenantWrite(f"{table} is a platform table: write it in system_scope")
        column = _FILTER_COLUMN[table]
        history = inspect(obj).attrs[column].history
        values = {getattr(obj, column), *(history.deleted or ())}
        if values != {_scope_value(table, scope)}:
            raise CrossTenantWrite(f"{table} row of {values} written from {scope.workspace_id!r}")

    wanted: set[tuple[str, Any]] = set()
    for obj in (*pending, *changed):
        mapper = inspect(obj).mapper
        for column, target in REFERENCES[obj.__tablename__].items():
            attribute = mapper.get_property_by_column(mapper.local_table.c[column]).key
            added = inspect(obj).attrs[attribute].history.added
            wanted.update((target, value) for value in added or () if value is not None)
    own = {(o.__tablename__, inspect(o).mapper.primary_key_from_instance(o)[0]) for o in pending}
    _verify_references(session, scope, wanted - own)


def _verify_references(session: Session, scope: Scope, wanted: set[tuple[str, Any]]) -> None:
    """Raise unless every ``(table, id)`` is a row the current workspace can see."""
    missing: dict[str, set[Any]] = {}
    for table, value in wanted:
        if table == User.__tablename__:
            # A job re-entering a workspace has no user to compare with.
            if scope.user_id is not None and value != scope.user_id:
                raise CrossTenantReference(f"user {value!r} is not the current user")
            continue
        key = inspect(_MODELS[table]).identity_key_from_primary_key((value,))
        known = session.identity_map.get(key)
        if known is None or not _visible(known, scope):
            missing.setdefault(table, set()).add(value)
    for table, values in missing.items():
        pk = inspect(_MODELS[table]).primary_key[0]
        column = getattr(_MODELS[table], inspect(_MODELS[table]).get_property_by_column(pk).key)
        with session.no_autoflush:
            found = set(session.execute(select(column).where(column.in_(values))).scalars())
        if values - found:
            raise CrossTenantReference(f"no {table} {sorted(map(str, values - found))} in this workspace")


# --------------------------------------------------------------------------- #
#  SQL layer
# --------------------------------------------------------------------------- #

_names = "|".join(sorted(_FILTER_COLUMN, key=len, reverse=True))
_all_names = "|".join(sorted(_MODELS, key=len, reverse=True))
_platform_names = "|".join(sorted(_PLATFORM_TABLES, key=len, reverse=True))

#: A guarded table named anywhere, but not ``alias.column``.
_TABLE_NAME = re.compile(rf'(?<![\w.$])(?:"?public"?\.)?"?(?:{_names})"?(?![\w.])', re.I)
_ANY_TABLE = re.compile(rf'(?<![\w.$])(?:"?public"?\.)?"?(?:{_all_names})"?(?![\w.])', re.I)
#: The same where SQLAlchemy puts a table: after FROM, JOIN, USING, UPDATE, "," or "(".
_FROM = re.compile(
    rf'(?:\bFROM|\bJOIN|\bUSING|\bUPDATE|\bONLY|,|\()\s*(?:"?public"?\.)?"?({_names})"?'
    r"(?:\s+AS\s+(\w+))?(?=[\s,)]|$)",
    re.I,
)
_INSERT = re.compile(r'\bINSERT\s+INTO\s+(?:"?public"?\.)?"?\w+"?\s*\([^)]*\)', re.I)
_CONFLICT = re.compile(r"\bON\s+CONFLICT\s*\([^)]*\)", re.I)
#: An assignment to the tenant key: SQLAlchemy qualifies the column everywhere else.
_SETS_WORKSPACE = re.compile(r"(?:\bSET|,)\s*workspace_id\s*=", re.I)
_WRITES = re.compile(r"\b(?:INSERT\s+INTO|DELETE\s+FROM|TRUNCATE|MERGE\s+INTO|UPDATE\s+[\w\".]+\s+SET)\b", re.I)
_WRITES_PLATFORM = re.compile(
    rf'\b(?:INSERT\s+INTO|DELETE\s+FROM|UPDATE|TRUNCATE(?:\s+TABLE)?|MERGE\s+INTO)\s+(?:ONLY\s+)?'
    rf'(?:"?public"?\.)?"?(?:{_platform_names})\b',
    re.I,
)
_FILTER = re.compile(r'(?<![\w."])"?(\w+)"?\.(workspace_id|id) = \$(\d+)')


class _Facts:
    """What the SQL layer needs to know about one SQL string."""

    __slots__ = ("guarded", "marked", "sets_workspace", "uses", "writes", "writes_platform")

    def __init__(self, sql: str) -> None:
        #: Names any table this module knows / one confined to a workspace.
        self.marked = bool(_ANY_TABLE.search(sql))
        self.guarded = bool(_TABLE_NAME.search(sql))
        self.writes = bool(_WRITES.search(sql))
        self.writes_platform = bool(_WRITES_PLATFORM.search(sql))
        self.sets_workspace = bool(_SETS_WORKSPACE.search(sql))
        body = _CONFLICT.sub(" ON CONFLICT ", _INSERT.sub(" INSERT ", sql))
        #: Per alias: the table, how often it is read, and the ``$n`` filtering it.
        self.uses: dict[str, tuple[str, int, tuple[int, ...]]] = {}
        for table, alias in _FROM.findall(body):
            name = alias or table
            count = self.uses.get(name, (table, 0, ()))[1] + 1
            filters = tuple(
                int(n) - 1
                for who, column, n in _FILTER.findall(body)
                if who == name and column == _FILTER_COLUMN[table.lower()]
            )
            self.uses[name] = (table.lower(), count, filters)


_facts = functools.lru_cache(maxsize=4096)(_Facts)


def _before_cursor_execute(
    _conn: Any, _cursor: Any, sql: str, parameters: Any, context: Any, executemany: bool
) -> None:
    facts = _facts(sql)
    if not facts.marked:
        return
    scope = current.get()
    if scope is None:
        raise ScopeMissing(f"no tenant or system scope is set for: {sql[:120]}")
    if in_platform_read() and not _flushing.get():
        if facts.writes:
            raise CrossTenantWrite("platform_read() allows SELECT only")
        return
    if isinstance(scope, SystemScope):
        return
    if facts.writes_platform:
        raise CrossTenantWrite(f"platform table written outside system_scope: {sql[:120]}")
    if _flushing.get() and facts.writes:
        return
    if not facts.guarded:
        return
    marked = context is not None and context.execution_options.get(_MARK) == scope.workspace_id
    if not marked:
        raise UnguardedStatement(
            "tenant tables are reachable only through ORM statements on a session "
            f"(no raw SQL, Core tables or bulk helpers): {sql[:120]}"
        )
    if facts.sets_workspace:
        raise CrossTenantWrite("workspace_id cannot be changed")
    for row in parameters if executemany else [parameters]:
        for name, (table, count, filters) in facts.uses.items():
            wanted = _scope_value(table, scope)
            if sum(row[i] == wanted for i in filters) < count:
                if table == User.__tablename__ and wanted is None:
                    continue  # filtered with false()
                raise UnguardedStatement(f"{name} is not filtered by workspace in: {sql[:200]}")


def install_guard(session_factory: async_sessionmaker, engine: AsyncEngine | None = None) -> None:
    """Make ``session_factory`` build guarded sessions and check all of ``engine``'s SQL."""
    session_factory.configure(sync_session_class=GuardedSession)
    if engine is not None:
        event.listen(engine.sync_engine, "before_cursor_execute", _before_cursor_execute)
