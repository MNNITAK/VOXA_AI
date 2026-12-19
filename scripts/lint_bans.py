"""Project lint bans that ruff and import-linter cannot express (ARCHITECTURE §6.8, §14).

    python -m scripts.lint_bans

Parses every first-party Python file (tests and migrations excluded) and reports
uses of something only one module may touch, e.g. a SIP dial outside
``telephony.py``. Standard library only, so CI runs it without installing the app.

Code that broke a rule before the rule existed is listed in :data:`EXCEPTIONS`,
each entry with the workstream that removes it. An entry that no longer matches
anything is an error: delete it in the same PR. Do not add entries for new code.

These are tripwires for honest mistakes, not a sandbox: code that sets out to
hide a name from a syntax-tree scan can. Known limits:

* ``from module import *``, and a banned name re-exported under another name.
* Calls made by name through a registry, a subprocess, or a hand-written HTTP
  client that builds the SIP endpoint's path from pieces.
* SQL strings built at run time and passed to a driver method (``conn.execute(sql)``),
  COPY through ``copy_records_to_table``, and views or functions over tenant tables.
* A session under an unusual name whose model argument is a variable:
  ``s.get(model, id)``.
"""

from __future__ import annotations

import ast
import re
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SELF = Path(__file__).resolve()  # names everything it bans
SKIPPED_DIRS = {"tests", "migrations", "dashboard", "node_modules", "venv", "build", "dist", "data"}


@dataclass(frozen=True)
class SymbolBan:
    """``names`` may be referenced only from ``allowed`` (files, or directories ending in /)."""

    rule: str
    names: frozenset[str]
    allowed: tuple[str, ...]
    why: str
    #: Directories the rule covers; empty means the whole repository.
    within: tuple[str, ...] = ()
    #: The names are ordinary words, so as strings they count only inside ``getattr``.
    words: bool = False


TELEPHONY = "control_plane/services/telephony.py"
LEGACY_CALLS = "control_plane/services/calls.py"

SYMBOL_BANS = (
    SymbolBan(
        "sip-dial",
        frozenset(
            {
                "create_sip_participant",
                "CreateSIPParticipantRequest",
                "CreateSIPParticipant",
                # LiveKit helpers that dial; tests check this list against the installed SDK.
                "add_sip_participant",
                "WarmTransferTask",
                "TwilioConnectorWarmTransferTask",
                "connect_twilio_call",
                "ConnectTwilioCallRequest",
                "ConnectTwilioCall",
                "dial_whatsapp_call",
                "DialWhatsAppCallRequest",
                "DialWhatsAppCall",
            }
        ),
        (TELEPHONY,),
        "only services/telephony.py may dial (§6.8)",
    ),
    SymbolBan(
        "sip-transfer",
        frozenset({"transfer_sip_participant", "TransferSIPParticipantRequest", "TransferSIPParticipant"}),
        (TELEPHONY, "worker/transport.py"),
        "only telephony.py and worker/transport.py may transfer a SIP leg (§6.8)",
    ),
    SymbolBan(
        "place-call",
        frozenset({"place_call"}),
        (TELEPHONY, "control_plane/scheduler/dialer.py", "control_plane/sim/"),
        "only the scheduler's dialer and sim/ may call place_call (§6.8)",
    ),
    SymbolBan(
        "legacy-dial",
        frozenset({"launch", "launch_batch", "retry_failed"}),
        (LEGACY_CALLS,),
        "legacy dial path around the brief dialer; no new callers (§5)",
        words=True,
    ),
    SymbolBan(
        "dial-permit",
        frozenset({"issue_permit"}),
        ("control_plane/compliance/gate.py", "control_plane/compliance/permit.py"),
        "only can_dial() may issue a dial permit (§6.1)",
    ),
    SymbolBan(
        "platform-read",
        frozenset({"platform_read"}),
        ("control_plane/compliance/", "control_plane/tenancy/platform.py"),
        "platform_read() lifts tenant isolation; only compliance/ may use it (§1.3)",
    ),
    SymbolBan(
        "provider-chain",
        frozenset(
            {
                "build_chain",
                "build_llm_chain",
                "build_stt_chain",
                "build_tts_chain",
                "get_class",
                "ProviderChainRuntime",
            }
        ),
        ("control_plane/metering/",),
        "control-plane provider calls go through metering.MeteredLLM (§6.7)",
        within=("control_plane/",),
    ),
)

