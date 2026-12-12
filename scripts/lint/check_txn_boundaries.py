"""Static gate for transaction boundaries.

``utils.db_safety.atomic_transaction`` commits the *entire* session on exit. When
a service calls it, the service decides the commit boundary, and any unrelated
write the caller had pending is committed or rolled back along with it. AGENTS.md
therefore reserves the commit boundary for ``routes/``.

This script makes that rule machine-checkable. It reports:

* ``db.session.commit()`` / ``db.session.rollback()`` anywhere under ``services/``
  -- a service must never end a transaction it does not own;
* ``atomic_transaction(...)`` used under ``services/``, except in the explicit
  entry-point allowlist below;
* nested boundaries reached through helper call chains (reported as warnings).

The nested report is a best-effort, import-resolved call-chain analysis across
``services/`` and ``routes/``: a boundary is often not literally nested in source -- a route
opens one and calls a helper which opens another. Since
``utils.db_safety.atomic_transaction`` is depth-aware (an inner call uses a
SAVEPOINT instead of committing the caller's transaction), such a chain is
informational rather than a new violation. No baseline line is dropped here:
a baseline entry is only zeroed when the service file it names is actually
fixed, and this gate never edits ``txn_boundaries_baseline.txt`` itself.

Entry points are the deliberate exception. A Celery task, a CLI command or a
scheduler has no route above it, so *it* is the outermost boundary; without a
transaction there the work is flushed and never committed. ``celery_tasks.py``
was in exactly that state before this gate existed: two
``atomic_transaction`` blocks sat *inside* a ``for`` loop, so each iteration
committed independently and the abandoned-cart reminder counters were a
partial-write hazard. Those belong at the top of the task, not in the loop.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SERVICES_DIR = PROJECT_ROOT / "services"
ROUTES_DIR = PROJECT_ROOT / "routes"
BASELINE_PATH = Path(__file__).resolve().parent / "txn_boundaries_baseline.txt"

# Keep the annotation list readable when a large codebase has many chains; the
# summary line always carries the full count.
MAX_NESTED_WARNINGS = 20

# Modules that are themselves a transaction boundary (Celery / CLI / scheduler)
# and therefore must be able to commit.
ENTRY_POINT_ALLOWLIST = {
    "celery_tasks.py",
    "import_job_service.py",  # contains Celery tasks (@celery.task) that serve as entry points
    # Standalone maintenance rebuild used by CLI/admin entry points and by the
    # boot path; its HTTP caller nests it as a savepoint, so this is the only
    # place that owns the commit for direct invocations.
    "maintenance_service.py",
    # In-process scheduler started by app.factory: approve_pending_* batches
    # run on a background thread with no route above them, so
    # _approval_boundary is the batch's commit unit by design (the helpers it
    # calls are flush-only inside it).
    "auto_approval_service.py",
    # Tenant chart provisioning is a standalone entry operation (tenant
    # onboarding helper + tests): one atomic unit per tenant, with per-mapping
    # failures collected into the result instead of aborting the chart.
    "gl_provisioning_service.py",
}

COMMIT_ROLLBACK_CALLS = {"commit", "rollback"}


def _session_attr_chain(node: ast.AST) -> list[str] | None:
    """Return the dotted attribute chain for ``a.b.c``, else None."""
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
        return list(reversed(parts))
    return None


def _is_db_session_call(node: ast.Call) -> str | None:
    """Return 'commit'/'rollback' when the call is db.session.<method>()."""
    if not isinstance(node.func, ast.Attribute):
        return None
    if node.func.attr not in COMMIT_ROLLBACK_CALLS:
        return None
    chain = _session_attr_chain(node.func)
    if chain and chain[-2:] == ["session", node.func.attr] and "db" in chain:
        return node.func.attr
    return None


def _is_atomic_transaction_name(node: ast.AST) -> bool:
    """Match a bare name *or* a qualified attribute in an ``ast.walk``.

    ``ast.walk`` yields the ``func`` child of a call separately, so the current
    caller passes ``ast.Name`` / ``ast.Attribute`` nodes (not the ``ast.Call``
    itself). Recognising ``db_safety.atomic_transaction(...)`` as well closes a
    blind spot: a service that qualifies the import used to evade the gate.
    """
    if isinstance(node, ast.Name):
        return node.id == "atomic_transaction"
    if isinstance(node, ast.Attribute):
        return node.attr == "atomic_transaction"
    return False


# A function is identified by (dotted module, function name). Resolving through
# imports instead of bare names is what keeps `delete()` in one service from
# being mistaken for an unrelated `delete()` that happens to open a boundary.
FunctionKey = tuple[str, str]


def _module_name(path: Path) -> str:
    return path.relative_to(PROJECT_ROOT).with_suffix("").as_posix().replace("/", ".")


def _import_index(tree: ast.AST, known_modules: set[str]) -> tuple[dict[str, str], dict[str, str]]:
    """Return (local name -> dotted target, module alias -> dotted module)."""
    targets: dict[str, str] = {}
    modules: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                target = f"{node.module}.{alias.name}"
                targets[local] = target
                if target in known_modules:
                    modules[local] = target
        elif isinstance(node, ast.Import):
            for alias in node.names:
                modules[alias.asname or alias.name.split(".")[0]] = alias.name
    return targets, modules


def _resolve_callee(
    call: ast.Call,
    module: str,
    local_defs: set[str],
    targets: dict[str, str],
    modules: dict[str, str],
) -> FunctionKey | None:
    """Best-effort callee resolution; unknown calls are deliberately not followed."""
    func = call.func
    if isinstance(func, ast.Name):
        name = func.id
        if name in local_defs:
            return (module, name)
        target = targets.get(name, "")
        dot = target.rfind(".")
        if dot > 0:
            return (target[:dot], target[dot + 1 :])
        return None
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        base = func.value.id
        mod = modules.get(base)
        if mod:
            return (mod, func.attr)
        target = targets.get(base, "")
        dot = target.rfind(".")
        if dot > 0:
            return (target[:dot], func.attr)
    return None


def _iter_function_defs(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def _atomic_call_nodes(node: ast.AST) -> list[ast.Call]:
    """Every ``atomic_transaction(...)`` call in a subtree."""
    return [sub for sub in ast.walk(node) if isinstance(sub, ast.Call) and _is_atomic_transaction_name(sub.func)]


def _enclosing_body_statement(function: ast.AST, target: ast.AST) -> ast.AST:
    """The statement that owns *target* (usually the ``with`` itself).

    ``ast.walk(call)`` cannot see the body of ``with atomic_transaction():``:
    the call lives in ``withitem.context_expr`` while the guarded statements
    live in ``With.body``. Walking the enclosing statement is what lets us see
    the helper calls made *inside* the boundary.
    """
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(function):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    current = target
    while current in parents:
        current = parents[current]
        if isinstance(current, ast.stmt) and hasattr(current, "body"):
            return current
    return function


def _find_nested_atomic_chains(trees: dict[Path, ast.AST]) -> list[tuple[str, int, str]]:
    """Find boundaries reachable through helper call chains.

    Build an import-resolved call graph over every function in the scanned
    files. ``reachable[key]`` is true when calling ``key`` ends up opening an
    ``atomic_transaction``, directly or through any helper it calls. A nested
    boundary is then an ``atomic_transaction`` call whose guarded block invokes
    such a helper: before ``atomic_transaction`` became depth-aware (T-01),
    that helper committed or rolled back the outer caller's transaction.

    Deliberately conservative: an unresolvable call is not followed, so the
    report can miss a chain but does not invent one.
    """
    known_modules = {_module_name(path) for path in trees}
    contains_atomic: dict[FunctionKey, bool] = {}
    calls: dict[FunctionKey, set[FunctionKey]] = {}
    indexes: dict[str, tuple[dict[str, str], dict[str, str], set[str]]] = {}

    for path, tree in trees.items():
        module = _module_name(path)
        targets, modules = _import_index(tree, known_modules)
        local_defs = {fn.name for fn in _iter_function_defs(tree)}
        indexes[module] = (targets, modules, local_defs)
        for function in _iter_function_defs(tree):
            key = (module, function.name)
            contains_atomic[key] = contains_atomic.get(key, False) or bool(_atomic_call_nodes(function))
            edges = calls.setdefault(key, set())
            for sub in ast.walk(function):
                if isinstance(sub, ast.Call):
                    callee = _resolve_callee(sub, module, local_defs, targets, modules)
                    if callee:
                        edges.add(callee)

    reachable = dict(contains_atomic)
    for key in tuple(reachable):
        frontier = set(calls.get(key, ()))
        seen: set[FunctionKey] = set()
        while frontier:
            current = frontier.pop()
            if current in seen:
                continue
            seen.add(current)
            if reachable.get(current, False):
                reachable[key] = True
                break
            frontier.update(calls.get(current, ()))

    chains: list[tuple[str, int, str]] = []
    seen_chains: set[tuple[str, str, FunctionKey]] = set()
    for path, tree in trees.items():
        rel = path.relative_to(PROJECT_ROOT).as_posix()
        module = _module_name(path)
        targets, modules, local_defs = indexes[module]
        for function in _iter_function_defs(tree):
            for atomic_call in _atomic_call_nodes(function):
                guarded = _enclosing_body_statement(function, atomic_call)
                for sub in ast.walk(guarded):
                    if not isinstance(sub, ast.Call) or sub is atomic_call:
                        continue
                    callee = _resolve_callee(sub, module, local_defs, targets, modules)
                    if not callee or not reachable.get(callee, False):
                        continue
                    identity = (rel, function.name, callee)
                    if identity in seen_chains:
                        continue
                    seen_chains.add(identity)
                    chains.append((rel, atomic_call.lineno, f"{function.name}() -> {callee[0]}.{callee[1]}()"))
    return chains


def _load_baseline() -> dict[str, int]:
    """Read the accepted-violation snapshot, if one exists.

    The gate lands before the cleanup it is meant to enforce, so the existing
    violations are recorded rather than left for the next author to rediscover.
    Only *new* violations fail, which keeps the gate enforceable from day one
    instead of being switched off until the backlog is clear.

    The baseline maps ``<relpath>|<message>`` to how many times that exact
    problem is accepted in that file. Counting, rather than listing line
    numbers, is what makes the gate both stable and useful:

    * Keying on the line meant that editing a docstring above a call shifted it
      and the gate reported a brand new violation for code nobody had touched.
    * Keying on the pair alone meant the opposite failure: a file that already
      had one ``atomic_transaction`` would hide every further one added to it.

    Counting satisfies both - the identity survives an edit above the call, and
    adding a tenth call to a file with nine still fails the build.
    """
    if not BASELINE_PATH.is_file():
        return {}
    accepted: dict[str, int] = {}
    for line in BASELINE_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.lstrip().startswith("#"):
            continue
        key, _, count = line.rpartition("=")
        try:
            accepted[key.strip()] = int(count)
        except ValueError:
            continue
    return accepted


def _write_baseline(findings: dict[str, int]) -> None:
    body = "\n".join(f"{key}={count}" for key, count in sorted(findings.items()))
    BASELINE_PATH.write_text(
        "# Accepted transaction-boundary violations in services/.\n"
        "# Format: '<relpath>|<message>=<accepted count>'.\n"
        "# The count is what makes the gate stable under edits above a call and\n"
        "# still able to fail on a newly added one. Drop a line as you fix it.\n"
        "# Regenerate with: python scripts/lint/check_txn_boundaries.py --write-baseline\n"
        f"{body}\n",
        encoding="utf-8",
    )


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    write_baseline = "--write-baseline" in sys.argv

    if not SERVICES_DIR.is_dir():
        print(f"::error::{SERVICES_DIR} does not exist")
        return 1

    failures: list[tuple[str, int, str]] = []
    # Trees are kept for the cross-file call-chain report below. Routes are
    # parsed only for that report: the permit/fail logic still scans services/.
    trees: dict[Path, ast.AST] = {}
    scanned = 0

    for path in sorted(SERVICES_DIR.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        scanned += 1
        rel = path.relative_to(PROJECT_ROOT).as_posix()
        is_entry_point = path.name in ENTRY_POINT_ALLOWLIST
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        except (OSError, SyntaxError) as exc:
            failures.append((rel, 0, f"unparseable: {exc}"))
            continue
        trees[path] = tree

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                method = _is_db_session_call(node)
                if method and not is_entry_point:
                    failures.append(
                        (
                            rel,
                            node.lineno,
                            f"db.session.{method}() in services/ - only the caller "
                            f"(routes/, or an allowlisted entry point) may end a transaction",
                        )
                    )

            if not is_entry_point and _is_atomic_transaction_name(node):
                failures.append(
                    (
                        rel,
                        getattr(node, "lineno", 0),
                        "atomic_transaction() in services/ - the commit boundary belongs "
                        "to routes/; use db.session.flush() here",
                    )
                )

    if ROUTES_DIR.is_dir():
        for path in sorted(ROUTES_DIR.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(PROJECT_ROOT).as_posix()
            try:
                trees[path] = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            except (OSError, SyntaxError):
                # A route that cannot be parsed is a problem for another gate;
                # it must not turn this one red or hide the service findings.
                continue

    nested_chains = _find_nested_atomic_chains(trees)

    counts: dict[str, int] = {}
    located: dict[str, int] = {}
    for rel, line, message in failures:
        key = f"{rel}|{message}"
        counts[key] = counts.get(key, 0) + 1
        # Report the first occurrence; that is enough to navigate to.
        located.setdefault(key, line)

    if write_baseline:
        _write_baseline(counts)
        total = sum(counts.values())
        print(f"Wrote baseline: {total} accepted violation(s) across {len(counts)} file/message pair(s).")
        return 0

    baseline = _load_baseline()
    new_findings: list[str] = []
    for key, count in sorted(counts.items()):
        allowed = baseline.get(key, 0)
        if count > allowed:
            new_findings.append(key)

    resolved = sorted(set(baseline) - set(counts))
    total_found = sum(counts.values())
    total_accepted = sum(baseline.values())

    print(
        f"Transaction-boundary gate: scanned {scanned} service file(s) - "
        f"{total_found} violation(s), {total_accepted} baselined, {len(new_findings)} new, "
        f"{len(nested_chains)} nested boundary chain(s) (informational). "
        f"Allowlisted entry points: {', '.join(sorted(ENTRY_POINT_ALLOWLIST)) or 'none'}"
    )
    for key in new_findings:
        rel, _, message = key.partition("|")
        print(f"::error file={rel},line={located.get(key, 0)}::{message}")
    for key in resolved:
        print(f"::warning::baselined violation no longer occurs, drop it from the baseline: {key}")
    for rel, line, chain in nested_chains[:MAX_NESTED_WARNINGS]:
        print(
            f"::warning file={rel},line={line}::nested atomic_transaction boundary via helper "
            f"call chain {chain}; the inner call uses a savepoint and does not end the outer transaction"
        )
    if len(nested_chains) > MAX_NESTED_WARNINGS:
        print(
            f"::warning::{len(nested_chains) - MAX_NESTED_WARNINGS} further nested boundary chain(s) "
            "not listed; all are informational"
        )

    return 1 if new_findings else 0


if __name__ == "__main__":
    sys.exit(main())
