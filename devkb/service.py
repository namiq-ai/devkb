"""A long-lived, compact index over a project's `.devkb/` store (ODSF-306).

`devkb/index.py` re-reads every JSONL line on each CLI call, which is 98 MB for
OCO and was never measured. This keeps one integer-addressed index in memory,
persists it next to the graph, and reloads only when the graph changes. It
answers the process API (`devkb/process_api.py`) and the MCP server
(`devkb/mcp_server.py`); the generic `index.py` is left alone for its other
callers.

Staleness is explicit. Every reply says which commit the graph was built at and
whether the repository has moved on, so an agent knows when to trust it.
"""
from __future__ import annotations

import hashlib
import json
import os
import pickle
import re
import subprocess
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from devkb.gitutil import known_commit, within

class GraphNotBuilt(FileNotFoundError):
    """The project has no graph yet; the message says which command builds it."""


def require_graph(devkb_dir: Path, repo_root: Path | str | None = None) -> None:
    """Raise GraphNotBuilt, with the one line every query command prints (#212, #293), when the project has no graph yet."""
    if not (Path(devkb_dir) / "nodes.jsonl").exists():
        raise GraphNotBuilt(f"no devkb graph at {devkb_dir}: run `devkb build --project {repo_root or Path(devkb_dir).parent}` first")


CACHE_VERSION = 16  # 16: kept in the user's cache folder; module_runs (#389); 14: ref_sites/ref_count/key_reads/key_writes (#143, #148); 13: value_refs/value_ref_count kept (#69); 12: language/linkage/abi_exported/boundary_kind (ADR-DEVKB-009)
def cache_path(devkb_dir: Path, repo_root: Path | None = None) -> Path | None:
    """Where the parsed graph is cached: the user's cache folder, never the repository, because loading a pickle runs what it says. None (no
    cache) when that folder cannot be told or lies inside the repository."""
    base = os.environ.get("XDG_CACHE_HOME", "")
    try:
        root = Path(base) if os.path.isabs(base) else Path.home() / ".cache"
        path = root / "devkb" / "index" / f"{hashlib.sha256(str(Path(devkb_dir).resolve()).encode()).hexdigest()[:32]}.pkl"
        if repo_root is not None and path.resolve().is_relative_to(Path(repo_root).resolve()):
            return None
    except (OSError, RuntimeError):
        return None
    return path
BOUNDARY_MECHANISMS = ("extern-c", "ctypes", "cffi", "pyc-api", "pybind11")
TELEMETRY_NAME = "process-api-telemetry.jsonl"

# Only the properties the process API reads, so a reply is short and the cache is small.
KEEP_PROPS = {
    "Ticket": ("title", "ticket_type", "priority", "status", "component", "assignee", "issue_path",
               "state", "url", "unverified"),                  # ADR-DEVKB-007: hosted issues (GH-<n>)
    "PullRequest": ("number", "title", "state", "merged_at", "base", "head", "url", "merge_style", "merge_commit",
                    "labels"),                                # ADR-DEVKB-007
    "Spec": ("title", "doc_type", "status", "spec_id"),
    "Symbol": ("kind", "line_start", "line_end", "complexity", "is_public", "docstring_summary",
               "unresolved_calls", "unresolved_files", "unresolved_file_count",  # ODSF-313: what a list answer cannot see
               "module_callers",   # calls made outside any function (import time, class bodies)
               "ref_sites", "ref_count", "key_reads", "key_writes",   # #143: constant uses; #148: string keys per function
               "module_runs",      # #389: modules the function runs by name (runpy, -m), {dotted name: [lines]}
               "value_refs", "value_ref_count",  # #69: named without a call (a callback), so callers are not all visible
               "incomplete_reasons", "unattributed_errors",  # ADR-DEVKB-008 §2: C/C++ coverage beyond unresolved calls
               "framework", "namespace", "overload_count", "overload_spans", "near_files",
               "language", "linkage", "abi_exported", "boundary_kind"),   # ADR-DEVKB-009 §2-3
    "ErrorSignature": ("kind", "label", "message_template", "status_code"),
    "TestCase": ("function", "file", "line", "framework"),
    "Commit": ("short_hash", "subject", "date"),
    "Endpoint": ("method", "path", "owner_symbol"),
    "Flow": ("touch_point_kind", "step_count"),
    "Warning": ("rule", "severity", "detail"),
    "WorkPackage": ("title", "status"),
    "File": ("language", "consumed_by_cpp", "key_reads", "key_writes", "module_runs"),                  # ADR-DEVKB-009 §2
    "ConfigKey": ("kind",),                                   # ADR-SDP-DEVKB-005 (ODSF-312)
    "Component": ("kind", "label", "file", "image", "ports", "exec", "path"),
    "Repository": ("role",),
}
_WORD = re.compile(r"[a-z0-9]{3,}")