#: Raw SQL on tenant tables skips the ORM tenancy guard (§2.2).
RAW_SQL_ALLOWED = ("control_plane/scheduler/claim.py", "control_plane/db/migrate.py")
API_DIR = "control_plane/api/"
CLOCK_INJECTED_DIRS = ("control_plane/scheduler/", "control_plane/jobs/")
SCHEDULER_DIR = "control_plane/scheduler/"
#: What the scheduler may import from the control plane (§1.3): four packages,
#: the leaf modules and the database. import-linter cannot say this: it has no
#: allow-list, and its layers would also judge what those packages import.
SCHEDULER_IMPORTS = tuple(
    f"control_plane.{name}"
    for name in (
        "scheduler",
        "briefs",
        "compliance",
        "jobs",
        "services.telephony",
        "auth",
        "crypto",
        "db",
        "events",
        "metering",
        "security",
        "tenancy",
    )
)
SQL_CLOCK = re.compile(
    r"\b(now|clock_timestamp|statement_timestamp|transaction_timestamp)\s*\(\s*\)"
    r"|\b(current_timestamp|localtimestamp)\b",
    re.IGNORECASE,
)
SQL_CLOCK_FUNCS = {
    "now",
    "current_timestamp",
    "localtimestamp",
    "clock_timestamp",
    "statement_timestamp",
    "transaction_timestamp",
}
SQL_TEXT_FUNCS = {"text", "TextClause", "literal_column"}
#: asyncpg and DB-API methods that take a statement string.
DRIVER_METHODS = {"execute", "executemany", "fetch", "fetchrow", "fetchval", "cursor", "prepare", "scalar", "scalars"}
TENANT_MIXINS = {"WorkspaceMixin", "OptionalWorkspaceMixin"}

Key = tuple[str, str, str]  # rule, file, enclosing function


def _exceptions(rule: str, path: str, owner: str, *functions: str) -> dict[Key, str]:
    return {(rule, path, function): owner for function in functions}


#: Temporary. (rule, file, enclosing function) -> workstream that removes it.
EXCEPTIONS: dict[Key, str] = {
    **_exceptions("place-call", "control_plane/services/calls.py", "W0-3, then F2", "_dispatch"),
    **_exceptions(
        "legacy-dial",
        "control_plane/api/calls.py",
        "W0-3, then F2",
        "create_call",
        "create_batch",
        "retry_call",
        "retry_all_failed",
    ),
    **_exceptions("legacy-dial", "control_plane/api/campaigns.py", "W0-3, then F2", "start_campaign"),
    **_exceptions("legacy-dial", "scripts/make_test_agent.py", "W0-3, then F2", "run"),
    **_exceptions("provider-chain", "control_plane/api/providers.py", "F3", "list_voices", "test_chain"),
    **_exceptions("provider-chain", "control_plane/services/credentials.py", "F3", "_probe"),
    **_exceptions(
        "session-get",
        "control_plane/api/agents.py",
        "W0-T",
        "get_agent",
        "update_agent",
        "delete_agent",
        "duplicate_agent",
    ),
    **_exceptions("session-get", "control_plane/api/calls.py", "W0-T", "get_call", "hangup_call"),
    **_exceptions(
        "session-get",
        "control_plane/api/campaigns.py",
        "W0-T",
        "create_campaign",
        "get_campaign",
        "start_campaign",
        "pause_campaign",
        "resume_campaign",
        "delete_campaign",
    ),
    **_exceptions(
        "session-get",
        "control_plane/api/contacts.py",
        "W0-T",
        "get_contact",
        "update_contact",
        "delete_contact",
    ),
    **_exceptions(
        "session-get",
        "control_plane/api/numbers.py",
        "W0-T",
        "add_number",
        "update_number",
        "delete_number",
    ),
    **_exceptions("session-get", "control_plane/api/providers.py", "W0-T", "delete_profile"),
    **_exceptions("session-get", "control_plane/api/vad.py", "W0-T", "_require_call"),
    **_exceptions("session-get", "control_plane/api/deps.py", "W0-T", "require_call"),
    **_exceptions("session-get", "control_plane/api/internal.py", "W0-T", "_handle_ingest"),
}


