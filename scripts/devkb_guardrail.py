#!/usr/bin/env python3
"""devkb guardrail: a PreToolUse hook that reminds the agent to ask devkb before searching code by text.

Fires on the Grep tool, and on a Bash command that runs grep / rg / git grep as a search (not as a filter after a
pipe), when the search touches a repository devkb serves: a directory holding `.devkb/`, the devkb source tree
(`devkb/cli.py`), or the C/C++ corpus under ~/.cache/devkb. Never blocks: it only adds context.
Off when DEVKB_GUARDRAIL=0 (benchmark arms without the guardrail). Every firing is appended to
~/.claude/hooks/devkb-guardrail.log (time, session, tool, repo) so its effect can be measured.

Registered by this repository's `.claude/settings.json` (#126), and possibly also machine-wide in
`~/.claude/settings.json`: a session is reminded once, at its first code search, however many copies run.
"""
import hashlib
import subprocess
import json
import os
import random
import re
import shlex
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import devkb  # noqa: E402,F401  importing it hardens every git this hook runs
PENDING = Path.home() / ".claude" / "hooks" / ".devkb-guardrail-pending"

REMINDER = ("devkb guardrail: this is a code search in a repository devkb serves ({repo}). For 'where is X defined', "
            "'who calls / uses X', 'what is in this file' or 'what does a change to X touch', ask devkb first "
            "(`{cmd} symbol|uses|outline|pack ... --project {repo}`{mcp}) and check its answer against the source. "
            "grep stays right for filtering output, literal strings, and checking an edit.")


def reminder(repo: Path) -> str:
    """#375: the reminder names the command this session can run (`devkb_exe`) and the MCP tools only when a devkb MCP
    server is configured where Claude Code reads one (`mcp_configured`); it no longer asks for a dogfood log (#126)."""
    return REMINDER.format(repo=repo, cmd=devkb_exe(repo), mcp=" or the mcp__devkb tools" if mcp_configured(repo) else "")


def mcp_configured(repo: Path) -> bool:
    """Whether a devkb MCP server is configured: the repository's `.mcp.json`, the user's `~/.claude.json` (user scope, or
    this project's local scope), or a devkb plugin enabled in the user's, the project's or the local settings. A session started with
    `--strict-mcp-config` cannot be seen from here; then the reminder may name tools the session lacks."""
    def servers(path: Path, *keys: str) -> dict:
        try:
            d = json.loads(path.read_text())
            for k in keys:
                d = d.get(k) or {}
            return d.get("mcpServers") or {}
        except (OSError, ValueError, AttributeError):
            return {}
    home = Path.home()
    if any("devkb" in x for x in (servers(repo / ".mcp.json"), servers(home / ".claude.json"),
                                  servers(home / ".claude.json", "projects", str(repo.resolve())))):
        return True
    for f in (home / ".claude" / "settings.json", repo / ".claude" / "settings.json", repo / ".claude" / "settings.local.json"):
        try:                                     # user, project and local scope plugins (#378 review)
            plugins = json.loads(f.read_text()).get("enabledPlugins") or {}
            if any(v and k.split("@")[0] == "devkb" for k, v in plugins.items()):
                return True
        except (OSError, ValueError, AttributeError):
            pass
    return False


SEARCH = re.compile(r"(?:^|[;&|(]\s*|\bxargs\s+)(?:git\s+grep|grep|egrep|rg)\b")


def served_repo(path: Path) -> Path | None:
    try:
        p = path.expanduser().resolve()
    except OSError:
        return None
    cache = (Path.home() / ".cache" / "devkb").resolve()
    for d in [p, *p.parents]:
        if d == cache:
            return None
        if d.parent == cache / "cpp-corpus" or (d / ".devkb").is_dir() or (d / "devkb" / "cli.py").is_file():
            from devkb.project_context import link_refusal  # noqa: PLC0415
            return None if link_refusal(d) else d                    # a refused repository is searched as if devkb did not serve it
    return None


def search_segments(cmd: str) -> list[str]:
    """The pipeline stages that search: a grep after `|` filters another command's output and does not count."""
    out = []
    # words inside quotes are text (a commit message, an echo), not a command: blank them before looking for a search
    cmd = re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", "''", re.sub(r"<<-?\s*'?(\w+)'?.*?\n\1\b", "", cmd, flags=re.S))
    for part in re.split(r"&&|\|\||;|\n", cmd):
        stages = [s.strip() for s in part.split("|")]
        if SEARCH.search(stages[0]) or any(s.startswith("xargs") and SEARCH.search(s) for s in stages[1:]):
            out.append(part)
    return out


def bash_dirs(cmd: str, cwd: Path) -> list[Path]:
    dirs = [cwd]
    try:
        words = shlex.split(cmd, comments=True, posix=True)
    except ValueError:
        words = cmd.split()
    for i, w in enumerate(words):
        if w == "cd" and i + 1 < len(words):
            dirs.insert(0, Path(words[i + 1]).expanduser() if words[i + 1].startswith(("/", "~")) else cwd / words[i + 1])
        elif w.startswith(("/", "~/")) and not w.startswith("/dev/"):
            dirs.append(Path(w))
    return dirs