def stem(w: str) -> str:
    """Strip the common English endings so "saving records" finds `save_record`. Deliberately crude and applied the
    same way to the index and to the query: a stem need not be a word, only the same on both sides."""
    for suffix in ("ing", "ed", "es", "s"):
        if w.endswith(suffix) and len(w) - len(suffix) >= 3 and not (suffix == "s" and w.endswith("ss")):
            w = w[: -len(suffix)]
            break
    return w[:-1] if w.endswith("e") and len(w) > 3 else w


def words(text: str) -> list[str]:
    return [stem(w) for w in _WORD.findall(text.lower().replace("_", " ").replace("-", " ").replace("/", " ").replace(".", " "))]


@dataclass
class CompactIndex:
    code: str
    repo_root: str
    built_at: str = ""
    git_head: str = ""
    types: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    props: list[dict] = field(default_factory=list)
    by_key: dict[tuple[str, str], int] = field(default_factory=dict)
    short: dict[str, list[int]] = field(default_factory=lambda: defaultdict(list))
    sym_by_file: dict[str, list[int]] = field(default_factory=lambda: defaultdict(list))
    out: dict[str, dict[int, list[int]]] = field(default_factory=lambda: defaultdict(lambda: defaultdict(list)))
    inn: dict[str, dict[int, list[int]]] = field(default_factory=lambda: defaultdict(lambda: defaultdict(list)))
    sim: dict[int, list[tuple[int, float]]] = field(default_factory=lambda: defaultdict(list))
    ep_by_owner: dict[str, list[int]] = field(default_factory=lambda: defaultdict(list))
    spec_terms: dict[int, tuple[list[str], list[str], list[str]]] = field(default_factory=dict)
    spec_df: dict[str, int] = field(default_factory=dict)
    spec_inv: dict[str, list[int]] = field(default_factory=dict)   # token -> specs containing it (ODSF-309)
    flow_steps: dict[int, list[tuple[int, int]]] = field(default_factory=dict)  # flow -> [(sequence, step)] (ODSF-311)
    spec_heads: dict[int, list[str]] = field(default_factory=dict)              # spec -> its first headings (ODSF-311)
    spec_by_id: dict[str, int] = field(default_factory=dict)        # lower-case spec id -> spec
    type_count: dict[str, int] = field(default_factory=dict)        # node type -> count, computed once
    code_inv: dict[str, list[tuple[int, int]]] = field(default_factory=dict)  # word -> (symbol, weight): name 3, path 2, docstring 1
    err_inv: dict[str, list[int]] = field(default_factory=dict)     # word of an error message -> ErrorSignature nodes
    ticket_inv: dict[str, list[int]] = field(default_factory=dict)  # word of a ticket title -> tickets
    n_symbols: int = 0
    n_edges: int = 0
    # ADR-DEVKB-007: what the pull-request layer saw (manifest `github`), and each MERGES/CLOSES edge's confidence and
    # whether its target is unverified, which the integer adjacency above does not keep.
    github: dict = field(default_factory=dict)
    link_meta: dict[tuple[str, int, int], tuple[float, bool]] = field(default_factory=dict)
    # ADR-DEVKB-009: a CALLS edge that crosses a language, (caller, callee) -> its mechanism (`extern-c`, `ctypes`, ...)
    boundary: dict[tuple[int, int], str] = field(default_factory=dict)

    # ── lookups ────────────────────────────────────────────────────────────
    def node(self, node_type: str, key: str) -> int | None:
        return self.by_key.get((node_type, key))

    def targets(self, verb: str, src: int) -> list[int]:
        return self.out[verb].get(src, []) if verb in self.out else []

    def sources(self, verb: str, dst: int) -> list[int]:
        return self.inn[verb].get(dst, []) if verb in self.inn else []

    def type_counts(self) -> dict[str, int]:
        return self.type_count


def _read_manifest(devkb_dir: Path) -> dict:
    try:
        return json.loads((devkb_dir / "manifest.json").read_text())
    except (OSError, ValueError):
        return {}


def _signature(devkb_dir: Path) -> list:
    sig: list = [CACHE_VERSION]
    for name in ("nodes.jsonl", "edges.jsonl", "manifest.json"):
        try:
            st = (devkb_dir / name).stat()
            sig += [name, st.st_size, st.st_mtime_ns]
        except OSError:
            sig += [name, None, None]
    return sig