@dataclass(frozen=True)
class Violation:
    rule: str
    path: str
    line: int
    function: str
    message: str

    @property
    def key(self) -> Key:
        return (self.rule, self.path, self.function)


def _inside(path: str, places: tuple[str, ...]) -> bool:
    return any(path.startswith(p) if p.endswith("/") else path == p for p in places)


def _docstrings(tree: ast.AST) -> set[int]:
    """ids of string nodes that are bare statements: docstrings, and strings nobody reads."""
    return {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }


def _walk(node: ast.AST, function: str = "<module>") -> Iterator[tuple[ast.AST, str]]:
    """Every node with the dotted name of the function or class around it."""
    for child in ast.iter_child_nodes(node):
        yield child, function
        inner = function
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            inner = child.name if function == "<module>" else f"{function}.{child.name}"
        yield from _walk(child, inner)


def _names(node: ast.AST) -> Iterator[str]:
    """Identifiers this node refers to. Definitions (``def place_call``) are not references."""
    if isinstance(node, ast.Name):
        yield node.id
    elif isinstance(node, ast.Attribute):
        yield node.attr
    elif isinstance(node, ast.alias):
        yield node.name.rpartition(".")[2]
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
        # getattr(x, "place_call"), "pkg.mod.place_call", "/twirp/livekit.SIP/CreateSIPParticipant"
        yield re.split(r"[./:]", node.value)[-1]


def _sql_text_names(tree: ast.AST) -> tuple[set[str], set[str]]:
    """Local names bound to ``sqlalchemy.text``, and to modules that expose it."""
    functions: set[str] = set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "sqlalchemy":
            for alias in node.names:
                if alias.name in SQL_TEXT_FUNCS:
                    functions.add(alias.asname or alias.name)
                else:
                    modules.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] == "sqlalchemy":
                    modules.add(alias.asname or "sqlalchemy")
    return functions, modules


def _is_raw_sql(call: ast.Call, functions: set[str], modules: set[str]) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id in functions
    if isinstance(func, ast.Attribute):
        if func.attr == "exec_driver_sql":
            return True
        root = func.value
        while isinstance(root, ast.Attribute):
            root = root.value
        return func.attr in SQL_TEXT_FUNCS and isinstance(root, ast.Name) and root.id in modules
    return False


def _takes_sql(call: ast.Call) -> bool:
    """Calls that look like a driver method, or like ``text`` re-exported by a local module."""
    if isinstance(call.func, ast.Name):
        return call.func.id in SQL_TEXT_FUNCS
    return isinstance(call.func, ast.Attribute) and call.func.attr in SQL_TEXT_FUNCS | DRIVER_METHODS


