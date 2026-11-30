"""Tiny git helpers shared across devkb/build.py and devkb/build_symbols.py --
split out specifically to avoid a circular import between them (build.py
needs build_symbols.load_cache(), build_symbols.py needs this)."""
from __future__ import annotations

import os
import re
import stat
import subprocess
import unicodedata
from pathlib import Path
from typing import MutableMapping

_COMMIT_ID = re.compile(r"[0-9a-fA-F]{4,64}")
# Settings git must not take from the repository being read: `core.fsmonitor` is a command git runs on an ordinary query, and a bare repository
# committed inside a project brings its own configuration with it.
_GIT_SETTINGS = (("core.fsmonitor", "false"), ("safe.bareRepository", "explicit"))
# The files devkb (and `devkb init`) creates or changes; everything under `.devkb/` besides.
_WRITTEN = ("AGENTS.md", "CLAUDE.md", ".gitignore", ".mcp.json", ".claude/settings.json")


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
_UNLISTED = "(its files cannot be listed)"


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


def _fold(name: str) -> str:
    """A name as a filesystem that ignores case and Unicode form compares it."""
    return unicodedata.normalize("NFD", name).casefold()


def _lands(root: Path, rel: str, passed: list[str] | None = None) -> Path | None:
    """Where `rel` under `root` (itself resolved) leads, every link followed one step at a time as the system does it; None when that cannot be
    told (a loop, a path longer than the system takes, an error). `os.path.realpath` is not used: past the path limit it leaves a link
    unfollowed, and a long enough chain then looks as if it stayed inside. `passed` collects where each link on the way lies."""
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
        if passed is not None:
            passed.append(step)
        hops += 1
        if hops > 40:
            return None
        if os.path.isabs(to):
            done = Path(to).anchor
            to = to[len(done):]
        todo.extend(to.replace(os.sep, "/").split("/")[::-1])
    return Path(done)


def _folder_links(root: Path) -> list[str] | None:
    """Every symlink in a folder git does not track, where all of it is as it was delivered; None unless the whole folder could be looked
    through (a part that cannot be listed or reached, or too much of it)."""
    found, todo, seen = [], [""], 0
    while todo:
        rel = todo.pop()
        try:
            with os.scandir(os.path.join(root, rel)) as entries:
                for e in entries:
                    seen += 1
                    path = f"{rel}/{e.name}" if rel else e.name
                    if e.is_symlink():
                        found.append(path)
                    elif e.is_dir(follow_symlinks=False):
                        todo.append(path)
        except OSError:
            return None
        if seen > _MOST_ENTRIES:
            return None
    return found


def forget_links() -> None:
    """For a process that outlives one question: look again, since a submodule set up meanwhile leaves the index as it was."""
    _LISTED.clear()


def _own_repository(root: Path) -> bool:
    """Whether git takes this very folder for the top of a work tree, not a folder of a repository around it."""
    try:
        r = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, cwd=str(root), timeout=20)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and Path(os.fsdecode(r.stdout.rstrip(b"\r\n"))).resolve() == root


def _staged(folder: Path) -> bytes | None:
    """git's staged list of what this folder tracks, or None when git fails there. Bytes: one file name that is not UTF-8 must not make the
    whole list unreadable."""
    try:
        p = subprocess.run(["git", "ls-files", "-s", "-z"], capture_output=True, cwd=str(folder), timeout=60)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None if p.returncode else p.stdout


def _tracked_links(root: Path, listing: bytes, prefix: str = "") -> list[tuple[str, bool]]:
    """(path, whether to follow it) for the links in `listing` and in the submodules under it. A submodule is listed from inside (git older
    than 2.36 cannot do that in one call); one that holds files and cannot be listed is returned as not to be followed."""
    found = []
    for entry in listing.split(b"\0"):
        mode = entry[:6]
        if mode not in (b"120000", b"160000"):
            continue
        path = prefix + os.fsdecode(entry.partition(b"\t")[2])
        at = root / path
        if mode == b"120000":
            found.append((path, True))
            continue
        try:
            if os.path.islink(at):
                found.append((path, False))
            elif (at / ".git").exists() and _own_repository(at) and (inner := _staged(at)) is not None:
                found += _tracked_links(root, inner, path + "/")
            elif any(x.name != ".DS_Store" for x in at.iterdir()):         # macOS leaves that one behind in an empty folder
                found.append((path, False))
        except FileNotFoundError:
            pass
        except OSError:
            found.append((path, False))
    return found


