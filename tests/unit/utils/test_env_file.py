"""Unit tests for the atomic environment-file editor."""

from __future__ import annotations

import pytest

from utils.env_file import EnvFileError, update_env_file


def _write(tmp_path, text):
    path = tmp_path / "production.env"
    path.write_text(text, encoding="utf-8", newline="")
    return path


def test_rewrites_only_the_named_key_and_keeps_the_rest(tmp_path):
    path = _write(tmp_path, "# comment\nSECRET_KEY=abc\nCOMPANY_NAME=Old\nDB_PASSWORD=p@ss\n")

    changed = update_env_file(str(path), {"COMPANY_NAME": "New Name"})

    assert changed == ["COMPANY_NAME"]
    assert path.read_text(encoding="utf-8") == (
        "# comment\nSECRET_KEY=abc\nCOMPANY_NAME=New Name\nDB_PASSWORD=p@ss\n"
    )
    bak = (tmp_path / "production.env.bak").read_text(encoding="utf-8")
    assert "COMPANY_NAME=Old" in bak and "SECRET_KEY=abc" in bak


def test_appends_a_missing_key(tmp_path):
    path = _write(tmp_path, "A=1\n")

    assert update_env_file(str(path), {"NEW_KEY": "x"}) == ["NEW_KEY"]

    assert path.read_text(encoding="utf-8") == "A=1\nNEW_KEY=x\n"


def test_unchanged_value_does_not_touch_the_file(tmp_path):
    path = _write(tmp_path, "A=1\n")
    before = path.stat().st_mtime_ns

    assert update_env_file(str(path), {"A": "1"}) == []

    assert path.stat().st_mtime_ns == before
    assert not (tmp_path / "production.env.bak").exists()


@pytest.mark.parametrize("value", ["a\nb", "a\rb", "a\0b"])
def test_rejects_line_breaks_and_nul(tmp_path, value):
    path = _write(tmp_path, "A=1\n")

    with pytest.raises(EnvFileError):
        update_env_file(str(path), {"A": value})


def test_rejects_an_invalid_key(tmp_path):
    path = _write(tmp_path, "A=1\n")

    with pytest.raises(EnvFileError):
        update_env_file(str(path), {"bad-key": "x"})


def test_missing_file_is_refused(tmp_path):
    with pytest.raises(EnvFileError):
        update_env_file(str(tmp_path / "nope.env"), {"A": "1"})