def _build(code: str, repo_root: Path, devkb_dir: Path) -> CompactIndex:
    manifest = _read_manifest(devkb_dir)
    idx = CompactIndex(code=code, repo_root=str(repo_root), built_at=manifest.get("built_at", ""),
                       git_head=known_commit(manifest.get("git_head")),
                       github=manifest.get("github") if isinstance(manifest.get("github"), dict) else {})
    uid_to_i: dict[str, int] = {}
    for line in (devkb_dir / "nodes.jsonl").read_text().splitlines():
        if not line:
            continue
        n = json.loads(line)
        i = len(idx.types)
        t, key = n["type"], n["natural_key"]
        uid_to_i[n["uid"]] = i
        idx.types.append(t)
        idx.keys.append(key)
        wanted = KEEP_PROPS.get(t)
        idx.props.append({k: n["properties"][k] for k in wanted if k in n["properties"]} if wanted else {})
        idx.by_key[(t, key)] = i
        if t == "Symbol":
            path, _, qual = key.partition("::")
            idx.short[qual.rsplit(".", 1)[-1]].append(i)
            idx.sym_by_file[path].append(i)
        elif t == "Endpoint" and n["properties"].get("owner_symbol"):
            idx.ep_by_owner[n["properties"]["owner_symbol"]].append(i)
    for line in (devkb_dir / "edges.jsonl").read_text().splitlines():
        if not line:
            continue
        e = json.loads(line)
        a, b = uid_to_i.get(e["from_uid"]), uid_to_i.get(e["to_uid"])
        if a is None or b is None:
            continue
        verb = e["verb"]
        idx.out[verb][a].append(b)
        idx.inn[verb][b].append(a)
        idx.n_edges += 1
        if verb == "CALLS" and e["properties"].get("source") in BOUNDARY_MECHANISMS:
            idx.boundary[(a, b)] = e["properties"]["source"]
        if verb in ("MERGES", "CLOSES"):
            props = e["properties"]
            idx.link_meta[(verb, a, b)] = (float(props.get("confidence") or 0.0), bool(props.get("unverified")))
        if verb == "SIMILAR_TO":
            idx.sim[a].append((b, float(e["properties"].get("weighted_score") or 0.0)))
        elif verb == "STEP":
            idx.flow_steps.setdefault(a, []).append((int(e["properties"].get("sequence") or 0), b))
    for lst in idx.sim.values():
        lst.sort(key=lambda p: -p[1])
        del lst[8:]
    for steps in idx.flow_steps.values():
        steps.sort()
    # Spec search terms: title, path and the first headings of each document, read once.
    df: dict[str, int] = defaultdict(int)
    inv: dict[str, list[int]] = {}
    for i, t in enumerate(idx.types):
        if t != "Spec":
            continue
        path = idx.keys[i]
        heads: list[str] = []
        try:
            if within(repo_root, path) is None:
                raise OSError("the graph names a path outside the repository")
            with open(repo_root / path, errors="replace") as fh:
                for _ in range(120):
                    ln = fh.readline()
                    if not ln:
                        break
                    if ln.startswith("#"):
                        heads.append(ln.lstrip("# ").strip())
        except OSError:
            pass
        title_w = words(idx.props[i].get("title", "") + " " + str(idx.props[i].get("spec_id") or ""))
        path_w = words(path)
        head_w = words(" ".join(heads))
        idx.spec_terms[i] = (title_w, path_w, head_w)
        idx.spec_heads[i] = heads[:12]
        for w in set(title_w) | set(path_w) | set(head_w):
            df[w] += 1
            inv.setdefault(w, []).append(i)
        sid = str(idx.props[i].get("spec_id") or "").strip().lower()
        if sid:
            idx.spec_by_id[sid] = i
    idx.spec_df = dict(df)
    idx.spec_inv = inv
    counts: dict[str, int] = defaultdict(int)
    for t in idx.types:
        counts[t] += 1
    idx.type_count = dict(counts)
    idx.n_symbols = counts.get("Symbol", 0)
    # Word indexes for the developer-task tools (ODSF-310): find code by what it is called and says, an error by its
    # message, a past ticket by its title. Built once with the graph, so a query is a few dictionary lookups.
    for i, t in enumerate(idx.types):
        if t == "Symbol":
            path, _, qual = idx.keys[i].partition("::")
            weight: dict[str, int] = {}
            for w in words(qual):
                weight[w] = 3
            for w in words(path):
                weight[w] = max(weight.get(w, 0), 2)
            for w in words(idx.props[i].get("docstring_summary") or ""):
                weight[w] = max(weight.get(w, 0), 1)
            for w, wt in weight.items():
                idx.code_inv.setdefault(w, []).append((i, wt))
        elif t == "ErrorSignature":
            p = idx.props[i]
            for w in set(words((p.get("message_template") or "") + " " + (p.get("label") or ""))):
                idx.err_inv.setdefault(w, []).append(i)
        elif t == "Ticket":
            for w in set(words(idx.props[i].get("title") or "")):
                idx.ticket_inv.setdefault(w, []).append(i)
    # Plain dicts only: a defaultdict built from a lambda cannot be pickled.
    idx.short, idx.sym_by_file = dict(idx.short), dict(idx.sym_by_file)
    idx.ep_by_owner, idx.sim = dict(idx.ep_by_owner), dict(idx.sim)
    idx.out = {v: dict(m) for v, m in idx.out.items()}
    idx.inn = {v: dict(m) for v, m in idx.inn.items()}
    return idx