def shipped_links(repo_root: Path) -> list[tuple[str, bool]] | None:
    """(path, whether it leads to a place inside the repository and out of `.git`) of every symlink the repository tracks, its submodules'
    included; a link the user made and did not commit is theirs. A submodule that holds files but that git cannot list counts as leading
    outside, since what is in it is unknown. In a folder that git does not track, every symlink counts. None when the links cannot all be
    told: git fails on a repository, or such a folder cannot be looked through."""
    root = Path(repo_root).resolve()
    stamp = _index_stamp(root)
    if stamp and (seen := _LISTED.get(str(root))) and seen[0] == stamp:
        return seen[1]
    if not root.is_dir():
        return []
    listing = _staged(root)
    if listing is not None and (listing or _own_repository(root)):             # a repository, or a folder of one
        found = _tracked_links(root, listing)
    elif (root / ".git").exists() or (paths := _folder_links(root)) is None:   # what calls itself a repository is never walked instead
        return None
    else:
        found = [(path, True) for path in paths]
    links = []
    for path, follow in found:
        stays = False
        if follow:
            target = _lands(root, path)
            stays = target is not None and _inside(root, target)
            if os.name == "nt":    # Windows applies `..` before it follows a link: both readings must stay inside
                stays = stays and _inside(root, Path(os.path.realpath(root / path)))
        links.append((path, stays))
    if stamp:
        _LISTED[str(root)] = (stamp, links)
    return links


def _inside(root: Path, target: Path) -> bool:
    return target.is_relative_to(root) and ".git" not in (_fold(x) for x in target.relative_to(root).parts)


def unsafe_links(repo_root: Path) -> list[str]:
    """Links the repository itself tracks that devkb would write through: any under `.devkb/`, and any on the way to a file devkb writes
    that ends outside the repository or in `.git`, however many links the way takes. Names are compared without case, as some filesystems
    do."""
    return write_hazards(repo_root, shipped_links(repo_root))


def write_hazards(repo_root: Path, links: list[tuple[str, bool]] | None) -> list[str]:
    """`unsafe_links` for a list the caller already has."""
    if links is None:
        return [_UNLISTED]
    root = Path(repo_root).resolve()
    ways = list(_WRITTEN)
    for path, _ in links:                          # a tracked link whose name differs from a written one only by case stands for it
        for w in _WRITTEN:
            if _fold(w) == _fold(path) or _fold(w).startswith(_fold(path) + "/"):
                ways.append(path + w[len(path):])
    escaping: list[str] = []                       # where the links lie on every way that leaves
    for way in ways:
        passed: list[str] = []
        end = _lands(root, way, passed)
        if end is None or not _inside(root, end):
            escaping += [_fold(x) for x in passed]
    home = _lands(root, ".devkb")
    graph = _fold(str(home)) + os.sep if home is not None and home != root else None
    bad = []
    for path, stays in links:
        parent = _lands(root, os.path.dirname(path))
        at = None if parent is None else _fold(str(parent / os.path.basename(path)))
        if _fold(path.split("/", 1)[0]) == ".devkb":
            bad.append(path)
        elif not stays and (at is None or (graph and at.startswith(graph)) or any(x == at or x.startswith(at + os.sep) for x in escaping)):
            bad.append(path)
    return sorted(bad)


def refuse_unsafe_links(repo_root: Path) -> None:
    refuse_writes(repo_root, unsafe_links(repo_root))


def refuse_writes(repo_root: Path, bad: list[str]) -> None:
    if bad == [_UNLISTED]:
        raise UnsafeRepository(f"devkb will not work in {repo_root}: its files cannot be listed (a git command fails there, or a part "
                               "cannot be read), so its symbolic links cannot be checked.")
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
    """`rel` under `root`, or None when it is absolute, holds a `..` or leads into `.git`: for a path that comes from a caller, a graph file
    or the repository's configuration. `..` is refused outright, since the system follows a link before it applies one. Open what this
    returns, never `rel` itself. Symlinks the repository ships are judged once, for the whole repository (project_context.link_refusal)."""
    if not isinstance(rel, str) or os.path.isabs(rel):
        return None
    parts = rel.replace(os.sep, "/").split("/")
    if ".." in parts or any(_fold(x) == ".git" for x in parts):
        return None
    return root / os.path.normpath(rel)


def git_head(repo_root: Path) -> str:
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                            cwd=str(repo_root), timeout=10)
        return r.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"
