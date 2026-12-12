"""The production prune removes only non-runtime paths and keeps the app intact."""

from __future__ import annotations

import pytest

from scripts.ops.prune_production_runtime import prune

_KEEP_FILES = (
    "extensions.py",
    "config.py",
    "app.py",
    "wsgi.py",
    "cli_commands.py",
    "requirements.txt",
    "package.json",
    "package-lock.json",
)
_KEEP_DIRS = (
    "services",
    "routes",
    "models",
    "utils",
    "ai_knowledge",
    "forms",
    "hardware",
    "bootstrap",
    "migrations",
    "static",
    "templates",
)


def _make_project(root):
    (root / "app").mkdir()
    (root / "app" / "factory.py").write_text("", encoding="utf-8")
    for rel in _KEEP_DIRS:
        (root / rel).mkdir(parents=True, exist_ok=True)
    for rel in _KEEP_FILES:
        (root / rel).write_text("", encoding="utf-8")
    (root / "scripts" / "ops").mkdir(parents=True)
    (root / "scripts" / "ops" / "repair_accounting_data.py").write_text("", encoding="utf-8")
    (root / "scripts" / "ops" / "ensure_demo_tenant.py").write_text("", encoding="utf-8")
    (root / "dev" / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "dev" / "scripts" / "first_run_dev.py").write_text("", encoding="utf-8")
    (root / "scripts" / "lint").mkdir()
    (root / "tests").mkdir()
    (root / "tests" / "test_x.py").write_text("", encoding="utf-8")
    (root / "dev").mkdir(exist_ok=True)
    (root / "docs").mkdir()
    (root / ".github").mkdir()
    (root / "requirements-dev.txt").write_text("", encoding="utf-8")
    (root / "templates_rendered.json").write_text("", encoding="utf-8")
    (root / "AUDIT_REPORT.md").write_text("", encoding="utf-8")
    (root / "README.md").write_text("", encoding="utf-8")
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "x.pyc").write_text("", encoding="utf-8")
    # A developer venv must never be touched, and .pyd native modules must survive.
    (root / ".venv" / "Lib" / "__pycache__").mkdir(parents=True)
    (root / ".venv" / "Lib" / "native.pyd").write_text("", encoding="utf-8")
    (root / ".venv" / "Lib" / "__pycache__" / "x.pyc").write_text("", encoding="utf-8")
    # Build-only JS dependencies are not runtime dependencies.
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / "index.js").write_text("", encoding="utf-8")


def test_prune_removes_only_non_runtime_paths(tmp_path):
    _make_project(tmp_path)
    removed = prune(tmp_path, out=lambda *_: None)

    for rel in ("tests", "dev", "docs", ".github", "scripts/lint", "requirements-dev.txt"):
        assert not (tmp_path / rel).exists(), rel
    assert not (tmp_path / "scripts" / "ops" / "ensure_demo_tenant.py").exists()
    assert not (tmp_path / "dev" / "scripts" / "first_run_dev.py").exists()
    assert not (tmp_path / "AUDIT_REPORT.md").exists()

    assert not (tmp_path / "__pycache__").exists()
    assert not (tmp_path / "node_modules").exists()
    assert (tmp_path / ".venv" / "Lib" / "native.pyd").is_file()
    assert (tmp_path / ".venv" / "Lib" / "__pycache__" / "x.pyc").is_file()

    assert (tmp_path / "app" / "factory.py").is_file()
    assert (tmp_path / "scripts" / "ops" / "repair_accounting_data.py").is_file()
    assert (tmp_path / "migrations").is_dir()
    assert (tmp_path / "README.md").is_file()
    assert "tests" in removed


def test_prune_refuses_a_directory_that_is_not_the_project_root(tmp_path):
    with pytest.raises(SystemExit, match="not the project root"):
        prune(tmp_path, out=lambda *_: None)


def test_dry_run_changes_nothing(tmp_path):
    _make_project(tmp_path)
    removed = prune(tmp_path, dry_run=True, out=lambda *_: None)
    assert removed
    assert (tmp_path / "tests").is_dir()
    assert (tmp_path / "requirements-dev.txt").is_file()