def load_index(code: str, repo_root: Path, devkb_dir: Path, use_cache: bool = True) -> CompactIndex:
    """Read the cache when it still matches the graph files, else rebuild and save it."""
    cache = cache_path(devkb_dir, repo_root)
    sig = _signature(devkb_dir)
    if use_cache and cache is not None and cache.exists():
        try:
            if hasattr(os, "getuid") and cache.stat().st_uid != os.getuid():
                raise OSError("the cache file belongs to another user")
            with open(cache, "rb") as fh:
                saved_sig, idx = pickle.load(fh)
            if saved_sig == sig:
                return idx
        except Exception:  # a stale or corrupt cache is rebuilt, never trusted
            pass
    if not (Path(devkb_dir) / "nodes.jsonl").exists():
        raise GraphNotBuilt(f"no devkb graph at {devkb_dir}: run `devkb build --project {repo_root}` first")
    idx = _build(code, repo_root, devkb_dir)
    if cache is None:
        return idx
    try:
        cache.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        part = cache.with_name(f"{cache.name}.{os.getpid()}.part")
        with open(part, "wb") as fh:
            pickle.dump((sig, idx), fh, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(part, cache)
    except OSError:
        pass
    return idx


class Staleness:
    """Whether the repository has moved past the commit the graph was built at.

    The first call answers synchronously. After that the answer is refreshed in a background thread when it is
    older than `ttl` seconds, so no tool call ever waits on `git` for it (ODSF-309: a synchronous refresh every
    5 seconds put a 5 to 30 ms spike on whichever call happened to land in the window)."""

    def __init__(self, repo_root: Path, built_head: str, ttl: float = 5.0) -> None:
        self.repo_root, self.built_head, self.ttl = repo_root, built_head, ttl
        self._at = 0.0
        self._value = (False, "", 0)
        self._busy = False

    def _refresh(self) -> None:
        head, behind = "", 0
        try:
            head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo_root, capture_output=True,
                                  text=True, timeout=5).stdout.strip()
            if head and self.built_head and head != self.built_head:
                out = subprocess.run(["git", "rev-list", "--count", f"{self.built_head}..HEAD"], cwd=self.repo_root,
                                     capture_output=True, text=True, timeout=5).stdout.strip()
                behind = int(out) if out.isdigit() else 0
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        self._value = (bool(head and self.built_head and head != self.built_head), head, behind)
        self._at = time.monotonic()
        self._busy = False

    def check(self) -> tuple[bool, str, int]:
        if self._at == 0.0:
            self._refresh()
        elif time.monotonic() - self._at >= self.ttl and not self._busy:
            self._busy = True
            threading.Thread(target=self._refresh, daemon=True).start()
        return self._value


class Telemetry:
    """One JSON line per call: tool, milliseconds, reply bytes. This is how the
    API is dogfooded and how the benchmark proves what the graph returned."""

    def __init__(self, devkb_dir: Path, enabled: bool = True, source: str = "mcp") -> None:
        self.path = devkb_dir / TELEMETRY_NAME
        self.enabled = enabled and os.environ.get("DEVKB_TELEMETRY") != "0"
        self.source = source                     # who asked: "mcp" (the server) or "cli" (a shell command), #127

    def log(self, tool: str, ms: float, size: int, ok: bool, **extra) -> None:
        if not self.enabled:
            return
        try:
            with open(self.path, "a") as fh:
                fh.write(json.dumps({"t": round(time.time(), 3), "tool": tool, "ms": round(ms, 2),
                                     "bytes": size, "ok": ok, "source": self.source,
                                     **({"session": os.environ["DEVKB_SESSION"]} if os.environ.get("DEVKB_SESSION") else {}),
                                     **extra}) + "\n")
        except OSError:
            pass
