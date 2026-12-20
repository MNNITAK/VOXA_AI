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

The second layer reads SQL; it does not understand it. So constructs that could
make a filter that is present ineffective are refused outright in a tenant scope
(:class:`_Compiler`): raw fragments (an ``OR`` in one swallows the filter), word
operators, FULL JOIN, and writes nested in a SELECT. The errors say what to write
instead.

What each scope may do:

=================  =================================  ==========================
Scope              Tenant tables                      Platform tables
=================  =================================  ==========================
none               :class:`ScopeMissing`              :class:`ScopeMissing`
tenant             own rows only; raw SQL refused     read, except :data:`_CROSS_TENANT`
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

from sqlalchemy import and_, event, exists, false, inspect, select
from sqlalchemy.dialects.postgresql.asyncpg import PGCompiler_asyncpg
from sqlalchemy.dialects.postgresql.dml import OnConflictDoUpdate
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria
from sqlalchemy.sql import visitors
from sqlalchemy.sql.elements import BindParameter, ClauseElement

from control_plane.db.models import (
    Base,
    Job,
    OptionalWorkspaceMixin,
    PinAttempt,
    PlatformDnc,
    PlatformMixin,
    RateLimit,
    User,
    Workspace,
    WorkspaceMixin,
)
from control_plane.tenancy.platform import _active as _platform_reading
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
    "deferred_task_runs": {"task_id": "tasks"},
    "dnc_entries": {"call_id": "calls"},
    "lead_score_history": {"call_id": "calls"},
    "leads": {"assigned_user_id": "users", "last_call_id": "calls"},
    "notes": {"user_id": "users", "call_id": "calls"},
    "oauth_states": {"user_id": "users"},
    "pending_confirmations": {"call_id": "calls"},
    "phone_numbers": {"fallback_agent_id": "agents"},
    "tasks": {"user_id": "users", "call_id": "calls", "remind_brief_id": "call_briefs"},
    "tool_policies": {"user_id": "users"},
    "user_phones": {"user_id": "users"},
    "user_profile": {"personal_agent_id": "agents", "inbound_agent_id": "agents", "escalation_phone_id": "user_phones"},
}


#: Platform tables that tell one tenant about another: ``platform_read`` or
#: ``system_scope`` only. Their rows or keys hold user ids, workspace ids, phone
#: numbers or visitor addresses.
_CROSS_TENANT = frozenset({
    PlatformDnc.__tablename__, PinAttempt.__tablename__, RateLimit.__tablename__,
})

