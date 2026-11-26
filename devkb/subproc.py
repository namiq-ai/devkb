"""Starting devkb as a child process when the repository it reads is not trusted.

The child often runs with that repository as its working directory. A Python started with `-m` puts the working directory first on the import path,
and so does an empty or relative `PYTHONPATH` entry: either one would run a repository's own `argparse.py` instead of the standard library's.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

PACKAGE_ROOT = str(Path(__file__).resolve().parent.parent)
# Python 3.10 has no `-P`: `-c` puts the working directory first too, so it is taken off before anything else is imported (`sys` is built in).
_BOOT = "import sys; del sys.path[0]; import runpy; runpy.run_module('devkb.cli', run_name='__main__', alter_sys=True)"


def devkb_argv(*args: str, version: tuple[int, ...] = tuple(sys.version_info)) -> list[str]:
    """The command that runs this interpreter's devkb without the working directory on the import path."""
    start = ["-P", "-m", "devkb.cli"] if version >= (3, 11) else ["-c", _BOOT]
    return [sys.executable, *start, *args]


def search_path(inherited: str | None) -> str:
    """The child's `PYTHONPATH`: this package's root, then the inherited entries that are absolute. An empty entry, which joining with an unset
    variable leaves behind, and a relative one both mean "under the working directory"."""
    return os.pathsep.join([PACKAGE_ROOT, *(p for p in (inherited or "").split(os.pathsep) if os.path.isabs(p))])


def devkb_env(**extra: str) -> dict[str, str]:
    return dict(os.environ, PYTHONPATH=search_path(os.environ.get("PYTHONPATH")), **extra)