def _string_constants(tree: ast.Module) -> dict[str, str]:
    """Module-level ``NAME = "..."``."""
    return {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _sql_argument(call: ast.Call, constants: Mapping[str, str]) -> str | None:
    """The statement a call is given, if it is a literal or a module-level constant."""
    sql = call.args[0] if call.args else next((k.value for k in call.keywords), None)
    if isinstance(sql, ast.Name):
        return constants.get(sql.id)
    return sql.value if isinstance(sql, ast.Constant) and isinstance(sql.value, str) else None


def _func_aliases(tree: ast.AST) -> set[str]:
    """Names ``sqlalchemy.func`` goes by in this file."""
    return {"func"} | {
        alias.asname
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name == "func" and alias.asname
    }


def _legacy_calls_aliases(tree: ast.AST) -> set[str]:
    """Names the module ``services.calls`` goes by in this file."""
    aliases = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[-1] == "services":
            aliases |= {a.asname or a.name for a in node.names if a.name == "calls"}
        elif isinstance(node, ast.Import):
            aliases |= {a.asname or "calls" for a in node.names if a.name.endswith("services.calls")}
    return aliases


def _is_private_dispatch(node: ast.AST, legacy_modules: set[str]) -> bool:
    """``_dispatch`` of services.calls. Other classes may have a method of that name."""
    if isinstance(node, ast.ImportFrom):
        return (node.module or "").endswith("services.calls") and any(
            alias.name == "_dispatch" for alias in node.names
        )
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "_dispatch"
        and bool(legacy_modules & set(_names(node.value)))
    )


def _is_model_get(call: ast.Call) -> bool:
    """``session.get(Model, id)``, whatever the session is called."""
    func = call.func
    if not isinstance(func, ast.Attribute) or func.attr not in {"get", "get_one"}:
        return False
    receiver = func.value
    name = receiver.id if isinstance(receiver, ast.Name) else getattr(receiver, "attr", "")
    if "session" in name.lower() or name == "db":
        return True
    entity = next((k.value for k in call.keywords if k.arg == "entity"), None)
    first = call.args[0] if call.args else entity
    model = first.id if isinstance(first, ast.Name) else getattr(first, "attr", "")
    return model[:1].isupper() and not model.isupper()


def _imported(node: ast.AST, path: str) -> Iterator[str]:
    """Full dotted names an import statement brings in, relative imports resolved."""
    if isinstance(node, ast.Import):
        yield from (alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
        package = path.split("/")[: -node.level] if node.level else []
        module = ".".join([*package, *([node.module] if node.module else [])])
        yield from (f"{module}.{alias.name}" for alias in node.names)


def tenant_tables(root: Path) -> set[str]:
    """Tables whose model carries a tenant marker, read from the models' source."""
    tables = set()
    for file in sorted((root / "control_plane/db/models").glob("*.py")):
        for node in ast.walk(ast.parse(file.read_text())):
            if not isinstance(node, ast.ClassDef):
                continue
            if not TENANT_MIXINS & {name for base in node.bases for name in _names(base)}:
                continue
            for item in node.body:
                if (
                    isinstance(item, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "__tablename__" for t in item.targets)
                    and isinstance(item.value, ast.Constant)
                ):
                    tables.add(str(item.value.value))
    return tables


def check_source(source: str, path: str, tables: set[str]) -> list[Violation]:
    """Every violation in one file. ``path`` is relative to the repository, with ``/``."""
    tree = ast.parse(source, filename=path)
    docstrings = _docstrings(tree)
    sql_functions, sql_modules = _sql_text_names(tree)
    func_names = _func_aliases(tree)
    legacy_modules = _legacy_calls_aliases(tree)
    constants = _string_constants(tree)
    table = "|".join(map(re.escape, sorted(tables))) or r"(?!)"
    mentions_tenant_table = re.compile(rf"\b({table})\b", re.IGNORECASE)
    statement_on_tenant_table = re.compile(
        rf"\b(?:from|join|into|update|truncate|table|copy)\s+(?:only\s+)?(?:\"?\w+\"?\.)?\"?({table})\b",
        re.IGNORECASE,
    )
    bans = [
        ban
        for ban in SYMBOL_BANS
        if not _inside(path, ban.allowed) and (not ban.within or _inside(path, ban.within))
    ]
    found: list[Violation] = []

    for node, function in _walk(tree):
        if id(node) in docstrings:
            continue
        line = getattr(node, "lineno", 1)

        def report(rule: str, message: str, line: int = line, function: str = function) -> None:
            found.append(Violation(rule, path, line, function, message))

        names = set(_names(node))
        for ban in bans:
            if ban.words and isinstance(node, ast.Constant):
                continue
            for name in sorted(names & ban.names):
                report(ban.rule, f"`{name}`: {ban.why}")

        if path != LEGACY_CALLS and _is_private_dispatch(node, legacy_modules):
            report("legacy-dial", "`_dispatch` is private to services/calls.py and dials (§5)")

        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) > 1:
                wanted = set(_names(node.args[1]))
                for ban in bans:
                    if ban.words and wanted & ban.names:
                        report(ban.rule, f"getattr of {sorted(wanted & ban.names)}: {ban.why}")
            if path.startswith(API_DIR) and _is_model_get(node):
                report(
                    "session-get",
                    "`session.get()` in a router: load it with tenancy.queries.get_scoped (§2.2)",
                )
            if not _inside(path, RAW_SQL_ALLOWED):
                sql = _sql_argument(node, constants)
                hit = None
                if _is_raw_sql(node, sql_functions, sql_modules):
                    if sql is None:
                        report("raw-sql", "raw SQL that is not a string literal cannot be checked (§2.2)")
                    else:
                        hit = mentions_tenant_table.search(sql)
                elif sql is not None and _takes_sql(node):
                    hit = statement_on_tenant_table.search(sql)
                if hit:
                    report("raw-sql", f"raw SQL on tenant table `{hit[1]}` skips the guard (§2.2)")

        if path.startswith(SCHEDULER_DIR):
            for module in _imported(node, path):
                if module.startswith("control_plane") and not any(
                    f"{module}.".startswith(f"{allowed}.") for allowed in SCHEDULER_IMPORTS
                ):
                    report("scheduler-imports", f"the scheduler may not import `{module}` (§1.3)")

        if _inside(path, CLOCK_INJECTED_DIRS):
            in_string = (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and SQL_CLOCK.search(node.value)
            )
            in_func = (
                isinstance(node, ast.Attribute)
                and node.attr in SQL_CLOCK_FUNCS
                and isinstance(node.value, ast.Name | ast.Attribute)
                and func_names & set(_names(node.value))
            )
            in_import = (
                isinstance(node, ast.ImportFrom)
                and (node.module or "").startswith("sqlalchemy")
                and any(alias.name in SQL_CLOCK_FUNCS for alias in node.names)
            )
            if in_string or in_func or in_import:
                report("sql-now", "scheduling SQL takes the injected clock as a parameter (§1.1)")
    return found


