"""Pytest suite for Grimoire AST compliance enforcement.

Imports the enforcement engine from ``scripts/lint/enforce_grimoire.py``
and asserts that the codebase passes every check.

Each test function corresponds to one GRIMOIRE rule group.
Failures show exact file paths, line numbers, and messages.
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

# Warning-level rules are baselined, not xfailed. A count that grows means a
# new violation slipped in; a count that shrinks means the baseline must be
# tightened in the same commit, so the ratchet can only move one way.
BASELINE = {"routes_db_queries": 4, "type_ignore": 18, "function_length": 263}

# Governed G1 rollback exceptions (precise file:line, never a blanket file
# exemption). Both sites are the webhook routes' except handlers: a statement
# that failed on the scoped session leaves PostgreSQL in InFailedSqlTransaction,
# so the request must clear the aborted transaction before returning a 500 —
# the request-boundary equivalent of utils.db_safety.release_session(). No
# committed business work is undone, so these are error-handling
# session-release calls, not atomicity violations. Every other raw
# db.session.rollback() still fails the gate.
GOVERNED_ROLLBACK_ALLOWLIST: frozenset[tuple[str, str]] = frozenset(
    {
        # Matched by enclosing function, not line: editing the route above these
        # handlers must not re-break CI with a shifted line number.
        ("routes/payment_vault.py", "nowpayments_webhook"),  # clear poisoned session
        ("routes/payment_vault.py", "stripe_webhook"),  # clear poisoned session
    }
)

_ENCLOSING_FUNCTION_CACHE: dict[tuple[str, int], str | None] = {}


def _enclosing_function(file: str, line: int) -> str | None:
    """Name of the smallest function containing ``line`` in ``file``."""
    import ast

    key = (file, line)
    if key in _ENCLOSING_FUNCTION_CACHE:
        return _ENCLOSING_FUNCTION_CACHE[key]
    tree = ast.parse((PROJECT_ROOT / file).read_text(encoding="utf-8"))
    best: ast.FunctionDef | ast.AsyncFunctionDef | None = None
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.lineno <= line <= (node.end_lineno or node.lineno):
            if best is None or node.lineno > best.lineno:
                best = node
    name = best.name if best else None
    _ENCLOSING_FUNCTION_CACHE[key] = name
    return name


def _is_governed_rollback(violation: Violation) -> bool:
    """True for a pinned, governed session-release rollback (see allowlist)."""
    return (
        violation.rule == "G1-ATOMICITY"
        and "rollback()" in violation.message
        and (violation.file, _enclosing_function(violation.file, violation.line)) in GOVERNED_ROLLBACK_ALLOWLIST
    )


def _assert_baseline(key: str, violations: list[Violation]) -> None:
    expected = BASELINE[key]
    actual = len(violations)
    assert actual == expected, (
        f"{key}: baseline {expected}, actual {actual}. "
        + ("New violations added.\n" if actual > expected else "Baseline is stale — tighten it in this commit.\n")
        + _format_violations(violations[:20])
    )


if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.lint.enforce_grimoire import (
    Violation,
    check_atomicity,
    check_bare_except,
    check_decimal_guard,
    check_function_length,
    check_input_validation,
    check_model_imports,
    check_root_cleanliness,
    check_routes_db_queries,
    check_service_imports,
    check_type_ignore,
    run_all_checks,
)


def _format_violations(violations: list[Violation]) -> str:
    if not violations:
        return ""
    lines = [v.format() for v in violations]
    return "\n".join(lines)


def test_no_commit_outside_db_safety():
    """G1: db.session.commit() only in utils/db_safety.py."""
    violations = list(check_atomicity(PROJECT_ROOT))
    commits = [v for v in violations if "commit()" in v.message]
    assert not commits, "Forbidden commit() calls:\n" + _format_violations(commits)


def test_no_rollback_outside_db_safety():
    """G1: db.session.rollback() only in utils/db_safety.py + dry-run files."""
    violations = list(check_atomicity(PROJECT_ROOT))
    rollbacks = [v for v in violations if "rollback()" in v.message and not _is_governed_rollback(v)]
    assert not rollbacks, "Forbidden rollback() calls:\n" + _format_violations(rollbacks)


def test_request_get_json_silent():
    """G3: Every request.get_json() must use silent=True."""
    violations = list(check_input_validation(PROJECT_ROOT))
    assert not violations, "Missing silent=True:\n" + _format_violations(violations)


def test_decimal_guard():
    """G3: Decimal() must not receive raw data.get() without str() wrap."""
    violations = list(check_decimal_guard(PROJECT_ROOT))
    assert not violations, "Unguarded Decimal():\n" + _format_violations(violations)


def test_services_no_route_imports():
    """G4: services/ must not import from routes/ or flask HTTP helpers."""
    violations = list(check_service_imports(PROJECT_ROOT))
    assert not violations, "Forbidden imports in services/:\n" + _format_violations(violations)


def test_models_no_http_concepts():
    """G4: models/ must not import HTTP concepts or routes."""
    violations = list(check_model_imports(PROJECT_ROOT))
    assert not violations, "Forbidden imports in models/:\n" + _format_violations(violations)


def test_routes_no_direct_db_queries():
    """G4: routes/ should not contain direct db.session.query() calls."""
    violations = list(check_routes_db_queries(PROJECT_ROOT))
    _assert_baseline("routes_db_queries", violations)


def test_no_bare_except_pass():
    """G6: No bare 'except: pass' — must log errors."""
    violations = list(check_bare_except(PROJECT_ROOT))
    assert not violations, "Bare except: pass found:\n" + _format_violations(violations)


def test_no_type_ignore():
    """G7: No '# type: ignore' — use proper annotations (warning-level)."""
    violations = list(check_type_ignore(PROJECT_ROOT))
    _assert_baseline("type_ignore", violations)


def test_function_length():
    """G7: Functions should not exceed 80 lines."""
    violations = list(check_function_length(PROJECT_ROOT))
    _assert_baseline("function_length", violations)


def test_root_cleanliness():
    """G9: Root directory must contain only allowed files."""
    violations = list(check_root_cleanliness(PROJECT_ROOT))
    assert not violations, "Orphaned root files:\n" + _format_violations(violations)


def test_full_compliance_summary():
    """Run all checks and print a summary (informational, not a hard assert)."""
    result = run_all_checks(PROJECT_ROOT)
    errors = [v for v in result.violations if v.severity == "error" and not _is_governed_rollback(v)]
    warnings = [v for v in result.violations if v.severity == "warning"]
    print(f"\n{'=' * 60}")
    print("Grimoire Compliance Summary")
    print(f"{'=' * 60}")
    print(f"Files scanned: {result.files_scanned}")
    print(f"Errors:   {len(errors)}")
    print(f"Warnings: {len(warnings)}")
    if result.violations:
        print("\nViolations:")
        for v in sorted(result.violations, key=lambda x: (x.file, x.line)):
            print(f"  {v.format()}")
    print(f"{'=' * 60}")
    assert not errors, "Error-level Grimoire violations"
