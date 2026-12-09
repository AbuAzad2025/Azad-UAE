"""Atomic editor for the platform's KEY=value environment file.

The owner panel may change a small whitelist of non-secret settings. The file
also holds credentials, so only the named keys are ever rewritten: comments,
ordering and every other key are preserved, and the write is atomic with a
``.bak`` copy of the previous file.
"""

from __future__ import annotations

import os
import re
import shutil
from contextlib import suppress

_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_LINE_RE = re.compile(r"^(?P<prefix>\s*)(?P<key>[A-Za-z_][A-Za-z0-9_]*)(?P<eq>\s*=)")


class EnvFileError(ValueError):
    """The environment file cannot be read or safely updated."""


def _validate(updates: dict[str, str]) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for key, value in updates.items():
        if not _KEY_RE.match(key or ""):
            raise EnvFileError(f"Invalid environment key: {key!r}")
        text = "" if value is None else str(value)
        if any(ch in text for ch in ("\n", "\r", "\x00")):
            raise EnvFileError(f"Invalid value for {key}: a line break or NUL is not allowed")
        cleaned[key] = text
    return cleaned


def update_env_file(path: str, updates: dict[str, str], *, backup: bool = True) -> list[str]:
    """Rewrite only ``updates``' keys in ``path`` and return the keys that changed.

    Missing keys are appended. A key whose value is unchanged is left alone, so
    an empty return means the file was not touched.
    """
    if not updates:
        return []
    values = _validate(updates)
    if not path or not os.path.isfile(path):
        raise EnvFileError(f"Environment file not found: {path!r}")

    with open(path, encoding="utf-8", newline="") as fh:
        lines = fh.readlines()

    seen: set[str] = set()
    out: list[str] = []
    changed: list[str] = []
    for line in lines:
        match = _LINE_RE.match(line)
        if match and match.group("key") in values:
            key = match.group("key")
            seen.add(key)
            new_line = f"{key}={values[key]}"
            ending = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
            if line.rstrip("\r\n") != new_line:
                changed.append(key)
            out.append(new_line + ending)
        else:
            out.append(line)

    if out and not out[-1].endswith(("\n", "\r\n")):
        out[-1] += "\n"
    for key, value in values.items():
        if key not in seen:
            out.append(f"{key}={value}\n")
            changed.append(key)

    if not changed:
        return []

    if backup:
        shutil.copy2(path, path + ".bak")
    directory = os.path.dirname(os.path.abspath(path))
    # A plain open() on a temp path, never os.fdopen on a mkstemp descriptor:
    # under eventlet's monkey patching on Windows that descriptor is wrapped as
    # a green file object and fails with "set_nonblocking() ... Windows pipes".
    tmp = os.path.join(directory, f".env-{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            fh.writelines(out)
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except Exception:
        with suppress(Exception):
            os.unlink(tmp)
        raise
    return sorted(changed)
