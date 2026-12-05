"""Production provisioning refuses unsafe defaults without touching any DB."""

from __future__ import annotations

import pytest

from scripts.ops import first_run_prod


def test_ensure_db_requires_an_explicit_admin_url(monkeypatch):
    monkeypatch.delenv("DATABASE_ADMIN_URL", raising=False)
    with pytest.raises(SystemExit, match="DATABASE_ADMIN_URL"):
        first_run_prod._ensure_db("postgresql+psycopg2://azad_app@localhost/azad_full2026_prod")


def test_main_refuses_to_migrate_without_the_migration_role(monkeypatch, capsys):
    monkeypatch.setenv("SECRET_KEY", "x" * 32)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg2://azad_app@localhost/azad_full2026_prod")
    monkeypatch.setenv("OWNER_PASSWORD", "Str0ng!Passw0rd")
    monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)

    with pytest.raises(SystemExit) as exc:
        first_run_prod.main()

    assert exc.value.code == 1
    assert "MIGRATION_DATABASE_URL" in capsys.readouterr().err