def source_files(root: Path) -> Iterator[Path]:
    """Every .py file, so a new top-level package is covered without being registered here."""

    def visit(directory: Path) -> Iterator[Path]:
        for entry in sorted(directory.iterdir()):
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                # `build`, `data` and friends are only special at the top level.
                skip = entry.name in SKIPPED_DIRS and directory == root
                if not skip and entry.name not in {"node_modules", "__pycache__"}:
                    yield from visit(entry)
            elif entry.suffix == ".py" and entry != SELF:
                yield entry

    yield from visit(root)


def check(
    root: Path = REPO_ROOT, exceptions: Mapping[Key, str] = EXCEPTIONS
) -> tuple[list[Violation], list[Key]]:
    """``(violations not excepted, exceptions that match nothing)``."""
    tables = tenant_tables(root)
    found = [
        violation
        for file in source_files(root)
        for violation in check_source(file.read_text(), file.relative_to(root).as_posix(), tables)
    ]
    used = {violation.key for violation in found}
    return (
        [violation for violation in found if violation.key not in exceptions],
        [key for key in exceptions if key not in used],
    )


def main() -> int:
    violations, stale = check()
    for v in violations:
        print(f"{v.path}:{v.line}: [{v.rule}] in {v.function}: {v.message}")
    for rule, path, function in stale:
        print(
            f"{path}: [{rule}] exception for {function} matches nothing: "
            "delete it from EXCEPTIONS in scripts/lint_bans.py"
        )
    if violations or stale:
        return 1
    print(f"lint bans: ok ({len(EXCEPTIONS)} temporary exceptions)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
