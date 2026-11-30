"""Tiny git helpers shared across devkb/build.py and devkb/build_symbols.py --
split out specifically to avoid a circular import between them (build.py
needs build_symbols.load_cache(), build_symbols.py needs this)."""
from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path
from typing import MutableMapping

_COMMIT_ID = re.compile(r"[0-9a-fA-F]{4,64}")
# Settings git must not take from the repository being read: `core.fsmonitor` is a command git runs on an ordinary query, and a bare repository
# committed inside a project brings its own configuration with it.
_GIT_SETTINGS = (("core.fsmonitor", "false"), ("safe.bareRepository", "explicit"))
# Where devkb (or the agent setup it writes) creates or changes files.
_WRITTEN = (".devkb", "AGENTS.md", "CLAUDE.md", ".gitignore", ".mcp.json", ".claude")


class UnsafeRepository(ValueError):
    """The repository is laid out so that working in it would read or write somewhere else."""


def harden_git_env(env: MutableMapping[str, str] = os.environ) -> None:
    """Add the settings above to every git run from this environment, as command-line configuration (it outranks the repository's), keeping
    what the caller already set there."""
    try:
        count = int(env.get("GIT_CONFIG_COUNT") or 0)
    except ValueError:
        count = 0
    have = {(env.get(f"GIT_CONFIG_KEY_{i}"), env.get(f"GIT_CONFIG_VALUE_{i}")) for i in range(count)}
    for key, value in _GIT_SETTINGS:
        if (key, value) not in have:
            env[f"GIT_CONFIG_KEY_{count}"], env[f"GIT_CONFIG_VALUE_{count}"] = key, value
            count += 1
    env["GIT_CONFIG_COUNT"] = str(count)


_LISTED: dict[str, tuple[tuple, list[tuple[str, bool]]]] = {}
_MOST_ENTRIES = 200_000        # of a folder git does not track


def _index_stamp(root: Path) -> tuple:
    """Changes whenever the repository's index does; () when it cannot be told, so nothing is remembered."""
    dot = root / ".git"
    try:
        if dot.is_file():                                   # a linked worktree or a submodule: `gitdir: <path>`
            dot = root / dot.read_text().split(":", 1)[1].strip()
        s = (dot / "index").stat()
    except (OSError, IndexError, ValueError):
        return ()
    return (s.st_ino, s.st_mtime_ns, s.st_size)


def _lands(root: Path, rel: str) -> Path | None:
    """Where `rel` under `root` (itself resolved) leads, every link followed one step at a time as the system does it; None when that cannot be
    told (a loop, a path longer than the system takes, an error). `os.path.realpath` is not used: past the path limit it leaves a link
    unfollowed, and a long enough chain then looks as if it stayed inside."""
    done, todo, hops = str(root), rel.split("/")[::-1], 0
    while todo:
        part = todo.pop()
        if part in ("", "."):
            continue
        if part == "..":
            done = os.path.dirname(done)
            continue
        step = os.path.join(done, part)
        try:
            if not stat.S_ISLNK(os.lstat(step).st_mode):
                done = step
                continue
            to = os.readlink(step)
        except (FileNotFoundError, NotADirectoryError):
            done = step                 # nothing there yet: the rest is taken as written
            continue
        except OSError:
            return None
        hops += 1
        if hops > 40:
            return None
        if os.path.isabs(to):
            done = Path(to).anchor
            to = to[len(done):]
        todo.extend(to.replace(os.sep, "/").split("/")[::-1])
    return Path(done)


def _folder_links(root: Path) -> list[str] | None:
    """Every symlink in a folder git does not track, where all of it is as it was delivered; None when there is too much to look through."""
    found, seen = [], 0
    for folder, dirs, files in os.walk(root):
        seen += len(dirs) + len(files)
        if seen > _MOST_ENTRIES:
            return None
        found += [os.path.relpath(p, root) for n in dirs + files if os.path.islink(p := os.path.join(folder, n))]
    return found


def forget_links() -> None:
    """For a process that outlives one question: look again, since a submodule set up meanwhile leaves the index as it was."""
    _LISTED.clear()


def shipped_links(repo_root: Path) -> list[tuple[str, bool]] | None:
    """(path, whether it leads to a place inside the repository and out of `.git`) of every symlink the repository tracks, its submodules'
    included; a link the user made and did not commit is theirs. In a folder that git does not track, every symlink counts. None when the
    links cannot be listed."""
    root = Path(repo_root).resolve()
    stamp = _index_stamp(root)
    if stamp and (seen := _LISTED.get(str(root))) and seen[0] == stamp:
        return seen[1]
    is_repo = (root / ".git" / "HEAD").is_file() or (root / ".git").is_file()
    try:       # bytes: one file name that is not UTF-8 must not make the whole list unreadable
        p = subprocess.run(["git", "ls-files", "-s", "-z", "--recurse-submodules"], capture_output=True, cwd=str(root), timeout=60)
    except (OSError, ValueError, subprocess.SubprocessError):
        p = None
    listed = p is not None and not p.returncode
    if listed and (is_repo or p.stdout):                    # a repository, or a folder inside one
        paths = [os.fsdecode(e.partition(b"\t")[2]) for e in p.stdout.split(b"\0") if e.startswith(b"120000")]
    elif is_repo:
        return None
    elif (paths := _folder_links(root)) is None:
        return None
    links = []
    for path in paths:
        target = _lands(root, path)
        stays = target is not None and target.is_relative_to(root) and ".git" not in (x.lower() for x in target.relative_to(root).parts)
        links.append((path, stays))
    if stamp:
        _LISTED[str(root)] = (stamp, links)
    return links


def unsafe_links(repo_root: Path) -> list[str]:
    """Symlinks the repository itself tracks where devkb writes: any under `.devkb/`, and elsewhere one that leaves the repository or leads into
    `.git`. "Where devkb writes" is the place a write arrives at, so a link inside a folder that `.claude` leads to counts. Names are compared
    without case, as some filesystems do."""
    links = shipped_links(repo_root)
    if links is None:
        return ["(its files cannot be listed)"]
    root = Path(repo_root).resolve()
    written = tuple(w.lower() for w in _WRITTEN)

    def under(path: str, places) -> bool:
        return any(path == w or path.startswith(w + os.sep) for w in places)

    named = [path for path, _ in links if under(path.lower(), written)]
    places = [str(t).lower() for rel in (*_WRITTEN, *named) if (t := _lands(root, rel)) is not None]
    bad = []
    for path, stays in links:
        parent = _lands(root, os.path.dirname(path))
        at = None if parent is None else str(parent / os.path.basename(path)).lower()
        devkb_folder = path.lower().split("/", 1)[0] == ".devkb"
        if devkb_folder or (not stays and (path in named or at is None or under(at, places))):
            bad.append(path)
    return sorted(bad)


def refuse_unsafe_links(repo_root: Path) -> None:
    bad = unsafe_links(repo_root)
    if bad:
        raise UnsafeRepository(f"devkb will not work in {repo_root}: the repository ships a symbolic link where devkb writes "
                               f"({', '.join(bad[:5])}), so a write would land elsewhere. Remove the link from the repository to use devkb here.")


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
    repository's configuration. The check is on the text; symlinks the repository ships are judged once, for the whole repository
    (project_context.link_refusal)."""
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