def first_copy(ev: dict) -> bool:
    """True for the first copy of this hook to see this tool call; the others stay silent. Atomic (O_EXCL), so two
    copies running at once cannot both answer. Markers older than a day are cleared."""
    key = ev.get("tool_use_id") or hashlib.sha1(json.dumps([ev.get("session_id"), ev.get("tool_name"), ev.get("tool_input"),
                                                            int(time.time() // 10)], sort_keys=True).encode()).hexdigest()
    d = Path.home() / ".claude" / "hooks" / ".devkb-guardrail-seen"
    try:
        d.mkdir(parents=True, exist_ok=True)
        os.close(os.open(d / "".join(c for c in key if c.isalnum() or c in "-_")[:80], os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return False
    except OSError:
        return True
    if random.random() < 0.02:
        cutoff = time.time() - 86400
        for m in d.iterdir():
            try:
                if m.stat().st_mtime < cutoff:
                    m.unlink()
            except OSError:
                pass
    return True


def first_of_session(ev: dict) -> bool:
    """One reminder per session (#126 measurement: about 12 per run were ignored, so more add cost, not use)."""
    sid = "".join(c for c in str(ev.get("session_id") or "") if c.isalnum() or c in "-_")[:80]
    if not sid:
        return True
    d = Path.home() / ".claude" / "hooks" / ".devkb-guardrail-seen"
    try:
        d.mkdir(parents=True, exist_ok=True)
        os.close(os.open(d / f"session-{sid}", os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return False
    except OSError:
        return True
    return True


def bash_pattern(command: str) -> str:
    """The pattern of the first grep / rg in a command: the `-e` value, else the first word that is not an option."""
    try:
        words = shlex.split(command, comments=True)
    except ValueError:
        return ""
    for i, w in enumerate(words):
        if w in ("grep", "egrep", "rg"):
            words = words[i + 1:]
            break
    else:
        return ""
    skip = False
    for i, w in enumerate(words):
        if skip:                                 # the value of an option that takes one (#215): never the pattern
            skip = False
            continue
        if w == "-e" and i + 1 < len(words):
            es = [words[j + 1] for j in range(i, len(words) - 1) if words[j] == "-e"]
            return "\\|".join(es)              # every -e is part of the question (#185)
        if w in VALUE_OPTIONS or (re.fullmatch(r"-[A-Za-z]*[ABCmtgT]", w) and not w.startswith("--")):
            skip = True
            continue
        if not w.startswith("-"):
            return w
    return ""


VALUE_OPTIONS = {"--include", "--exclude", "--exclude-dir", "--type", "-t", "--glob", "-g", "--max-count", "-m",
                 "--after-context", "--before-context", "--context", "-A", "-B", "-C", "--type-not", "-T", "-f", "--file"}


# What may follow a one-file grep and still leave its output as `N:text` lines of that file: a window onto the same lines (#285).
KEEPS_LINES = {"head", "tail", "cat"}
REDIRECT = re.compile(r"\d*(?:>>?|>&|&>|>\|)|<")


def grep_segment(words: list[str], cwd: Path) -> tuple[list[str] | None, Path]:
    """The words of the command's grep, and the directory it runs in: `cd DIR && grep ...` searches DIR; a stderr redirect (`2>&1`, `2>/dev/null`)
    and a pipe into `head`, `tail` or `cat` leave the output as the file's own lines. Any other pipe, a redirect of stdout, a subshell or a
    second command that changes the output: None (#285)."""
    segs: list[list[str]] = [[]]
    for w in words:
        if w in ("&&", "||", ";", "|"):
            segs.append([w])
            segs.append([])
        else:
            segs[-1].append(w)
    segs = [s for s in segs if s]
    for i, s in enumerate(segs):
        if s[0] in ("&&", "||", ";", "|"):
            continue
        if s[0] == "cd" and len(s) == 2:                     # `cd lib && grep ...`: the search runs in lib
            cwd = (cwd / s[1]).resolve() if not Path(s[1]).is_absolute() else Path(s[1])
            continue
        cmd = s[1] if s[0] == "git" and len(s) > 1 else s[0]
        if cmd not in ("grep", "egrep", "rg"):
            if s[0] in ("echo", "true", "export", "set") or re.fullmatch(r"\w+=\S*", s[0]):
                continue
            return None, cwd
        out: list[str] = []
        j = 0
        while j < len(s):                                    # strip redirections, keep what stdout still prints
            w = s[j]
            if REDIRECT.fullmatch(w):
                target = s[j + 1] if j + 1 < len(s) else ""
                fd = out.pop() if out and out[-1].isdigit() else ""        # `2` of `2>&1`: lexed apart from its operator
                if fd == "2" and (w in (">", ">>") or (w == ">&" and target in ("1", "2"))):
                    j += 2                                   # stderr only: stdout is untouched
                    continue
                return None, cwd                             # stdout (or stdin) is redirected: its lines are not what grep printed
            out.append(w)
            j += 1
        for t in segs[i + 1:]:                               # what the output is piped into
            if t[0] == "|":
                continue
            if t[0] in ("&&", "||", ";"):
                return None, cwd                             # another command follows: its output is mixed into grep's
            if t[0] not in KEEPS_LINES or (t[0] == "cat" and len(t) > 1):      # `cat -n` / `cat -b` number the lines again; a bare `cat` copies them
                return None, cwd
        return out, cwd
    return None, cwd


def single_bash_file(command: str, cwd: Path, repo: Path) -> str | None:
    """Resolve an explicit file operand for a search that requests numbered output."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        return None
    words, cwd = grep_segment(words, cwd)
    if words is None:
        return None
    if words[:2] == ["git", "grep"]:
        words = words[1:]
    if not words or words[0] not in ("grep", "egrep", "rg"):
        return None
    operands = []
    has_pattern = False
    has_line_numbers = False
    after_options = False
    args = iter(words[1:])
    for word in args:
        if re.fullmatch(r"[();<>|&]+", word):
            return None
        if not after_options and word == "--":
            after_options = True
        elif not after_options and word == "-e":
            if next(args, None) is None:
                return None
            has_pattern = True
        elif not after_options and word.startswith("--"):
            # long options that change neither the pattern nor the file operand (#137)
            if word == "--line-number":
                has_line_numbers = True
            elif not re.fullmatch(r"--(?:recursive|ignore-case|word-regexp|extended-regexp|fixed-strings|basic-regexp|"
                                  r"perl-regexp|with-filename|no-messages|(?:after|before)-context=\d+|context=\d+|"
                                  r"max-count=\d+|colou?r(?:=\w+)?)", word):
                return None
        elif not after_options and word.startswith("-"):
            # flags without an argument, and the context and count options with theirs (-A3, -A 3, -nA3, -m 5; #137)
            m = re.fullmatch(r"-([rRnHhEFiwIsPU]*)(?:([ABCm])(\d*))?", word)
            if not m or word == "-":
                return None
            has_line_numbers |= "n" in m.group(1)
            if m.group(2) and not m.group(3) and not (next(args, None) or "").isdecimal():
                return None
        elif not has_pattern:
            has_pattern = True
        else:
            operands.append(word)
    if not has_line_numbers or len(operands) != 1 or re.search(r"[$`*?\[\]{}~\r\n]", operands[0]):
        return None
    try:
        path = (cwd / operands[0]).resolve()
        if path.is_file():
            return path.relative_to(repo).as_posix()
    except (OSError, ValueError):
        pass
    return None


# One line of wrapper each (SPEC-DKB-007 R5, #217): the rest is content.
SUBSTITUTED = "devkb answered this search from the graph (Complete); repeat the command for grep's own lines.\n{answers}"
READ_ANSWER = "devkb answered this definition search from the graph; repeat the command for grep's own lines.\n{answers}"
ALONGSIDE = "devkb, from the graph (the command still ran):\n{answers}"
ALONGSIDE_CAP = 1500                             # an answer beside grep's output never costs more than a short page (§3.4)
MAX_ANSWER = 8000
# A search for a name is a direct-use question (#154): direct callers and the definition, not callers at any depth.
QUESTION = "refactor"


CODE_EXTS = {".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx", ".inl", ".ipp", ".tpp", ".py", ".js", ".jsx", ".ts",
             ".tsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt", ".cs", ".rb", ".php", ".swift", ".scala", ".lua", ".sh",
             ".m", ".mm", ".vue", ".pl", ".sql"}
DOC_TYPES = {"md", "markdown", "txt", "text", "rst", "json", "yaml", "yml", "toml", "xml", "html", "csv", "log", "tex",
             "org", "ini", "cfg", "lock", "svg", "pdf", "doc", "docx"}
WILDCARD = re.compile(r"[$`*?\[\]{}~]")


def documents_only(globs: list[str]) -> bool:
    """True when include globs leave only non-code files (`*.md`, `**/*.{md,txt}`). A glob with no extension is unknown."""
    exts: list[str] = []
    for g in globs:
        found = re.findall(r"\.([A-Za-z0-9_+]+)(?=$|[,}])", g)
        if not found:
            return False
        exts += ["." + e.lower() for e in found]
    return bool(exts) and not any(e in CODE_EXTS for e in exts)


def operand_paths(operands: list[str], cwd: Path) -> tuple[list[Path], str | None]:
    """(resolved paths, why they are not all plain directories). A wildcard operand stands for its fixed prefix."""
    paths: list[Path] = []
    why = None
    for o in operands:
        wild = bool(WILDCARD.search(o.lstrip("~")))
        if wild:
            fixed = []
            for part in o.split("/"):
                if WILDCARD.search(part.lstrip("~")):
                    break
                fixed.append(part)
            o = "/".join(fixed) or "."
            why = why or "glob-operand"
        try:
            path = Path(o).expanduser()
            path = (path if path.is_absolute() else cwd / path).resolve()
        except (OSError, RuntimeError):
            why = why or "path-unreadable"
            continue
        paths.append(path)
        if not wild and not path.is_dir():
            why = why or ("file-operand" if path.is_file() else "path-missing")
    return paths, why


def is_trim_stage(st: list[str]) -> bool:
    """`head` / `tail` with only a line count (`-n N`, `-nN`, `-N`, `--lines=N`): it shortens output, not the question."""
    if not st or st[0] not in ("head", "tail"):
        return False
    args = st[1:]
    k = 0
    while k < len(args):
        a = args[k]
        if a == "-n" and k + 1 < len(args) and re.fullmatch(r"\+?\d+", args[k + 1]):
            k += 2
        elif re.fullmatch(r"-n\+?\d+|-\d+|--lines=\+?\d+", a):
            k += 1
        else:
            return False
    return True


def bash_search(command: str, cwd: Path) -> tuple[list[Path], str | None]:
    """(the paths the shell search covers, why it is not the plain question `where is NAME used in these folders`; None
    when it is). Paths are the operands of the search stages, or the directory the search runs in when it names none."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = "#"
        words = list(lexer)
    except ValueError:
        return [], "unparsable"
    stages: list[list[str]] = [[]]
    ops: list[str] = []
    for w in words:
        if re.fullmatch(r"[|&;()<>]+", w):
            if w in ("|", "||", "&&", ";", "&"):
                ops.append(w)
                stages.append([])
            else:
                ops.append("syntax")
        else:
            stages[-1].append(w)
    # `search | head -5`: every stage after the search that only trims lines is the same question (#174)
    while len(stages) > 1 and ops[-1] == "|" and is_trim_stage(stages[-1]):
        stages.pop()
        ops.pop()
    paths: list[Path] = []
    reasons: list[str] = []
    searches = 0
    here = cwd
    for i, st in enumerate(stages):
        while st and re.fullmatch(r"\w+=\S*", st[0]):
            st = st[1:]
        piped = i > 0 and ops[i - 1] == "|"
        if st[:1] == ["cd"] and len(st) > 1:
            p = Path(st[1]).expanduser()
            here = (p if p.is_absolute() else here / p)
            continue
        kind = " ".join(st[:2]) if st[:2] == ["git", "grep"] else (st[0] if st else "")
        if kind not in ("grep", "egrep", "rg", "git grep") or piped:
            continue
        searches += 1
        args = st[len(kind.split()):]
        pattern_set = recursive = after = False
        operands: list[str] = []
        globs: list[str] = []
        if kind not in ("grep", "egrep"):
            reasons.append(f"tool:{kind}")
        it = iter(args)
        for a in it:
            if not after and a == "--":
                after = True
            elif not after and a == "-e":
                if next(it, None) is None:
                    reasons.append("option:-e")
                pattern_set = True
            elif not after and (a == "--color" or a.startswith("--color=")):
                pass
            elif not after and (a.startswith("--include=") or a == "--include"):
                g = a.split("=", 1)[1] if "=" in a else next(it, "")
                globs.append(g)
            elif not after and a.startswith("--"):
                reasons.append(f"option:{a.split('=')[0]}")
            elif not after and a.startswith("-") and len(a) > 1:
                for k, c in enumerate(a[1:]):
                    if c in "rR":
                        recursive = True
                    elif c not in "nHwEF":
                        reasons.append(f"option:-{c}")
                        if c in "ABCm" and k == len(a) - 2:
                            next(it, None)       # `-A 30`: the value is the next argument, not a path (#172)
                        break
            elif not pattern_set:
                pattern_set = True
            else:
                operands.append(a)
        if kind == "rg":
            recursive = True
        if not operands:
            if recursive:
                paths.append(here.resolve())
            else:
                reasons.append("stdin")
        else:
            ps, why = operand_paths(operands, here)
            paths += ps
            if why:
                reasons.append(why)
            if not recursive and why is None:
                reasons.append("not-recursive")
        if globs and documents_only(globs):
            reasons.append("document-glob")
    if not searches:
        return [], "no-search"
    first = []
    real = [st for st in stages if st and not (st[0] == "cd" and len(st) > 1)]   # a leading `cd DIR &&` only moves
    if searches > 1 or len(real) > 1 or (len(stages) > 1 and "&&" not in ops):
        first.append("pipe" if "|" in ops else "compound")
    if "syntax" in ops:
        first.append("shell-syntax")
    reasons = first + reasons
    return paths, (reasons[0] if reasons else None)


def grep_tool_search(inp: dict, cwd: Path) -> tuple[list[Path], str | None]:
    """The same for a Grep tool call."""
    why = None
    mode = inp.get("output_mode") or "files_with_matches"       # the Grep tool's default
    if mode == "files_with_matches":
        why = "option:files"                     # a file list is the question `grep -l` asks, not a caller list
    elif mode != "content":
        why = f"output_mode:{mode}"
    elif inp.get("-i"):
        why = "option:-i"
    elif any(inp.get(k) for k in ("-A", "-B", "-C", "context")):
        why = "context"
    elif inp.get("multiline"):
        why = "multiline"
    globs = [inp["glob"]] if inp.get("glob") else []
    if why is None and ((globs and documents_only(globs)) or str(inp.get("type") or "").lower() in DOC_TYPES):
        why = "document-glob"
    paths, pwhy = operand_paths([inp["path"]] if inp.get("path") else ["."], cwd)
    return paths, why or pwhy


def repo_of(paths: list[Path]) -> tuple[Path | None, str | None]:
    """(the one repository all paths are in, why not)."""
    repos = {served_repo(p) for p in paths}
    if not paths or None in repos:
        return None, "outside-repo"
    if len(repos) > 1:
        return None, "several-repos"
    return repos.pop(), None


MAX_CHANGED = 20          # more changed code files than this: the graph is stale, no per-name check (#409)
CITED = re.compile(r"(?<![\w/.-])(/?(?:[\w.-]+/)*[\w.-]+\.[A-Za-z0-9]+):\d+")


def changed_code_files(repo: Path, scope: list[str] | None) -> set[str] | None:
    """The code files, in the searched scope, that may differ from what the graph was built from: changed since the commit it was built at
    (committed, staged or edited) and new files. None when that cannot be told (no known build commit, git fails): stale (#409)."""
    from devkb import misses
    built, _head = misses.graph_state(repo)
    if not built:
        return None
    sc = scope or ["."]
    try:
        d = subprocess.run(["git", "-C", str(repo), "diff", "--name-only", "--relative", "--no-renames", built, "--", *sc], capture_output=True, text=True, timeout=5)
        u = subprocess.run(["git", "-C", str(repo), "ls-files", "--others", "--exclude-standard", "--", *sc], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if d.returncode or u.returncode:
        return None
    return {x for x in d.stdout.splitlines() + u.stdout.splitlines() if Path(x).suffix.lower() in CODE_EXTS}


def _mentions(repo: Path, rel: str, built: str, names: list[str]) -> bool:
    """Whether a changed file, as it is now or as the graph saw it, holds any of the names: a change that never touches a name cannot
    change the graph's answer for it (a caller added, removed or moved)."""
    texts = []
    try:
        texts.append((repo / rel).read_text(errors="replace"))
    except OSError:
        pass
    b = subprocess.run(["git", "-C", str(repo), "show", f"{built}:./{rel}"], capture_output=True, text=True, timeout=5)
    if b.returncode == 0:
        texts.append(b.stdout)
    return any(n in t for n in names for t in texts)


def cites_changed(repo: Path, scope: list[str] | None, text: str) -> bool:
    """Whether an answer's `path:line` cites a code file changed since the build: its line numbers cannot be trusted (#409)."""
    changed = changed_code_files(repo, scope)
    if changed is None:
        return True
    root = str(repo).rstrip("/") + "/"
    return bool(changed & {m.removeprefix(root) for m in CITED.findall(text)})


def stale_for(repo: Path, scope: list[str] | None, names: list[str], answers: list[str]) -> bool:
    """`graph_stale`, narrowed to what the answer depends on (#409). A graph that has not seen some changed files still answers a search
    for names that no changed file mentions, as long as the answer cites no changed file (its line numbers would be wrong)."""
    if not graph_stale(repo, scope):
        return False
    from devkb import misses
    changed = changed_code_files(repo, scope)
    if changed is None or len(changed) > MAX_CHANGED:
        return True
    root = str(repo).rstrip("/") + "/"
    cited = {m.removeprefix(root) for a in answers for m in CITED.findall(a)}
    if changed & cited:
        return True
    built = misses.graph_state(repo)[0]
    return any(_mentions(repo, f, built, names) for f in changed)


def scope_of(paths: list[Path], repo: Path) -> list[str] | None:
    """The repository-relative folders the search is limited to; None when it covers the whole repository."""
    out = []
    for p in paths:
        try:
            rel = p.relative_to(repo).as_posix()
        except ValueError:
            continue
        if rel == ".":
            return None
        out.append(rel)
    return out or None


def filter_pack(text: str, scope: list[str]) -> tuple[str, int]:
    """Keep the callers (and test files) under `scope`; (filtered text, callers kept). Counts in the headings follow."""
    def inside(f: str) -> bool:
        return any(f == d or f.startswith(d + "/") for d in scope)
    out, section, kept, counts = [], "", 0, {}
    for line in text.splitlines():
        if line.startswith("## "):
            section = line
        m = re.match(r"- `([^`]+)`", line)
        if m and (section.startswith("## Files with a direct caller") or section.startswith("## Test files among them")):
            if not inside(m.group(1).split(":")[0]):
                continue
            counts[section[:12]] = counts.get(section[:12], 0) + 1
            kept += section.startswith("## Files with") and 1 or 0
        out.append(line)
    res = "\n".join(out)
    res = re.sub(r"(## Files with a direct caller \()\d+", lambda m: m.group(1) + str(counts.get("## Files wit", 0)), res)
    res = re.sub(r"(## Test files among them \()\d+", lambda m: m.group(1) + str(counts.get("## Test file", 0)), res)
    # a section left empty reads "none"
    res = re.sub(r"(## Test files among them \(0\)\n)(?!- none)", r"\1- none\n", res)
    return res, kept


def again(ev: dict, inp: dict) -> bool:
    """True the second time this session makes exactly this search: the agent asked for the raw matches."""
    sid = "".join(c for c in str(ev.get("session_id") or "") if c.isalnum() or c in "-_")[:80]
    key = hashlib.sha1(json.dumps([sid, ev.get("tool_name"), inp], sort_keys=True).encode()).hexdigest()
    d = Path.home() / ".claude" / "hooks" / ".devkb-guardrail-seen"
    try:
        d.mkdir(parents=True, exist_ok=True)
        os.close(os.open(d / f"sub-{key}", os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return True
    except OSError:
        return True
    return False


KEYWORDS = {"def", "class", "struct", "enum", "union", "interface", "fn", "func", "function", "void", "static", "inline",
            "virtual", "async", "public", "private", "protected", "pub"}


def listing_shape(pattern: str) -> bool:
    """Does every alternative of a keyword pattern read as a definition listing (`^def `, `"    def "`, `class `), not as the word searched as text
    (`async`, `static`, `\\bclass\\b`)? A listing is anchored at the line start or has whitespace beside the keyword (#282)."""
    alts = [a for a in re.split(r"\\\||\|", pattern) if a.strip()]
    return bool(alts) and all(a.lstrip().startswith("^") or a != a.strip() or re.search(r"^\\s|\\s$", a) for a in alts)


ANCHORED_NAME = re.compile(r"\^\s*(?:\\s\*)?[A-Za-z_][\w.:]*(?:\\?\()?")           # `^name`, `^\s*name`, `^name(`
ANCHORED_ALTERNATIVES = re.compile(r"(?:^|\\\|)\^|\$(?:$|\\\|)")                   # an alternative that starts at `^` or ends at `$`


def classify(tool: str, inp: dict, pattern: str, why: str | None, paths: list[Path] | None = None) -> str:
    """What a search asks (SPEC-DKB-007 §3.2), from the whole search: pattern, flags, operands, pipes and the tool; the
    names alone never decide it (#214). First match wins. It reads no graph and changes no answer."""
    from devkb import misses
    cmd = search_part(inp.get("command", "")) if tool == "Bash" else ""
    why = why or ""
    bare = re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", "''", cmd)     # quoted text cannot hold an option or a pipe
    first = bare.split("|", 1)[0]
    ctx = (tool == "Grep" and any(inp.get(k) for k in ("-A", "-B", "-C", "context"))) or \
        bool(re.search(r"(?:^|\s)-(?:[A-Za-z]*[ABC]\s*\d|-(?:after|before)?-?context)", first))
    words = re.findall(r"[A-Za-z_][\w.:]*", re.sub(r"\\[sbdwSBDW<>]", " ", pattern))
    flags = search_flags(tool, inp)              # every option of the search, not only the parser's first reason (#180)
    if flags & {"c", "count"}:
        return "count"
    if flags & {"l", "L", "files"}:
        return "list-files"
    if flags & {"v"}:
        return "invert"
    if why == "document-glob" or (paths and all(p.is_file() and p.suffix.lower() not in CODE_EXTS for p in paths)):
        return "non-code"                         # documents, or named files that hold no code (`.gitignore`, `*.md`)
    if why in ("option:-c",) or why.startswith("output_mode:count") or re.search(r"\|\s*wc\b", cmd):
        return "count"
    if why in ("option:-l", "option:-L", "option:files") or why.startswith("output_mode:files"):
        return "list-files"
    if why == "option:-v":
        return "invert"
    if words and all(w in KEYWORDS for w in words) and listing_shape(pattern):
        return "list-symbols"                     # `^def `, `"    def "`, `^def \|^class `: a file's definitions (a bare `async` is text: #282)
    filt = [f for opts, _q, f in re.findall(r"\|\s*(?:e|f)?grep\s+((?:-\S+\s+)*)(['\"])(.*?)\2", cmd) if "v" not in opts]
    for fw in (re.findall(r"[A-Za-z_]\w*", f) for f in filt):
        if fw and all(w in KEYWORDS for w in fw) and listing_shape(next((f for f in filt if re.findall(r"[A-Za-z_]\w*", f) == fw), "")):
            return "list-symbols"                 # `grep X file | grep "def \|class "`: the definitions that mention X
        if fw and fw[0] in KEYWORDS and len(fw) > 1:
            return "locate"                       # `grep X | grep "def X"`: where X is defined
    defn = misses.definition_name(pattern) or (misses.navigation_names(pattern)
                                                and re.search(r"(?<![\w])(?:def|class|struct|fn|function)(?:\s|\\s)", pattern))
    if defn:
        return "read-body" if ctx else "locate"
    if ctx and misses.navigation_names(pattern):
        return "read-body"                        # the lines around a name: the body it sits in
    if all(ANCHORED_NAME.fullmatch(a) for a in re.split(r"\\\||\|", pattern)):
        return "locate"                           # names anchored at line start (one, or `^A\\|^B`): where they are defined
    if not misses.navigation_names(pattern) or ANCHORED_ALTERNATIVES.search(pattern):
        return "literal"                          # no identifier to look up, or anchored alternatives (`^REPO\|^B =`): grep's job (#329)
    if why in ("file-operand", "not-recursive") or (paths and all(p.is_file() for p in paths)):
        return "in-file"                          # a search confined to named files, whatever its other flags
    if why == "pipe" and re.search(r"\|\s*(?:e|f)?grep\b", cmd):
        return "call-sites-filtered"
    if why in ("", "pipe", "compound", "option:-i", "context", "glob-operand"):
        return "call-sites"
    return "unknown"


def resolved_name(pack: str) -> str | None:
    """The short name of the symbol a pack resolved (`pkg/core.py::Store.put` gives `put`)."""
    m = re.search(r"changing the signature of `([^`]+)`", pack)
    return re.split(r"::|\.", m.group(1))[-1] if m else None


def same_case(name: str, pack: str) -> bool:
    """The pack answers for the name as written, case included (#184, #215): its resolved key's last component is the
    searched name's last component. devkb's resolver also matches other cases, which a case-sensitive grep never does."""
    m = re.search(r"changing the signature of `([^`]+)`", pack)
    if not m:
        return True
    last = lambda k: re.split(r"::|\.", k)[-1]
    return last(m.group(1)) == last(name)


def dialect_of(tool: str, inp: dict) -> tuple[str, bool]:
    """(alternation dialect, case-insensitive) of the search: grep is a basic regex unless -E/-P (or egrep), -F is a
    fixed string; rg, git grep -E and the Grep tool are extended."""
    if tool == "Grep":
        return "ere", bool(inp.get("-i"))
    try:
        words = shlex.split(inp.get("command", ""), comments=True)
    except ValueError:
        return "both", False
    for i, w in enumerate(words):
        if w in ("grep", "egrep", "fgrep", "rg"):
            flags = "".join(x[1:] for x in words[i + 1:] if x.startswith("-") and not x.startswith("--"))
            longs = [x for x in words[i + 1:] if x.startswith("--")]
            nocase = "i" in flags or "--ignore-case" in longs or (w == "rg" and ("S" in flags or "--smart-case" in longs))
            if w == "fgrep" or "F" in flags or "--fixed-strings" in longs:
                return "fixed", nocase
            if w in ("egrep", "rg") or "E" in flags or "P" in flags or "--extended-regexp" in longs:
                return "ere", nocase
            return "bre", nocase
    return "both", False


def context_lines(tool: str, inp: dict) -> int:
    """The trailing context the search prints (`-A N`, `-C N`, the Grep tool's -A/-C), 0 when none."""
    if tool == "Grep":
        return int(inp.get("-A") or inp.get("-C") or inp.get("context") or 0)
    m = re.findall(r"(?:^|\s)-(?:[A-Za-z]*)([AC])\s*(\d+)", re.sub(r"'[^']*'|\"[^\"]*\"", "''", search_part(inp.get("command", ""))))
    return max((int(n) for _k, n in m), default=0)


def asks_context(tool: str, inp: dict) -> bool:
    """The search asks for context lines, before or after (`-A`, `-B`, `-C`, `-NUM`, the Grep tool's options): grep's lines
    around the match are what it wants, and an answer built from the definition does not carry them (#280)."""
    if tool == "Grep":
        return any(inp.get(k) for k in ("-A", "-B", "-C", "context"))
    cmd = re.sub(r"'[^']*'|\"[^\"]*\"", "''", search_part(inp.get("command", "")))
    return bool(re.search(r"(?:^|\s)-[A-Za-z]*[ABC]\s*\d+|(?:^|\s)--(?:after|before)?-?context(?:=|\s)\d+|(?:^|\s)-\d+\b", cmd))


def body_lines(answer: str) -> int:
    """How many lines the definition answer's body spans (its span when the body is not shown)."""
    m = re.search(r"lines (\d+)-(\d+)", answer)
    if m and "Body not shown" in answer:
        return int(m.group(2)) - int(m.group(1)) + 1
    return max(0, len(answer.splitlines()) - 1)


def capped(text: str, cap: int = ALONGSIDE_CAP) -> str:
    """At most `cap` characters, cut at a line, saying how many lines are left out."""
    if len(text) <= cap:
        return text
    lines, out, size = text.splitlines(), [], 0
    for l in lines:
        if size + len(l) + 1 > cap - 60:
            break
        out.append(l)
        size += len(l) + 1
    return "\n".join(out) + f"\n... {len(lines) - len(out)} more lines (grep's own output has them)"


def search_part(cmd: str) -> str:
    """The `&&` / `;` / newline part of a command that holds its first search, quotes intact: what the pattern, the
    options and the pipes of the search are read from (a `-A6` in another part is not this search's)."""
    plain = re.sub(r"<<-?\s*'?(\w+)'?.*?\n\1\b", "", cmd, flags=re.S)
    blank = re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", lambda m: "''" if m.group(0)[0] == "'" else '""' , plain)
    keep = re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", lambda m: "\0" * len(m.group(0)), plain)   # same offsets, quotes masked
    bounds, last = [], 0
    for m in re.finditer(r"&&|\|\||;|\n", keep):
        bounds.append((last, m.start()))
        last = m.end()
    bounds.append((last, len(plain)))
    for a, b in bounds:
        part = plain[a:b]
        stages = [x.strip() for x in re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", "''", part).split("|")]
        if SEARCH.search(stages[0]) or any(x.startswith("xargs") and SEARCH.search(x) for x in stages[1:]):
            return part.strip()
    return cmd


def output_limit(tool: str, inp: dict) -> int | None:
    """How many lines the search prints at most when its output is cut: Grep's `head_limit`, the smallest `| head -N` /
    `| tail -N` after the search. None when the output is not cut (`tail -n +N` is not a cap) (#281)."""
    if tool == "Grep":
        n = inp.get("head_limit")
        return int(n) if isinstance(n, int) and n > 0 else None
    cmd = re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", "''", search_part(inp.get("command", "")))
    limit = None
    for st in (s.split() for s in cmd.split("|")[1:]):
        if is_trim_stage(st):
            m = re.search(r"(\+?)(\d+)", " ".join(st[1:]))
            if m and m.group(1) and st[0] == "tail":
                continue                                         # `tail -n +N` starts at a line: not a cap (`head -n +N` is N lines)
            n = int(m.group(2)) if m else 10                      # a bare `head` / `tail` is a cut at their default of 10 lines (#393)
            limit = n if limit is None else min(limit, n)
    return limit


def within_limit(out: dict | None, limit: int | None) -> dict | None:
    """The answer, or None (the search runs) when a cut search would print fewer lines than the answer carries (#281)."""
    if out is None or limit is None:
        return out
    h = out.get("hookSpecificOutput", {})
    text = h.get("permissionDecisionReason") or h.get("additionalContext") or ""
    rows = sum(1 for ln in text.splitlines() if re.match(r"^(?:\S+:)?\d+:", ln))
    return out if 0 < rows <= limit and "more lines" not in text else None


def log_dropped(ev: dict, limit: int | None) -> None:
    """The cut dropped the answer: the decision line `answer_or_record` wrote says the agent was given it, so it becomes a
    pass-through, with the reason and no answer fields (#281)."""
    try:
        log = Path.home() / ".claude" / "hooks" / "devkb-guardrail.log"
        lines = log.read_text().splitlines()
        last = json.loads(lines[-1]) if lines else {}
        if last.get("session") != ev.get("session_id") or last.get("action") in ("pass-through", "remind"):
            return
        for k in ("answer_sha1", "answer_chars", "answer_head"):
            last.pop(k, None)
        last.update(action="pass-through", chars=0, verdicts=[], reason=f"cut:{limit}" if limit else "cut", question="none")
        log.write_text("\n".join(lines[:-1] + [json.dumps(last)]) + "\n")
    except (OSError, ValueError):
        pass


def search_flags(tool: str, inp: dict) -> set[str]:
    """The output-changing options of the first search: c (count), l/L (file names), v (invert), as letters."""
    if tool == "Grep":
        mode = inp.get("output_mode", "files_with_matches")
        return {"count"} if mode == "count" else {"files"} if mode == "files_with_matches" else set()
    try:
        words = shlex.split(search_part(inp.get("command", "")), comments=True)
    except ValueError:
        return set()
    out: set[str] = set()
    start = next((i for i, x in enumerate(words) if x in ("grep", "egrep", "fgrep", "rg")), None)
    if start is None:
        return out
    skip = False
    for x in words[start + 1:]:
        if x == "|":
            break
        if skip:
            skip = False
            continue
        if x in ("--count",):
            out.add("c")
        elif x in ("--files-with-matches", "--files-without-match"):
            out.add("l")
        elif x == "--invert-match":
            out.add("v")
        elif re.fullmatch(r"-[A-Za-z0-9]+", x):
            for ch in re.sub(r"[ABCm]\d*$", "", x[1:]):
                if ch in "clLv":
                    out.add(ch)
            skip = bool(re.search(r"[ABCmef]$", x))
    return out


ANSWER_QUESTION = {"locate": "symbol", "call-sites": "uses", "call-sites-filtered": "uses", "in-file": "uses", "list-symbols": "outline"}


def question_of(action: str, queries: list[dict], intent: str = "", reason: str = "") -> str:
    """The graph question the answer came from (SPEC-DKB-007 §3.5 reads it to change the intent table, so it must be the one asked, #284): the
    definition's `symbol --source`, a file's `outline`, the call sites' `uses`. A decision that gave no answer logs what the hook checked: the pack
    question of the names it looked up, or `none`."""
    if action == "read-answer" or reason.startswith("body:"):
        return "symbol --source"
    if action in ("span-hint", "outline-on-open") or reason == "outline":
        return "outline"
    if reason == "key":
        return "uses"
    if action in ("substitute", "alongside"):
        asked = ANSWER_QUESTION.get(intent) or ANSWER_QUESTION.get(reason.split(":", 1)[-1])      # `ambiguous:call-sites` names it too
        if asked:
            return asked
    return f"pack {QUESTION}" if queries else "none"


KEEP = Path.home() / ".claude" / "hooks" / ".devkb-guardrail-answers"


def answer_fields(answer: str | None) -> dict:
    """What the agent was given (#214 scope, #218): a hash, the size and the first content line of every answer, and
    with DEVKB_GUARDRAIL_KEEP=1 (benchmarks) the full text in a file named by its hash. Claude Code's session record does
    not keep text a hook adds, so without this nobody can read back what an agent was told."""
    if not answer:
        return {}
    sha = hashlib.sha1(answer.encode()).hexdigest()
    lines = [l for l in answer.splitlines()[1:] if l.strip()] or answer.splitlines()
    if os.environ.get("DEVKB_GUARDRAIL_KEEP") == "1":
        try:
            KEEP.mkdir(parents=True, exist_ok=True)
            f = KEEP / f"{sha}.txt"
            if not f.exists():
                f.write_text(answer)
        except OSError:
            pass
    return {"answer_sha1": sha, "answer_chars": len(answer), "answer_head": (lines[0] if lines else "")[:160]}


def teach_all() -> bool:
    """The teach line on a duplicate and on a span-hint (#375): off unless DEVKB_GUARDRAIL_TEACH_ALL=1. Measured on 9
    tickets x 3 runs per arm (hook of f39cb29 against dace8e9): agents saw the line 17 times against 7, made 0 direct devkb
    queries in both arms, and cost 12.6% more (context +20%, turns +24%), so by #218's rule it is not on by default."""
    return os.environ.get("DEVKB_GUARDRAIL_TEACH_ALL") == "1"


def teach_body() -> bool:
    """The pointer to `devkb symbol NAME --source` on a definition search with context options (-A/-B/-C), which is not replaced (#358). On by default,
    as the ticket asks; DEVKB_GUARDRAIL_TEACH_BODY=0 turns this one off. UNMEASURED: #375 measured the teach line on duplicates at +12.6% cost
    and turned it off by default, so the efficiency work (#339) decides whether this one stays."""
    return os.environ.get("DEVKB_GUARDRAIL_TEACH_BODY", "1") != "0"


def teach_only(ev: dict, inp: dict, always: bool = False) -> dict | None:
    """#375: grep prints devkb's whole answer itself, so the answer is not repeated; the agent is still told, once per
    command and session, which devkb command answers this search. Before, nothing was said, and in 149 benchmark runs
    92 complete answers went by without the agent seeing a devkb command (83 answers carried one)."""
    if not (always or teach_all()) or os.environ.get("DEVKB_GUARDRAIL_TEACH", "1") == "0" or not ev.get("_teach"):
        return None
    sid = "".join(c for c in str(ev.get("session_id") or "") if c.isalnum() or c in "-_")[:80]
    key = hashlib.sha1(json.dumps([sid, "teach", str(ev.get("cwd") or ""), json.dumps(inp, sort_keys=True)]).encode()).hexdigest()
    d = Path.home() / ".claude" / "hooks" / ".devkb-guardrail-seen"
    try:
        d.mkdir(parents=True, exist_ok=True)
        os.close(os.open(d / f"teach-{key}", os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return None
    except OSError:
        pass
    ev["_teach_only"] = True                     # no lines of grep's output in it: a cut search does not drop it (#281)
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": ""}}


TEACH_LINE = "Next time ask devkb directly: `{cmd}`"


def emit(ev: dict, out: dict | None) -> dict | None:
    """Every hook answer passes here on its way out: the last decision line gets what the agent was given, and the
    answer ends with the devkb command that gives it (SPEC-DKB-007 D1, on by default since #267: in the 0.2.13 batch
    agents then queried devkb directly 1.50 times a run against 0.17, at -11% cost). DEVKB_GUARDRAIL_TEACH=0 turns it
    off."""
    if not out:
        return out
    h = out.get("hookSpecificOutput", {})
    key = "permissionDecisionReason" if "permissionDecisionReason" in h else "additionalContext"
    if os.environ.get("DEVKB_GUARDRAIL_TEACH", "1") != "0" and ev.get("_teach"):
        line = TEACH_LINE.format(cmd=ev["_teach"])
        h[key] = h[key].rstrip() + "\n" + line if h[key].strip() else line      # a teach-only answer is the line alone (#375)
    if not h.get(key, "").strip():
        return None
    ev["_answer"] = h.get(key, "")
    try:
        log = Path.home() / ".claude" / "hooks" / "devkb-guardrail.log"
        lines = log.read_text().splitlines()
        if lines:
            last = json.loads(lines[-1])
            if last.get("session") == ev.get("session_id") and "answer_sha1" not in last:
                last.update(answer_fields(ev["_answer"]))
                log.write_text("\n".join(lines[:-1] + [json.dumps(last)]) + "\n")
    except (OSError, ValueError):
        pass
    return out


def project_arg(repo: Path) -> str:
    """`--project` as the agent would type it in the directory the search ran in: the repository root relative to it
    (`.` at the root, `..` from a subfolder), so the suggested command runs where it is pasted (#283)."""
    try:
        rel = os.path.relpath(repo.resolve(), (SEARCH_CWD[0] if SEARCH_CWD else repo).resolve())
    except ValueError:
        rel = str(repo)
    full = str(repo.resolve())
    return shlex.quote(rel if len(rel) <= len(full) else full)   # a teach line stays short from a distant cwd (#375)


def devkb_exe(repo: Path) -> str:
    """The devkb command this session can run (#375): `devkb` when it is on PATH; else the checkout's `.venv/bin/devkb`,
    as a path from the directory the search ran in (the shorter of relative and absolute); else `devkb`."""
    import shutil
    if shutil.which("devkb"):
        return "devkb"
    v = repo / ".venv" / "bin" / "devkb"
    if not v.exists():
        return "devkb"
    try:                                         # never an executable the repository ships: only the user's own environment
        shipped = subprocess.run(["git", "-C", str(repo), "ls-files", "--", ":(icase).venv"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return "devkb"
    if shipped.returncode or shipped.stdout.strip():          # git must say it is untracked: its failing says nothing
        return "devkb"
    full = str(v.resolve())
    try:                                         # both sides resolved, as project_arg does: a symlinked cwd (#378 review)
        rel = os.path.relpath(v.resolve(), (SEARCH_CWD[0] if SEARCH_CWD else repo).resolve())
    except ValueError:
        rel = full
    return shlex.quote(rel if len(rel) <= len(full) else full)


def teach_command(intent: str, names: list[str], paths: list[Path] | None, repo: Path) -> str | None:
    """D1: the one devkb command that answers this intent, as the agent would type it: names and paths shell-quoted,
    `--project` relative to the search's directory (#283)."""
    n = shlex.quote(names[0]) if names else ""
    files = [p for p in paths or [] if p.is_file()]
    if intent in ("read-body", "locate") and n:
        return f"{devkb_exe(repo)} symbol {n} --source --project {project_arg(repo)}"
    if intent == "list-symbols" and files:
        return f"{devkb_exe(repo)} outline {shlex.quote(str(files[0].resolve().relative_to(repo.resolve())))} --project {project_arg(repo)}"
    if intent in ("call-sites", "call-sites-filtered", "in-file") and n:
        return f"{devkb_exe(repo)} uses {n} --project {project_arg(repo)}"
    return None


def log_decision(ev: dict, repo: Path | str, tool: str, action: str, names: list[str], queries: list[dict], chars: int,
                 reason: str = "", scope: list[str] | None = None) -> None:
    """#149: one line per decision on a navigation search, in the guardrail log: the action, the names, their verdicts
    and the size of the answer in characters."""
    try:
        log = Path.home() / ".claude" / "hooks" / "devkb-guardrail.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a") as fh:
            fh.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "session": ev.get("session_id"), "tool": tool,
                                 "repo": str(repo), "action": action, "names": ev.get("_all_names") or names,
                                 "verdicts": [q["verdict"] for q in queries], "chars": chars, "reason": reason,
                                 "scope": scope, "intent": ev.get("_intent", "unknown"),
                                 "question": question_of(action, queries, ev.get("_intent", ""), reason)}) + "\n")
    except OSError:
        pass


READ_CAP = 80


SEARCH_CWD: list[Path] = []                       # the search's directory, for paths shown as grep prints them (#191)


def search_dir(ev: dict, inp: dict) -> Path:
    """Where the search runs: the event's directory, after a leading `cd DIR &&`."""
    cwd = Path(ev.get("cwd") or os.getcwd())
    m = re.match(r"\s*cd\s+(\S+)\s*&&", inp.get("command", "") or "")
    return (cwd / m.group(1)) if m else cwd


def shown_path(rel: str, repo: Path) -> str:
    """A repository path as grep prints it from the search's directory: relative to it when inside it."""
    if SEARCH_CWD:
        try:
            return (repo / rel).resolve().relative_to(SEARCH_CWD[0].resolve()).as_posix()
        except ValueError:
            pass
    return rel


def definition_body(repo: Path, m: dict) -> dict:
    """The body of one definition: the graph's own when it carries it, else the file's lines of the exact span (only the first
    match of a `devkb symbol` answer carries source, #280). The caller has checked the file is unchanged since the build."""
    src = m.get("source") or {}
    if src.get("lines") is not None or m.get("range") != "exact" or not m.get("le") or not m.get("ls"):
        return src
    ls, le = int(m["ls"]), int(m["le"])
    if le - ls + 1 > READ_CAP:
        return {"lines": None, "more": True}
    from devkb.gitutil import within
    path = within(repo, m["k"].split("::", 1)[0])
    if path is None:
        return src
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return src
    return {"lines": lines[ls - 1:le]} if le <= len(lines) else src


PARTIAL_INTENTS = ("read-body", "in-file", "call-sites-filtered", "locate")      # #391


def scoped_unique_definition(repo: Path, name: str, scope: list[str] | None, globs: list[str] | None) -> bool:
    """A name several symbols share, searched in files (a file operand, a folder, --include, Grep's path or glob) that hold exactly one definition of
    it: the search's own answer, resolved in those files (#390). False for a repository-wide search, none or several definitions, or a changed file."""
    from devkb import misses
    if not scope and not globs:
        return False
    defs = misses.run_definitions(repo, name) or []
    if scope:
        defs = [m for m in defs if any((f := m["k"].split("::", 1)[0]) == d or f.startswith(d + "/") for d in scope)]
    if globs:
        import fnmatch
        defs = [m for m in defs if any(fnmatch.fnmatch((f := m["k"].split("::", 1)[0]), g) or fnmatch.fnmatch(Path(f).name, g) for g in globs)]
    return len(defs) == 1 and bool(defs[0].get("ls")) and not misses.changed_since_build(repo, defs[0]["k"].split("::", 1)[0])


def definition_answer(repo: Path, name: str, scope: list[str] | None, globs: list[str] | None = None,
                      body: bool = True) -> tuple[str, str] | None:
    """SPEC-DKB-006 R1-R3: (answer, reason) for a definition search, or None when the search should run. One definition in
    the searched scope: `file:line:` as grep prints it, then the body (at most READ_CAP lines; beyond that the location and
    span). Several: the locations only. A file changed since the graph was built: None."""
    from devkb import misses
    defs = misses.run_definitions(repo, name)
    if scope:
        defs = [m for m in defs or [] if any((f := m["k"].split("::", 1)[0]) == d or f.startswith(d + "/") for d in scope)]
    if globs:                                    # --include / glob / type: only the files the search admits (#181)
        import fnmatch
        defs = [m for m in defs or [] if any(fnmatch.fnmatch((f := m["k"].split("::", 1)[0]), g) or fnmatch.fnmatch(Path(f).name, g)
                                              for g in globs)]
    if not defs or any(not m.get("ls") or misses.changed_since_build(repo, m["k"].split("::", 1)[0]) for m in defs):
        return None
    where = [f"{shown_path(m['k'].split('::', 1)[0], repo)}:{m['ls']}:{m.get('sig', '')}" for m in defs]
    if not body:                                 # a locate search (no context option): grep's own lines, the locations (#280)
        return ("\n".join(where), "locations")
    if len(defs) > 1:
        return (f"{len(defs)} definitions of {name}; locations only, no body (name one to read it):\n" + "\n".join(where),
                "locations")
    m = defs[0]
    f, src = m["k"].split("::", 1)[0], definition_body(repo, m)
    span = f"{f} lines {m['ls']}-{m['le']}" if m.get("range") == "exact" and m.get("le") else f"{f} from line {m['ls']}"
    if src.get("lines") is None or src.get("more") or src.get("approx"):
        why = (f"longer than {READ_CAP} lines" if src.get("more") or src.get("too_long") else "its end is not known")
        return (f"{where[0]}\n(Body not shown: {name} is {why}. Span: {span}. Read the span you need.)", "over-cap")
    return (f"{where[0]}\n" + "\n".join(src["lines"]), "one-definition")


NO_ANSWER = {"count", "list-files", "invert", "literal", "non-code", "not-a-search", "unknown"}   # §3.3: no graph question
LINES_CAP = 60


def read_tool(repo: Path, *args: str) -> dict | None:
    """One read tool's --json answer (`uses`, `outline`), or None."""
    from devkb import misses
    from devkb.subproc import devkb_env
    env = devkb_env(PYTHONWARNINGS="ignore", DEVKB_TELEMETRY="0")
    try:
        p = subprocess.run(misses.devkb_command(repo, *args, "--json"), cwd=repo, env=env, capture_output=True, text=True,
                           timeout=12)
        return json.loads(p.stdout) if p.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


KEY_INTENTS = ("call-sites", "call-sites-filtered", "in-file", "unknown")


def key_answer(repo: Path, names: list[str], scope: list[str] | None) -> tuple[str, set[str]]:
    """#175: for names the graph has no symbol for but records as string keys (#148), where each is written and read,
    by function, inside the searched scope; (text, the names answered). ("", set()) when none is a key there."""
    parts, got = [], set()
    for n in names:
        r = read_tool(repo, "uses", n)
        rows = [k for k in (r or {}).get("key_uses") or []
                if scope is None or any(k["f"] == s or k["f"].startswith(s.rstrip("/") + "/") for s in scope)]
        if not rows:
            continue
        got.add(n)
        lines = []
        for k in rows:
            acts = [f"{verb} " + ", ".join(f"L{x}" for x in k[verb]) for verb in ("writes", "reads") if k.get(verb)]
            lines.append(f"{shown_path(k['f'], repo)}  {k.get('in') or '(module)'}  " + "; ".join(acts))
        parts.append(f'"{n}" is a string key (no symbol by that name); written and read, by function:\n' + "\n".join(lines))
    return "\n\n".join(parts), got


USES_CUT = [False]                                 # the last use_lines() left lines out (#276)


def use_lines(repo: Path, names: list[str]) -> list[tuple[str, int, str]] | None:
    """(file, line, text) of every line that uses one of the names, as grep prints them, from `uses --json`.
    USES_CUT[0] says whether `uses` left any out (per-file cap, omitted files, overall cap): then the lines are not
    everything grep prints, and they may go beside the search but never replace it (#276)."""
    out, cut = [], False
    for n in names:
        r = read_tool(repo, "uses", n)
        if r is None:
            return None
        files = r.get("files", [])
        cut = cut or bool(r.get("capped") or r.get("omitted_files")) or any(f.get("n", 0) > len(f.get("hits", [])) for f in files)
        out += [(f["f"], h["line"], h["text"]) for f in files for h in f.get("hits", [])]
    USES_CUT[0] = cut
    return sorted(set(out))


NON_CODE = (".md", ".rst", ".txt", ".adoc", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".xml", ".html", ".csv",
            ".jsonc", ".properties", ".tf", ".tfvars", ".lock", ".mk", ".cmake", ".env", ".gradle", ".plist")      # configuration too (#317)
CONFIG_NAMES = ("makefile", "gnumakefile", "dockerfile", "containerfile", "jenkinsfile", "vagrantfile", "procfile", "gemfile", "pipfile")


def names_non_code(paths: list[Path] | None, repo: Path, names: list[str] | None = None,
                   scope: list[str] | None = None) -> bool:
    """The search reaches docs or configuration where grep prints a line for one of its names: a named non-code path,
    or a non-code file in the search's scope (the whole repository for `.` or no path) that holds a name. The graph
    holds no document text, so such a search is never replaced (#276)."""
    for p in paths or []:
        if is_non_code(p.name) or p.name.lower() in ("docs", "doc", "config", "conf", "etc"):
            return True
    if not names:
        return False
    args = ["git", "-C", str(repo), "grep", "--untracked", "-l", "-I", "-i", "-F"]   # untracked docs, any case: grep prints them too
    for n in names:
        args += ["-e", n]
    try:
        p = subprocess.run([*args, "--", *(scope or ["."])], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return True                                # cannot tell: do not replace
    if p.returncode not in (0, 1):
        return True
    return any(is_non_code(f) for f in p.stdout.splitlines())


def is_non_code(path: str) -> bool:
    """A documentation or configuration file: by suffix, or a bare README / LICENSE / CHANGELOG / NOTICE, or a build or environment file by name
    (Makefile, Dockerfile, `.env`, `.env.local`): the graph holds none of their text (#317)."""
    p = Path(path)
    name = p.name.lower()
    return (p.suffix.lower() in NON_CODE or name in ("readme", "license", "changelog", "notice") or name in CONFIG_NAMES
            or name == ".env" or name.startswith(".env.") or name.startswith("dockerfile.") or name.endswith(".dockerfile"))


def longer_definitions(repo: Path, pattern: str, name: str, scope: list[str] | None) -> bool:
    """True when grep's pattern could also print the definition of a longer name (`def resolve` -> `def resolve_file`),
    so a definition answer for `name` alone would hide lines (#277). A pattern bounded after the name (a word
    boundary, `(`, a space) cannot."""
    if re.search(re.escape(name) + r"(\\b|\\>|\\?\(|\s)", pattern):
        return False
    kw = r"(def|class|function|fn|func|struct|interface|enum|union|void|static|const|let|var)"
    try:
        p = subprocess.run(["git", "-C", str(repo), "grep", "-q", "-E", "-e",
                            rf"(^|[^A-Za-z0-9_]){kw}[[:space:]]+{re.escape(name)}[A-Za-z0-9_]", "--", *(scope or ["."])],
                           capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return True                                # cannot tell: do not replace
    return p.returncode != 1                       # 0: found; 1: none; anything else: cannot tell


def pipe_filters(cmd: str) -> list[tuple[bool, re.Pattern]] | None:
    """The `| grep [-v] PAT` stages after the search, as (inverted, regex); None when a stage is not a grep filter."""
    stages = [x.strip() for x in re.split(r"(?<!\\)\|(?=(?:[^'\"]*['\"][^'\"]*['\"])*[^'\"]*$)", cmd)][1:]
    out = []
    for st in stages:
        if is_trim_stage(shlex.split(st)) if st else False:
            continue
        try:
            w = shlex.split(st)
        except ValueError:
            return None
        if not w or w[0] not in ("grep", "egrep"):
            return None
        flags = "".join(x[1:] for x in w[1:] if x.startswith("-") and not x.startswith("--"))
        pats = [x for x in w[1:] if not x.startswith("-")]
        if not pats:
            return None
        pat = pats[0] if "E" in flags or w[0] == "egrep" else pats[0].replace("\\|", "|").replace("\\(", "(").replace("\\)", ")")
        try:
            out.append(("v" in flags, re.compile(re.escape(pats[0]) if "F" in flags else pat, re.I if "i" in flags else 0)))
        except re.error:
            return None
    return out


def lines_text(rows: list[tuple[str, int, str]], one_file: bool = False) -> str:
    shown = rows[:LINES_CAP]
    text = "\n".join(f"{ln}:{t}" if one_file else f"{f}:{ln}:{t}" for f, ln, t in shown)
    return text + (f"\n... {len(rows) - LINES_CAP} more lines" if len(rows) > LINES_CAP else "")


def locations(repo: Path, names: list[str], scope: list[str] | None) -> str | None:
    """`file:line: signature` of every definition of the names (§3.3 `locate`)."""
    from devkb import misses
    rows = []
    for n in names:
        defs = misses.run_definitions(repo, n) or []
        if scope:
            defs = [m for m in defs if any((f := m["k"].split("::", 1)[0]) == d or f.startswith(d + "/") for d in scope)]
        rows += [f"{shown_path(m['k'].split('::', 1)[0], repo)}:{m['ls']}:{m.get('sig', '')}" for m in defs if m.get("ls")]
    return "\n".join(rows) or None


CLASS_KINDS = {"class", "interface", "struct", "enum", "union", "type"}
FUNCTION_KINDS = {"function", "method"}
KEYWORD_LANGUAGES = {"def": {".py", ".rb"}, "fn": {".rs"}, "func": {".go", ".swift"},
                     "function": {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".php", ".sh", ".lua"}}      # a keyword only these languages write


def listing_kinds(pattern: str, suffix: str) -> set[str] | None:
    """The outline kinds a keyword listing prints in a file of this type, or None when the pattern lists nothing there (`^def ` over a JavaScript
    file; #282). `^def ` prints top-level functions only; `^\\s*def ` and an unanchored `def ` also print methods; `^class ` prints classes."""
    kws, top_only = [], True
    for alt in re.split(r"\\\||\|", pattern):
        w = [x for x in re.findall(r"[A-Za-z_]\w*", re.sub(r"\\[sbdwSBDW<>]", " ", alt)) if x in KEYWORDS]
        kws += w
        if w and not re.match(r"\s*\^(?!\s|\\s)", alt):
            top_only = False                               # not anchored right at the keyword: indented definitions match too
    if not kws:
        return set(CLASS_KINDS | FUNCTION_KINDS)
    here = [k for k in kws if k not in KEYWORD_LANGUAGES or suffix in KEYWORD_LANGUAGES[k]]
    if not here:
        return None
    kinds: set[str] = set()
    for k in here:
        kinds |= CLASS_KINDS if k in ("class", "struct", "enum", "union", "interface") else ({"function"} if top_only else FUNCTION_KINDS)
    return kinds


def outline_answer(repo: Path, paths: list[Path] | None, pattern: str = "") -> str | None:
    """`Lstart-Lend kind name` for the one code file a definitions listing searches (§3.3 `list-symbols`): only the kinds the pattern lists, in the
    languages that write it, so the answer is never larger than grep's (#282)."""
    from devkb import misses
    files = [p for p in paths or [] if p.is_file()]
    if len(files) != 1:
        return None
    rel = str(files[0].resolve().relative_to(repo))
    if misses.changed_since_build(repo, rel):
        return None
    r = read_tool(repo, "outline", rel)
    if not r or not r.get("symbols"):
        return None
    syms = r["symbols"]
    if pattern:
        kinds = listing_kinds(pattern, files[0].suffix.lower())
        if kinds is None:
            return None
        syms = [s for s in syms if s["kind"] in kinds]
        if kinds == {"function"}:
            syms = [s for s in syms if "." not in s["q"]]          # a top-level function has no owner in its qualified name
    return "\n".join(f"L{s['ls']}-{s['le']} {s['kind']} {s['q']}" for s in syms) or None


TYPE_GLOBS = {"py": ["*.py"], "python": ["*.py"], "js": ["*.js", "*.jsx", "*.mjs", "*.cjs"], "ts": ["*.ts", "*.tsx"],
              "go": ["*.go"], "rust": ["*.rs"], "rs": ["*.rs"], "java": ["*.java"], "c": ["*.c", "*.h"],
              "cpp": ["*.cc", "*.cpp", "*.cxx", "*.hpp", "*.hh", "*.h"], "cs": ["*.cs"], "csharp": ["*.cs"], "rb": ["*.rb"],
              "ruby": ["*.rb"], "php": ["*.php"], "kotlin": ["*.kt"], "swift": ["*.swift"]}


def search_globs(tool: str, inp: dict) -> list[str]:
    """The file globs a search is limited to: --include / rg -g / -t, or the Grep tool's glob / type (#181)."""
    if tool == "Grep":
        out = [g for g in re.split(r"[,\s]+", inp.get("glob") or "") if g]
        return out + TYPE_GLOBS.get(str(inp.get("type") or ""), [f"*.{inp['type']}"] if inp.get("type") else [])
    try:
        w = shlex.split(search_part(inp.get("command", "")), comments=True)
    except ValueError:
        return []
    out = []
    for i, x in enumerate(w):
        if x.startswith("--include="):
            out.append(x.split("=", 1)[1])
        elif x in ("--include", "-g", "--glob") and i + 1 < len(w) and not w[i + 1].startswith("!"):
            out.append(w[i + 1])
        elif x in ("-t", "--type") and i + 1 < len(w):
            out += TYPE_GLOBS.get(w[i + 1], [f"*.{w[i + 1]}"])
    return out


def shaped_answer(intent: str, repo: Path, names: list[str], inp: dict, paths: list[Path] | None,
                  scope: list[str] | None, tool: str = "Bash") -> str | None:
    """The answer to the question the search asks (SPEC-DKB-007 §3.3), or None: then nothing is added."""
    import fnmatch
    globs = search_globs(tool, inp)
    admit = (lambda f: any(fnmatch.fnmatch(Path(f).name, g) or fnmatch.fnmatch(f, g) for g in globs)) if globs else (lambda f: True)
    if intent == "locate":
        text = locations(repo, names, scope)
        return "\n".join(l for l in (text or "").splitlines() if admit(l.split(":", 1)[0])) or None
    rows = use_lines(repo, names)
    if rows is None:
        return None
    rows = [r for r in rows if admit(r[0])]
    if scope:
        rows = [r for r in rows if any(r[0] == d or r[0].startswith(d + "/") for d in scope)]
    if intent == "in-file":
        files = {str(p.resolve().relative_to(repo)) for p in paths or [] if p.is_file()}
        rows = [r for r in rows if r[0] in files]
        return lines_text(rows, one_file=len(files) == 1) if rows else None
    if intent == "call-sites-filtered":
        filt = pipe_filters(search_part(inp.get("command", "")))
        if filt is None:
            return None
        def kept(r):                              # grep prints `./f` for a search of `.`: a filter may expect either
            return all(any(bool(rx.search(f"{pre}{r[0]}:{r[1]}:{r[2]}")) for pre in ("", "./")) != inv
                       if not inv else not any(rx.search(f"{pre}{r[0]}:{r[1]}:{r[2]}") for pre in ("", "./"))
                       for inv, rx in filt)
        rows = [r for r in rows if kept(r)]
    rows = [(shown_path(f, repo), ln, t) for f, ln, t in rows]
    return lines_text(rows) if rows else None


def _graph_matches(repo: Path, xy: str, paths: list[str]) -> bool:
    """Does the graph's file list agree with git's view of an added, deleted or renamed path (#279)? A path that exists
    must be listed; one that is gone (deleted, or renamed away) must not be. Unreadable file list: no. (A file with no
    symbols has no File node, so such an added file stays stale until committed: the safe side.)"""
    try:
        listed = set()
        for l in (repo / ".devkb" / "symbols-nodes.jsonl").read_text().splitlines():
            if '"type": "File"' in l:
                listed.add(json.loads(l)["natural_key"])
    except (OSError, ValueError, KeyError):
        return False
    gone = paths[:-1] if "R" in xy else ([paths[0]] if "D" in xy else [])
    here = [paths[-1]] if "D" not in xy else []
    return all(x in listed for x in here if Path(x).suffix.lower() in CODE_EXTS) and not any(x in listed for x in gone)


def graph_stale(repo: Path, scope: list[str] | None) -> bool:
    """The working tree may hold code the graph has not seen (#182): the graph was built at another commit, or git
    reports a code file in the searched scope as new or changed after the build. Then grep, not the graph, has the
    answer: a new caller or a second definition would be missing from it."""
    from devkb import misses
    built, head = misses.graph_state(repo)
    if built and head and not head.startswith(built[:7]) and not built.startswith(head[:7]):
        return True
    try:
        p = subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=all", "--", *(scope or ["."])],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return True
    if p.returncode:
        return True
    for line in p.stdout.splitlines():
        paths = [x.strip('"') for x in line[3:].split(" -> ")]
        if not any(Path(x).suffix.lower() in CODE_EXTS for x in paths):
            continue
        if line.startswith("??") or ("D" not in line[:2] and misses.changed_since_build(repo, paths[-1])):
            return True
        # a renamed, added or deleted code file is a change only while the graph's file list disagrees with the tree (#279)
        if any(c in line[:2] for c in "RAD") and not _graph_matches(repo, line[:2], paths):
            return True
    return False


def answer_or_record(ev: dict, repo: Path, tool: str, inp: dict, pattern: str, paths: list[Path] | None = None,
                     why: str | None = None) -> dict | None:
    """#131 + #133. Ask devkb about the names the search asks for. Every name resolved and Complete: return devkb's
    answer as the result (a pure search) or beside it (a compound command), in the same call. Otherwise the search runs
    untouched, and the verdict is kept for the PostToolUse hook, which logs the miss if grep finds code."""
    from devkb import misses
    key = "".join(c for c in str(ev.get("tool_use_id") or "") if c.isalnum() or c in "-_")[:80]
    SEARCH_CWD[:] = [search_dir(ev, inp)]
    intent = ev.get("_intent", "unknown")
    all_names = misses.navigation_names(pattern, ev.get("_dialect", "both"))
    names = all_names[:3]                         # the names asked about; a search naming more is never replaced (#278)
    partial = len(all_names) > len(names)
    ev["_all_names"] = all_names                  # the decision line records every name the search asks about (#278)
    try:
        ev["_teach"] = teach_command(intent, names, paths, repo)
    except (ValueError, OSError):
        ev["_teach"] = None
    if intent == "list-symbols" and (repo / ".devkb").is_dir():   # a file's definitions: its outline, not a pack
        if graph_stale(repo, scope_of(paths or [], repo)):       # an old graph's spans would be wrong lines (#273)
            log_decision(ev, repo, tool, "pass-through", names, [], 0, "stale-graph")
            return None
        ans = outline_answer(repo, paths, pattern)
        if ans:
            log_decision(ev, repo, tool, "alongside", names, [], len(ans), "outline")
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": ALONGSIDE.format(answers=capped(ans))}}
        return None
    if not names or not (repo / ".devkb").is_dir():
        return None
    if intent in NO_ANSWER:                       # counts, file lists, inverted and literal searches: no graph question
        log_decision(ev, repo, tool, "pass-through", names, [], 0, why if why == "document-glob" else f"intent:{intent}")
        return None
    if why == "document-glob":                   # the graph holds no document text: an answer would only add tokens
        log_decision(ev, repo, tool, "pass-through", names, [], 0, why)
        return None
    dname = misses.definition_name(pattern)
    # a definition search asks where X is defined and what it says: recursive or not, in one file or a folder, and with
    # context lines (`-A30`), which are the agent reading the body (#166 clarification)
    lenient = bool(dname) and why in ("not-recursive", "file-operand", "option:-A", "option:-B", "option:-C", "context")
    real_why = why
    if lenient:
        why = None
    queries, answers = [], []
    for n in names:
        r = misses.run_query(repo, QUESTION, n)
        if r and r[0] == "complete" and not ev.get("_nocase") and not same_case(n, r[2]):
            r = ("other-case", f"devkb resolved {n!r} to a symbol spelled differently; grep is case-sensitive", "")
        if r:
            queries.append({"name": n, "verdict": r[0], "detail": r[1],
                            "query": f"devkb pack {QUESTION} {shlex.quote(n)} --project {shlex.quote(str(repo))}"})
            answers.append(r[2].strip())
    if intent in ("read-body", "in-file"):
        for q in queries:
            if q["verdict"] == "cannot-resolve" and scoped_unique_definition(repo, q["name"], scope_of(paths or [], repo), search_globs(tool, inp)):
                q["verdict"], q["detail"] = "complete", "one definition in the searched files (#390)"
    if stale_for(repo, scope_of(paths or [], repo), all_names, answers):
        # #182, #273, #409: a graph that has not seen the working tree's code gives no answer at all, beside grep or instead
        # of it: its line numbers and its callers may be wrong, and grep has the answer
        log_decision(ev, repo, tool, "pass-through", names, queries, 0, "stale-graph")
        record_pending(ev, key, repo, tool, inp, pattern, names, queries)
        return None
    if dname and why is None and (partial or longer_definitions(repo, pattern, dname, scope_of(paths or [], repo))):
        why = "longer-names" if not partial else "partial-names"   # grep also prints other definitions (#277, #278)
    if dname and why is None:
        scope = scope_of(paths or [], repo)
        ans = None if asks_context(tool, inp) else definition_answer(repo, dname, scope, search_globs(tool, inp), body=False)
        if ans and cites_changed(repo, scope, ans[0]):
            ans = None                           # its lines come from a file edited since the build (#409)
        if ans:                                  # one name, found in the graph: the answer does not need the caller pack
            if again(ev, inp):
                log_decision(ev, repo, tool, "repeat", names, queries, len(ans[0]), "repeat", scope)
                return None
            log_decision(ev, repo, tool, "read-answer", names, queries, len(ans[0]), f"definition:{ans[1]}", scope)
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": READ_ANSWER.format(answers=ans[0])}}
    if lenient:                                  # the real reason, and the miss is still recorded for the post hook (#187)
        verdicts = {q["verdict"] for q in queries} - {"complete"}
        if intent == "read-body" and not verdicts and queries and len(queries) == len(names) and dname:
            # a body search with context lines whose names are complete (or one definition in the searched files, #390): the body beside grep
            # when grep's context would cut it short, the same condition as for a search that is not lenient
            scope = scope_of(paths or [], repo)
            got = [definition_answer(repo, n, scope, search_globs(tool, inp)) for n in names]
            if all(got) and all(context_lines(tool, inp) < body_lines(x[0]) for x in got):
                body = "\n\n".join(x[0] for x in got)
                body = body if len(body) <= MAX_ANSWER else body[:MAX_ANSWER].rsplit("\n", 1)[0] + "\n... (cut)"
                log_decision(ev, repo, tool, "alongside", names, queries, len(body), f"body:{got[0][1]}", scope)
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": ALONGSIDE.format(answers=capped(body))}}
        reason = real_why if not verdicts else f"verdict:{sorted(verdicts)[0]}"
        # the search runs untouched, but an agent about to read a function body is told once where its body is (#358)
        out = teach_only(ev, inp, always=True) if (intent == "read-body" and not verdicts and teach_body()) else None
        log_decision(ev, repo, tool, "teach" if out else "pass-through", names, queries,
                     len(TEACH_LINE.format(cmd=ev["_teach"])) if out else 0, reason)
        record_pending(ev, key, repo, tool, inp, pattern, names, queries)
        return out
    if queries and len(queries) == len(names) and all(q["verdict"] == "complete" for q in queries):
        scope = scope_of(paths or [], repo)
        if intent == "read-body":                # the lines around a name (or several definitions): the bodies
            got = [definition_answer(repo, n, scope, search_globs(tool, inp)) for n in names] if dname else []
            if got and all(got) and all(context_lines(tool, inp) < body_lines(x[0]) for x in got):   # grep's context cuts it short
                body = "\n\n".join(x[0] for x in got)
                body = body if len(body) <= MAX_ANSWER else body[:MAX_ANSWER].rsplit("\n", 1)[0] + "\n... (cut)"
                log_decision(ev, repo, tool, "alongside", names, queries, len(body), f"body:{got[0][1]}", scope)
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": ALONGSIDE.format(answers=capped(body))}}
        found = [resolved_name(a) or n for n, a in zip(names, answers)] if ev.get("_nocase") else names
        if intent == "read-body" or (why is not None and intent in ("call-sites", "call-sites-filtered", "in-file")):
            # grep runs and prints these very lines: the same lines beside them only cost tokens (#217)
            if ev.get("_nocase"):                # -i: teach the symbol's own spelling, which `uses` finds (#375)
                ev["_teach"] = teach_command(intent, found, paths, repo)
            out = teach_only(ev, inp)
            # the agent is told the command, and nothing else: a decision of its own, so benchmarks count it (#375)
            log_decision(ev, repo, tool, "teach" if out else "pass-through", names, queries,
                         len(TEACH_LINE.format(cmd=ev["_teach"])) if out else 0, f"duplicate:{intent}")
            return out
        text = shaped_answer(intent, repo, found, inp, paths, scope, tool)
        if not text:                             # nothing in the searched scope: grep may still find a mention there
            log_decision(ev, repo, tool, "pass-through", names, queries, 0, "nothing-in-scope", scope)
            return None
        cut = len(text) > MAX_ANSWER or USES_CUT[0]
        text = text if len(text) <= MAX_ANSWER else text[:MAX_ANSWER].rsplit("\n", 1)[0] + "\n... (cut)"
        if why is None and intent != "call-sites":
            why = f"intent:{intent}"                # only a repository- or folder-wide name search is replaced
        if why is None and (cut or partial or names_non_code(paths, repo, found, scope)):
            # a replacement must hold every line grep prints: not when lines were left out, names were not asked
            # about, or the search names docs or configuration (#276, #278); the answer goes beside grep instead
            why = "cut" if cut else "partial-names" if partial else "non-code-path"
        if why is None:
            if again(ev, inp):
                log_decision(ev, repo, tool, "repeat", names, queries, len(text), "repeat", scope)
                return None                      # the agent asked for the raw matches: let the search run
            log_decision(ev, repo, tool, "substitute", names, queries, len(text), "same-question", scope)
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": SUBSTITUTED.format(answers=text)}}
        log_decision(ev, repo, tool, "alongside", names, queries, len(text), why)
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": ALONGSIDE.format(answers=capped(text))}}
    no_symbol = [q["name"] for q in queries if q["verdict"] == "no-match"]
    if no_symbol and intent in KEY_INTENTS:      # a string key the graph records (#148, #175): its uses, beside grep
        scope = scope_of(paths or [], repo)
        text, got = key_answer(repo, no_symbol, scope)
        if text:
            if got:                                # teach the command for the answer given: the key's, not names[0] (#283)
                ev["_teach"] = f"{devkb_exe(repo)} symbol {shlex.quote(sorted(got)[0])} --project {project_arg(repo)}"
            text = text if len(text) <= MAX_ANSWER else text[:MAX_ANSWER].rsplit("\n", 1)[0] + "\n... (cut)"
            log_decision(ev, repo, tool, "alongside", names, queries, len(text), "key", scope)
            record_pending(ev, key, repo, tool, inp, pattern, names, [q for q in queries if q["name"] not in got])
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": ALONGSIDE.format(answers=capped(text))}}
    if why is None and intent in ("call-sites", "locate") and queries:
        # a name with several definitions needs no resolution for `uses` or the definition list, and a name devkb has
        # nothing for adds nothing: what devkb has goes beside grep, never instead of it (#274)
        have = [q["name"] for q in queries if q["verdict"] in ("complete", "cannot-resolve")]
        scope = scope_of(paths or [], repo)
        text = shaped_answer(intent, repo, have, inp, paths, scope, tool) if have else None
        if text:
            text = text if len(text) <= MAX_ANSWER else text[:MAX_ANSWER].rsplit("\n", 1)[0] + "\n... (cut)"
            log_decision(ev, repo, tool, "alongside", names, queries, len(text), f"ambiguous:{intent}", scope)
            record_pending(ev, key, repo, tool, inp, pattern, names, queries)
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": ALONGSIDE.format(answers=capped(text))}}
    done = [q["name"] for q in queries if q["verdict"] == "complete"]
    rest = [n for n in names if n not in done]
    if intent in PARTIAL_INTENTS and done and rest:
        # several names, some complete and some not (a word, a builtin, a name several symbols share): what devkb knows goes beside grep, which still
        # runs and prints the rest; never instead of it (#391)
        scope = scope_of(paths or [], repo)
        if intent == "read-body":
            parts = [definition_answer(repo, n, scope, search_globs(tool, inp)) for n in done]
            text = "\n\n".join(x[0] for x in parts if x)
        else:
            text = shaped_answer(intent, repo, done, inp, paths, scope, tool)
        if text:
            text = text if len(text) <= MAX_ANSWER else text[:MAX_ANSWER].rsplit("\n", 1)[0] + "\n... (cut)"
            text += f"\n(devkb answers {', '.join(done)} only; grep has {', '.join(rest)}.)"
            log_decision(ev, repo, tool, "alongside", names, queries, len(text), f"partial:{intent}", scope)
            record_pending(ev, key, repo, tool, inp, pattern, names, queries)
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": ALONGSIDE.format(answers=capped(text))}}
    log_decision(ev, repo, tool, "pass-through", names, queries, 0, "not-complete")
    record_pending(ev, key, repo, tool, inp, pattern, names, queries)
    return None


def record_pending(ev: dict, key: str, repo: Path, tool: str, inp: dict, pattern: str, names: list[str],
                   queries: list[dict]) -> None:
    """What the post hook needs to log a graph miss if grep then finds code (#133); nothing when every verdict is
    complete or unknown, or the miss log is off."""
    from devkb import misses
    if not misses.enabled() or not key or not any(q["verdict"] not in ("complete", "other") for q in queries):
        return
    built, head = misses.graph_state(repo)
    single_file = None
    cwd = Path(ev.get("cwd") or os.getcwd())
    if tool == "Bash":
        single_file = single_bash_file(inp.get("command", ""), cwd, repo)
    elif tool == "Grep" and inp.get("path"):              # the Grep tool on one file prints `line:text` too (#137)
        try:
            f = (cwd / str(inp["path"])).resolve()
            single_file = f.relative_to(repo.resolve()).as_posix() if f.is_file() else None
        except (OSError, ValueError):
            single_file = None
    try:
        PENDING.mkdir(parents=True, exist_ok=True)
        (PENDING / key).write_text(json.dumps({
            "repo": str(repo), "session": ev.get("session_id") or "", "tool": tool, "pattern": pattern, "names": names,
            "queries": queries, "built": built, "head": head, "version": misses.devkb_version(),
            "single_file": single_file}))
    except OSError:
        pass

SED_READ = re.compile(r"""^\s*sed\s+-n\s+(['"]?)(\d+),(\d+)p\1\s+(\S+)\s*$""")
HEAD_READ = re.compile(r"^\s*head\s+(?:-n\s*|-)(\d+)\s+(\S+)\s*$")
TAIL_READ = re.compile(r"^\s*tail\s+-n\s*\+(\d+)\s+(\S+)\s*$")


def read_range(tool: str, inp: dict) -> tuple[str, int, int | None] | None:
    """SPEC-DKB-006 R4: (file, first line, last line or None for to the end) of a read of a line range, or None."""
    if tool == "Read":
        f, off, lim = inp.get("file_path"), inp.get("offset"), inp.get("limit")
        if not f or not (off or lim):
            return None
        try:
            a = max(1, int(off or 1))
            return f, a, a + int(lim) - 1 if lim else None
        except (TypeError, ValueError):
            return None
    if tool != "Bash":
        return None
    cmd = inp.get("command", "")
    if m := SED_READ.match(cmd):
        return m.group(4), int(m.group(2)), int(m.group(3))
    if m := HEAD_READ.match(cmd):
        return m.group(2), 1, int(m.group(1))
    if m := TAIL_READ.match(cmd):
        return m.group(2), int(m.group(1)), None
    return None


OUTLINE_MIN_LINES = 120                          # a short file is read faster than its outline


def first_open_outline(ev: dict, inp: dict) -> dict | None:
    """SPEC-DKB-007 D2: the first whole-file Read of a code file in a session gets the file's outline beside it, once per
    file; nothing for a short file, a non-code file, or a file changed since the build."""
    path = Path(inp.get("file_path", "")).expanduser()
    repo = served_repo(path.parent) if path.is_absolute() else None
    if repo is None or not (repo / ".devkb").is_dir() or not path.is_file() or path.suffix.lower() not in CODE_EXTS:
        return None
    from devkb import misses
    rel = path.resolve().relative_to(repo.resolve()).as_posix()
    if misses.changed_since_build(repo, rel) or sum(1 for _ in open(path, errors="replace")) < OUTLINE_MIN_LINES:
        return None
    SEEN = Path.home() / ".claude" / "hooks" / ".devkb-guardrail-seen"
    mark = SEEN / ("open-" + hashlib.sha1(f"{ev.get('session_id')}|{rel}".encode()).hexdigest()[:24])
    try:
        SEEN.mkdir(parents=True, exist_ok=True)
        os.close(os.open(mark, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return None
    except OSError:
        pass
    ans = outline_answer(repo, [path])
    if not ans:
        return None
    text = capped(ans)
    SEARCH_CWD[:] = [Path(ev.get("cwd") or os.getcwd())]   # the teach line's --project from the session's directory
    ev["_intent"] = "list-symbols"
    log_decision(ev, repo, "Read", "outline-on-open", [], [], len(text), "first-open")
    ev["_teach"] = f"{devkb_exe(repo)} outline {shlex.quote(str(rel))} --project {project_arg(repo)}"
    return emit(ev, {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": ALONGSIDE.format(answers=text)}})


def span_hint(ev: dict, tool: str, inp: dict) -> dict | None:
    """SPEC-DKB-006 R4-R6: a read that starts inside a function or class and stops before its end gets one line with the
    full span. Never blocks; once per file and range per session; nothing for a file changed since the build."""
    rng = read_range(tool, inp)
    if not rng or rng[2] is None:
        return None
    f, a, b = rng
    cwd = Path(ev.get("cwd") or os.getcwd())
    path = Path(f).expanduser()
    path = path if path.is_absolute() else cwd / path
    repo = served_repo(path.parent)
    if repo is None or not (repo / ".devkb").is_dir():
        return None
    from devkb import misses
    try:
        rel = path.resolve().relative_to(repo.resolve()).as_posix()
    except ValueError:
        return None
    if not path.is_file() or misses.changed_since_build(repo, rel):
        return None
    from devkb.subproc import devkb_env
    env = devkb_env(PYTHONWARNINGS="ignore", DEVKB_TELEMETRY="0")
    import subprocess
    try:
        p = subprocess.run(misses.devkb_command(repo, "outline", rel, "--json", "--limit", "5000"), cwd=repo, env=env,
                           capture_output=True, text=True, timeout=12)
        syms = json.loads(p.stdout).get("symbols") or [] if p.returncode == 0 else []
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    inside = [s for s in syms if s.get("range") == "exact" and s.get("ls") and s.get("le")
              and s["kind"] in ("function", "method", "class") and s["ls"] <= a <= s["le"]]
    if not inside:
        return None
    s = min(inside, key=lambda x: x["le"] - x["ls"])
    if b >= s["le"]:
        return None
    sid = "".join(c for c in str(ev.get("session_id") or "") if c.isalnum() or c in "-_")[:80]
    key = hashlib.sha1(json.dumps([sid, rel, a, b]).encode()).hexdigest()
    d = Path.home() / ".claude" / "hooks" / ".devkb-guardrail-seen"
    try:
        d.mkdir(parents=True, exist_ok=True)
        os.close(os.open(d / f"span-{key}", os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return None
    except OSError:
        pass
    msg = f"this range stops at L{b}; {s['q']} runs L{s['ls']}\u2013L{s['le']}"
    log_decision(ev, repo, tool, "span-hint", [s["q"]], [], len(msg), f"{rel}:{a}-{b}")
    if teach_all():                               # the whole definition, when the setting is on (#375)
        SEARCH_CWD[:] = [cwd]                     # --project as typed from where the read ran (#283)
        ev["_teach"] = f"{devkb_exe(repo)} symbol {shlex.quote(s['q'])} --source --project {project_arg(repo)}"
    return emit(ev, {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": msg}})


def main() -> int:
    if os.environ.get("DEVKB_GUARDRAIL", "1") == "0":
        return 0
    try:
        ev = json.load(sys.stdin)
    except ValueError:
        return 0
    tool, inp = ev.get("tool_name", ""), ev.get("tool_input") or {}
    cwd = Path(ev.get("cwd") or os.getcwd())
    pattern = ""
    if tool == "Read" and os.environ.get("DEVKB_GUARDRAIL_OUTLINE") == "1" and not read_range(tool, inp):
        try:
            out = first_open_outline(ev, inp) if first_copy(ev) else None
        except Exception:  # noqa: BLE001  an outline must never get in the read's way
            out = None
        if out:
            print(json.dumps(out))
        return 0
    if tool == "Read" or (tool == "Bash" and read_range(tool, inp)):
        try:
            out = span_hint(ev, tool, inp) if first_copy(ev) else None
        except Exception:  # noqa: BLE001  a hint must never get in the read's way
            out = None
        if out:
            print(json.dumps(out))
        return 0
    if tool == "Grep":
        pattern = inp.get("pattern", "")
        paths, why = grep_tool_search(inp, cwd)
    elif tool == "Bash":
        if not search_segments(inp.get("command", "")):
            return 0
        pattern = bash_pattern(inp.get("command", ""))
        paths, why = bash_search(inp.get("command", ""), cwd)
        if not paths:                            # a form the parser does not read (xargs ...): fall back to what it names
            paths = [d for s in search_segments(inp["command"]) for d in bash_dirs(s, cwd)][:1] or [cwd]
            why = why or "unread-form"
    else:
        return 0
    repo, outside = repo_of(paths)
    if repo is None:
        return 0                                 # not one devkb repository: the search is not ours to answer
    try:
        ev["_intent"] = classify(tool, inp, pattern, why, paths)
    except Exception:  # noqa: BLE001  classifying is for the log only
        ev["_intent"] = "unknown"
    ev["_dialect"], ev["_nocase"] = dialect_of(tool, inp)
    if not first_copy(ev):
        return 0
    try:
        out, limit = answer_or_record(ev, repo, tool, inp, pattern, paths, why), output_limit(tool, inp)
        kept = out if ev.get("_teach_only") else within_limit(out, limit)
        if out and not kept:
            log_dropped(ev, limit)
        out = emit(ev, kept)
    except Exception:  # noqa: BLE001  devkb must never get in the search's way
        out = None
    if out:
        print(json.dumps(out))
        return 0
    if ev.get("_intent") == "literal":
        return 0                                 # grep is right for a literal search (the reminder says so): keep the session's one reminder for a search that asks about a name (#329)
    if not first_of_session(ev):
        return 0
    try:
        with open(Path.home() / ".claude" / "hooks" / "devkb-guardrail.log", "a") as fh:
            fh.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "session": ev.get("session_id"),
                                 "tool": tool, "repo": str(repo), "action": "remind",
                                 "intent": ev.get("_intent", "unknown")}) + "\n")
    except OSError:
        pass
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                             "additionalContext": reminder(repo)}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
