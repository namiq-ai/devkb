"""Tiny git helpers shared across devkb/build.py and devkb/build_symbols.py --
split out specifically to avoid a circular import between them (build.py
needs build_symbols.load_cache(), build_symbols.py needs this)."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

_COMMIT_ID = re.compile(r"[0-9a-fA-F]{4,64}")


def known_commit(value: object) -> str:
    """A commit id as a graph file gives it. A graph lies in the repository, so it is input: anything but a hexadecimal id (git would read a
    value starting with `-` as an option) becomes "unknown", and no value stays ""."""
    if not value:
        return ""
    return value if isinstance(value, str) and _COMMIT_ID.fullmatch(value) else "unknown"


def resolve_commit(repo_root: Path, rev: str) -> str:
    """The full id of the commit `rev` names in the repository, or "" when it names none, also for anything git would read as an option."""
    if not rev or rev.startswith("-"):
        return ""
    try:
        r = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{rev}^{{commit}}"], capture_output=True, text=True,
                           cwd=str(repo_root), timeout=10)
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


def within(root: Path, rel: object) -> Path | None:
    """`rel` under `root`, or None when it is absolute or climbs out with `..`: for a path that comes from a caller, a graph file or the
    repository's configuration. The check is on the text, so a symlink the repository itself holds is still followed (projects mount
    directories that way)."""
    if not isinstance(rel, str) or os.path.isabs(rel):
        return None
    flat = os.path.normpath(rel)
    if flat == os.pardir or flat.startswith(os.pardir + os.sep):
        return None
    return root / flat


def git_head(repo_root: Path) -> str:
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                            cwd=str(repo_root), timeout=10)
        return r.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"