#: Columns of a tenant's own rows that decide what the platform lets it do.
_PLATFORM_OWNED = {
    "users": {"external_id", "is_active", "is_platform_admin"},
    "workspaces": {"api_key_hash", "clerk_org_id", "is_active", "owner_user_id", "trust_level"},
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


_workspaces = Workspace.__table__.alias("scope_workspace")


def _criteria(scope: Scope) -> Iterator[Any]:
    # Locals, not attributes: SQLAlchemy turns a lambda's closure variables into
    # bound parameters, so cached SQL never carries another request's workspace.
    workspace_id, user_id = scope.workspace_id, scope.user_id
    for mixin in _TENANT:
        yield with_loader_criteria(
            mixin, lambda cls: cls.workspace_id == workspace_id, include_aliases=True
        )
    yield with_loader_criteria(Workspace, Workspace.id == workspace_id, include_aliases=True)
    # Whoever built the scope may have paired the workspace with the wrong user.
    owns = exists().where(
        _workspaces.c.id == workspace_id, _workspaces.c.owner_user_id == User.id
    )
    yield with_loader_criteria(
        User, and_(User.id == user_id, owns) if user_id else false(), include_aliases=True
    )


class GuardedSession(Session):
    """The only session class the application uses; see :func:`install_guard`."""

    def flush(self, objects: Any = None) -> None:
        token = _flushing.set(True)
        # An autoflush may land inside platform_read(). What it writes is the
        # tenant's own work: check it as such, without the lifted filter.
        reading = _platform_reading.set(False)
        try:
            super().flush(objects)
        finally:
            _platform_reading.reset(reading)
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
            values = _plain(state.statement._values or {})
            _check_values(state, scope, [values, *_parameter_rows(state)])
        state.statement = state.statement.options(*_criteria(scope))
    state.update_execution_options(**{_MARK: scope.workspace_id})


def _parameter_rows(state: ORMExecuteState) -> list[dict[str, Any]]:
    params = state.parameters or {}
    return [_plain(p) for p in (params if isinstance(params, (list, tuple)) else [params])]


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
    if table == Job.__tablename__:
        for row in rows:
            _check_job_key(row.get("idempotency_key"), scope)
    # Checked apart as well as merged: which one wins is SQLAlchemy's business.
    given = [dict(row) for row in rows if row]
    extras = [extra for extra in _parameter_rows(state) if extra]
    rows = [{**row, **extra} for row in rows for extra in extras or [{}]]
    if table in _FILTER_COLUMN:
        if table in (Workspace.__tablename__, User.__tablename__):
            raise CrossTenantWrite(f"{table} rows are created in system_scope only")
        stated = [r for r in (*given, *extras) if "workspace_id" in r]
        for row in (*rows, *stated):
            if row.get("workspace_id") != scope.workspace_id:
                raise CrossTenantWrite(
                    f"INSERT into {table} names workspace {row.get('workspace_id')!r}, "
                    f"not the current {scope.workspace_id!r}"
                )
        _check_values(state, scope, [*given, *extras], table)

    conflict = getattr(stmt, "_post_values_clause", None)
    if isinstance(conflict, OnConflictDoUpdate) and table in _FILTER_COLUMN:
        # The conflicting row may be another workspace's: update only our own.
        mine = stmt.table.c.workspace_id == scope.workspace_id
        conflict = copy.copy(conflict)
        _check_values(state, scope, [_plain(dict(conflict.update_values_to_set))], table, conflict=True)
        existing = conflict.update_whereclause
        conflict.update_whereclause = mine if existing is None else and_(existing, mine)
        stmt = stmt._generate()
        stmt._post_values_clause = conflict
    return stmt


def _check_values(
    state: ORMExecuteState,
    scope: Scope,
    rows: Iterable[dict[str, Any]],
    table: str | None = None,
    *,
    conflict: bool = False,
) -> None:
    """Check the values a statement writes: links to other rows, and who may set what."""
    table = table or state.statement.table.name
    references = REFERENCES.get(table, {})
    wanted: set[tuple[str, Any]] = set()
    for row in rows:
        if owned := _PLATFORM_OWNED.get(table, set()) & row.keys():
            raise CrossTenantWrite(f"{table}.{min(owned)} is set in system_scope only")
        if table == Job.__tablename__:
            _check_job_key(row.get("idempotency_key"), scope)
        for column, target in references.items():
            value = row.get(column)
            if value is None:
                continue
            if _is_sql(value):
                # ``excluded.x`` is the value this same INSERT was checked for.
                if conflict and getattr(getattr(value, "table", None), "name", "") == "excluded":
                    continue
                raise UnguardedStatement(f"{table}.{column} is set from SQL; pass the id")
            wanted.add((target, value))
    _verify_references(state.session, scope, wanted)


def _is_sql(value: Any) -> bool:
    return isinstance(value, ClauseElement) or hasattr(value, "__clause_element__")


def _check_job_key(key: Any, scope: Scope) -> None:
    """``jobs.idempotency_key`` is unique across the platform: one tenant could
    block, or probe for, another's job."""
    if key is not None and not (
        isinstance(key, str) and key.startswith(f"{scope.workspace_id}:")
    ):
        raise CrossTenantWrite("jobs.idempotency_key must come from tenancy.queries.tenant_key()")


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
        state = inspect(obj)
        for name in _PLATFORM_OWNED.get(table, ()):
            if state.attrs[name].history.has_changes():
                raise CrossTenantWrite(f"{table}.{name} is set in system_scope only")
        # Loads the stored value if it is not known. A row this scope cannot see
        # has none, which raises or leaves a persistent row with only ``added``.
        history = state.attrs[column].load_history()
        values = [getattr(obj, column), *(history.deleted or ())]
        if any(_is_sql(v) or v != _scope_value(table, scope) for v in values) or (
            state.persistent and history.added
        ):
            raise CrossTenantWrite(f"{table} row of {values} written from {scope.workspace_id!r}")
        if table == Job.__tablename__ and state.attrs["idempotency_key"].history.added:
            _check_job_key(obj.idempotency_key, scope)

    wanted = _links(*pending, *changed)
    own = {(o.__tablename__, inspect(o).mapper.primary_key_from_instance(o)[0]) for o in pending}
    # A User may have been loaded elsewhere under a scope that pairs this
    # workspace with the wrong user: ask the workspace whose it is.
    users = {(User.__tablename__, o.id) for o in (*changed, *deleted) if isinstance(o, User)}
    _verify_references(session, scope, (wanted - own) | users)
    session.info[_VERIFIED] = wanted


@event.listens_for(GuardedSession, "after_flush")
def _after_flush(session: Session, _context: Any) -> None:
    """Check links the flush itself filled in, from relationships.

    Raising here still rolls the transaction back.
    """
    verified = session.info.pop(_VERIFIED, set())
    scope = current.get()
    if isinstance(scope, Scope):
        new = list(session.new)
        own = {(o.__tablename__, inspect(o).mapper.primary_key_from_instance(o)[0]) for o in new}
        _verify_references(session, scope, _links(*new, *session.dirty) - own - verified)


_VERIFIED = "voxa_guard_verified_links"


def _links(*objects: Any) -> set[tuple[str, Any]]:
    """``(table, id)`` for every link these objects are about to store."""
    wanted: set[tuple[str, Any]] = set()
    for obj in objects:
        mapper = inspect(obj).mapper
        for column, target in REFERENCES.get(obj.__tablename__, {}).items():
            attribute = mapper.get_property_by_column(mapper.local_table.c[column]).key
            for value in inspect(obj).attrs[attribute].history.added or ():
                if _is_sql(value):
                    raise UnguardedStatement(f"{obj.__tablename__}.{column} is set from SQL; pass the id")
                if value is not None:
                    wanted.add((target, value))
    return wanted


def _verify_references(session: Session, scope: Scope, wanted: set[tuple[str, Any]]) -> None:
    """Raise unless every ``(table, id)`` is a row the current workspace can see."""
    missing: dict[str, set[Any]] = {}
    for table, value in wanted:
        if table == User.__tablename__:
            # Not by reading ``users``: a job re-entering a workspace has no user
            # in scope. The workspace knows whose it is.
            owner = select(Workspace.id).where(Workspace.owner_user_id == value)
            with session.no_autoflush:
                if session.execute(owner).first() is None:
                    raise CrossTenantReference(f"user {value!r} does not own this workspace")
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

#: ``public.`` or ``database.public.``; a bare ``x.`` is an alias, not a schema.
_SCHEMA = r'(?:(?:"?\w+"?\.)?"?public"?\.)?'
_names = "|".join(sorted(_FILTER_COLUMN, key=len, reverse=True))
_all_names = "|".join(sorted(_MODELS, key=len, reverse=True))
_platform_names = "|".join(sorted(_PLATFORM_TABLES, key=len, reverse=True))

#: A guarded table named anywhere, but not ``alias.column``.
_TABLE_NAME = re.compile(rf'(?<![\w.$]){_SCHEMA}"?(?:{_names})"?(?![\w.])', re.I)
_ANY_TABLE = re.compile(rf'(?<![\w.$]){_SCHEMA}"?(?:{_all_names})"?(?![\w.])', re.I)
_CROSS_TENANT_NAME = re.compile(
    rf'(?<![\w.$])(?:{_SCHEMA})"?(?:{"|".join(_CROSS_TENANT)})"?(?![\w.])', re.I
)
#: The same where SQLAlchemy puts a table: after FROM, JOIN, USING, UPDATE, "," or "(".
_FROM = re.compile(
    rf'(?:\bFROM|\bJOIN|\bUSING|\bUPDATE|\bONLY|,|\()\s*{_SCHEMA}"?({_names})"?'
    r'(?:\s+AS\s+("[^"]+"|\w+))?(?=[\s,)]|$)',
    re.I,
)
_INSERT = re.compile(rf'\bINSERT\s+INTO\s+{_SCHEMA}"?\w+"?\s*\([^)]*\)', re.I)
_CONFLICT = re.compile(r"\bON\s+CONFLICT\s*\([^)]*\)", re.I)
#: An assignment to the tenant key: SQLAlchemy qualifies the column everywhere else.
_SETS_WORKSPACE = re.compile(r"(?:\bSET|,)\s*workspace_id\s*=", re.I)
_WRITES = re.compile(
    r"\b(?:INSERT\s+INTO|DELETE\s+FROM|TRUNCATE|MERGE\s+INTO"
    r"|UPDATE\s+(?:ONLY\s+)?[\w\".]+(?:\s+(?:AS\s+)?[\w\"]+)?\s+SET)\b",
    re.I,
)
_WRITES_PLATFORM = re.compile(
    rf'\b(?:INSERT\s+INTO|DELETE\s+FROM|UPDATE|TRUNCATE(?:\s+TABLE)?|MERGE\s+INTO)\s+(?:ONLY\s+)?'
    rf'{_SCHEMA}"?(?:{_platform_names})\b',
    re.I,
)
#: One whole condition: ``agents.workspace_id = $2::VARCHAR``.
_FILTER = re.compile(r'("[^"]+"|\w+)\.(workspace_id|id) = \$(\d+)(?:::\w+)?')
_STRING = re.compile(r"'(?:[^']|'')*'")
_CASE = re.compile(r"\bCASE\b.*?\bEND\b", re.I | re.S)
_SUBQUERY = re.compile(r"\s*(?:SELECT|WITH)\b", re.I)
#: ``JOIN (a JOIN b ON ...)``: parentheses that only group tables.
_JOIN_GROUP = re.compile(rf'\s*{_SCHEMA}"?\w+"?(?:\s+AS\s+(?:"[^"]+"|\w+))?\s+(?:LEFT\s+OUTER\s+)?JOIN\b', re.I)
_SET_OPERATOR = re.compile(r"\b(?:UNION|INTERSECT|EXCEPT)\b", re.I)
_CLAUSE = re.compile(
    r"\b(LEFT OUTER JOIN|JOIN|WHERE|SELECT|(?<!IS DISTINCT )(?<!IS NOT DISTINCT )FROM|USING|SET|GROUP BY|HAVING|ORDER BY|LIMIT|OFFSET"
    r"|WINDOW|FOR (?:NO KEY )?UPDATE|FOR (?:KEY )?SHARE|RETURNING)\b",
    re.I,
)
_OR = re.compile(r"\bOR\b", re.I)
_AND = re.compile(r"\bAND\b", re.I)


def _blocks(sql: str) -> list[tuple[str, str]]:
    """Each SELECT (or UPDATE, DELETE) of ``sql``, apart from those nested in it.

    As ``(text, outline)``: the outline leaves out what parentheses hold, so a
    condition in it applies to the whole block.
    """
    done: list[tuple[str, str]] = []
    # One [kind, text, outline] per open parenthesis.
    stack: list[list[str]] = [["query", "", ""]]

    def close(frame: list[str]) -> None:
        done.extend(
            zip(_SET_OPERATOR.split(frame[1]), _SET_OPERATOR.split(frame[2]), strict=True)
        )

    sql = _STRING.sub("''", sql)
    position = 0
    for match in re.finditer(r"[()]", sql):
        top, between = stack[-1], sql[position : match.start()]
        position = match.end()
        top[1] += between
        top[2] += between
        if match.group() == "(":
            kind = "query" if _SUBQUERY.match(sql, position) else (
                "group" if _JOIN_GROUP.match(sql, position) else "other"
            )
            stack.append([kind, "", ""])
        elif len(stack) > 1:
            kind, text, outline = stack.pop()
            if kind == "query":
                close([kind, text, outline])
                text = outline = " "
            stack[-1][1] += f"({text})"
            stack[-1][2] += f" {outline} " if kind == "group" else "()"
    stack[-1][1] += sql[position:]
    stack[-1][2] += sql[position:]
    for frame in stack:
        close(frame)
    return done


def _conditions(outline: str) -> Iterator[tuple[str, str]]:
    """``(condition, joined)`` for what each row of the block must satisfy.

    ``joined`` is the clause of an outer join, whose condition confines only the
    table it joins; empty for any other.
    """
    parts = _CLAUSE.split(_CASE.sub("CASE", outline))
    for keyword, clause in zip(parts[1::2], parts[2::2], strict=True):
        keyword = keyword.upper()
        if keyword == "WHERE":
            condition = clause
        elif keyword.endswith("JOIN"):
            condition = re.split(r"\bON\b", clause, maxsplit=1, flags=re.I)[-1]
        else:
            continue
        if not _OR.search(condition):
            for part in _AND.split(condition):
                yield part.strip(), clause if keyword.startswith("LEFT") else ""


_NUMBER_OR_STAR = re.compile(r"\*|\d+")
#: Symbols bind tighter than AND. Words (``OR``) may not, and ``--`` is a comment.
_SAFE_OPERATOR = re.compile(r"(?!.*(?:--|/\*))[-+*/<>=~!@#%^&|?]+")


class _Compiler(PGCompiler_asyncpg):
    """Notes what a statement contains while it is rendered.

    Everything that becomes SQL passes through here, wherever it was attached
    (WHERE, ON, loader options, prefixes), and the notes are cached with the SQL.
    """

    #: What makes the statement unfit for a tenant scope, or None.
    voxa_refusal: str | None = None
    voxa_writes = 0
    voxa_selects = 0

    def _refuse(self, why: str) -> None:
        self.voxa_refusal = self.voxa_refusal or why

    def visit_textclause(self, textclause: Any, *args: Any, **kw: Any) -> str:
        self._refuse(f"raw SQL fragment {textclause.text[:60]!r}: write it with column expressions")
        return super().visit_textclause(textclause, *args, **kw)

    def visit_column(self, column: Any, *args: Any, **kw: Any) -> str:
        if column.is_literal and not _NUMBER_OR_STAR.fullmatch(column.name):
            self._refuse(f"literal_column({column.name[:60]!r}): write it with column expressions")
        return super().visit_column(column, *args, **kw)

    def _check_operator(self, operator: Any) -> None:
        if not _SAFE_OPERATOR.fullmatch(operator.opstring):
            self._refuse(f"operator {operator.opstring!r}: use or_(), and_(), func or a column method")

    def visit_custom_op_binary(self, element: Any, operator: Any, **kw: Any) -> str:
        self._check_operator(operator)
        return super().visit_custom_op_binary(element, operator, **kw)

    def visit_custom_op_unary_operator(self, element: Any, operator: Any, **kw: Any) -> str:
        self._check_operator(operator)
        return super().visit_custom_op_unary_operator(element, operator, **kw)

    def visit_custom_op_unary_modifier(self, element: Any, operator: Any, **kw: Any) -> str:
        self._check_operator(operator)
        return super().visit_custom_op_unary_modifier(element, operator, **kw)

    def get_statement_hint_text(self, hint_texts: Any) -> str:
        self._refuse("statement hint: raw SQL")
        return super().get_statement_hint_text(hint_texts)

    def visit_join(self, join: Any, *args: Any, **kw: Any) -> str:
        if join.full:
            self._refuse("FULL JOIN returns rows its filter rejects: use two LEFT JOINs and union()")
        return super().visit_join(join, *args, **kw)

    def visit_select(self, *args: Any, **kw: Any) -> str:
        self.voxa_selects += 1
        return super().visit_select(*args, **kw)

    def visit_insert(self, *args: Any, **kw: Any) -> str:
        self.voxa_writes += 1
        return super().visit_insert(*args, **kw)

    def visit_update(self, *args: Any, **kw: Any) -> str:
        self.voxa_writes += 1
        return super().visit_update(*args, **kw)

    def visit_delete(self, *args: Any, **kw: Any) -> str:
        self.voxa_writes += 1
        return super().visit_delete(*args, **kw)


class _Facts:
    """What the SQL layer needs to know about one SQL string."""

    __slots__ = (
        "cross_tenant", "guarded", "is_write", "marked", "sets_workspace", "uses", "writes",
        "writes_platform",
    )

    def __init__(self, sql: str) -> None:
        #: Names any table this module knows / one confined to a workspace.
        self.marked = bool(_ANY_TABLE.search(sql))
        self.guarded = bool(_TABLE_NAME.search(sql))
        self.cross_tenant = bool(_CROSS_TENANT_NAME.search(sql))
        self.is_write = sql.lstrip()[:6].upper() in ("INSERT", "UPDATE", "DELETE")
        self.writes = bool(_WRITES.search(sql))
        self.writes_platform = bool(_WRITES_PLATFORM.search(sql))
        self.sets_workspace = bool(_SETS_WORKSPACE.search(sql))
        body = _CONFLICT.sub(" ON CONFLICT ", _INSERT.sub(" INSERT ", sql))
        #: Per use of a table: its name there, the table, and the ``$n`` filtering it.
        #: None in their place: the block returns no rows at all.
        self.uses: list[tuple[str, str, tuple[int, ...] | None]] = []
        for text, outline in _blocks(body):
            conditions = list(_conditions(outline))
            for table, alias in _FROM.findall(text):
                name, table = alias or table, table.lower()
                # The table's own outer join counts; another table's does not.
                mine = [
                    c
                    for c, joined in conditions
                    if not joined or any((a or t) == name for t, a in _FROM.findall(f",{joined}"))
                ]
                found = [m for c in mine if (m := _FILTER.fullmatch(c))]
                filters = tuple(
                    int(m[3]) - 1
                    for m in found
                    if m[1].strip('"') == name.strip('"') and m[2] == _FILTER_COLUMN[table]
                )
                self.uses.append((name, table, None if "false" in mine else filters))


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
    compiled = getattr(context, "compiled", None)
    nested_writes = getattr(compiled, "voxa_writes", 0) > facts.is_write
    if in_platform_read():
        if facts.writes or nested_writes:
            raise CrossTenantWrite("platform_read() allows SELECT only")
        return
    if isinstance(scope, SystemScope):
        return
    if facts.cross_tenant:
        raise CrossTenantWrite("this table describes other tenants: use platform_read() in compliance/, else system_scope()")
    if facts.writes_platform:
        raise CrossTenantWrite(f"platform table written outside system_scope: {sql[:120]}")
    if refusal := getattr(compiled, "voxa_refusal", None):
        raise UnguardedStatement(f"refused in a tenant scope: {refusal}")
    if nested_writes:
        raise UnguardedStatement("a write inside a SELECT or WITH: run it as its own statement")
    if _flushing.get() and facts.writes:
        if getattr(compiled, "voxa_selects", 1):
            raise UnguardedStatement(
                "a subquery as an attribute value is not filtered: run the query first"
            )
        return
    if not facts.guarded:
        return
    marked = context is not None and context.execution_options.get(_MARK) == scope.workspace_id
    if not marked:
        raise UnguardedStatement(
            "SQLAlchemy does not see a mapped class in this statement, so it is not filtered. "
            "If it selects only extract(), percentile_*() or an ordered array_agg(): add "
            ".select_from(Model). For exists(): select(select(Model.id).where(...).exists()). "
            "Raw SQL, Core tables and bulk helpers: use an ORM statement on a session. "
            f"SQL: {sql[:120]}"
        )
    if facts.sets_workspace:
        raise CrossTenantWrite("workspace_id cannot be changed")
    for row in parameters if executemany else [parameters]:
        for name, table, filters in facts.uses:
            wanted = _scope_value(table, scope)
            if filters is not None and not any(row[i] == wanted for i in filters):
                raise UnguardedStatement(
                    f"{name} is not filtered by workspace in one of its queries. "
                    "A Core table: use the mapped class. A label with a table's name: rename it. "
                    "joinedload(innerjoin=True) inside another joinedload: leave innerjoin out, "
                    "or use selectinload(). A second table in UPDATE or DELETE: use an IN "
                    "subquery. SQL: " + sql[:200]
                )


def install_guard(session_factory: async_sessionmaker, engine: AsyncEngine | None = None) -> None:
    """Make ``session_factory`` build guarded sessions and check all of ``engine``'s SQL."""
    session_factory.configure(sync_session_class=GuardedSession)
    if engine is not None:
        engine.sync_engine.dialect.statement_compiler = _Compiler
        event.listen(engine.sync_engine, "before_cursor_execute", _before_cursor_execute)
