"""`devkb init`: integrate devkb into a repository, idempotently, and take it out again.

  devkb init [--project .] [--toolset lean] [--hooks] [--claude-hook [--prompt-hook context|router]] [--no-build] [--dry-run]
  devkb init --remove [--project .]

Writes managed blocks, never whole files, so the repository's own content is untouched and re-running only refreshes
the block:

  AGENTS.md     when to use which devkb tool (read by Codex and most coding agents)
  CLAUDE.md     `@AGENTS.md`, so Claude Code reads the same instructions (one place to maintain)
  .mcp.json     the devkb MCP server, merged into any servers already declared
  .gitignore    .devkb/ (the graph is built locally, never committed)
  .claude/settings.json  with --claude-hook: a PreToolUse hook that gives Claude Code the file's pack at its first edit.
                No prompt hook unless asked: --prompt-hook context records the task's words so `symbol` breaks a tie by the task
                (pushes nothing), --prompt-hook router routes the prompt to the graph's answer. Neither showed a measurable gain
                in the benchmarks (docs/analysis/workflow-router-benchmark.md), so neither is on by default
  git hooks     with --hooks: rebuild the graph in the background after a commit, merge, rebase or checkout

Why instructions and not only a server: in the study, agents left to choose used the graph in 88% of runs that
followed a call chain and in none of the requirement, solution or review runs. The savings were measured with these
instructions in place.
"""
from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from devkb.gitutil import refuse_unsafe_links
from devkb.project_context import refuse_unsafe_repository
from devkb.subproc import devkb_argv

BEGIN, END = "<!-- devkb:begin (managed by `devkb init`; edit outside this block) -->", "<!-- devkb:end -->"
HASH_BEGIN, HASH_END = "# devkb:begin (managed by `devkb init`)", "# devkb:end"
HOOKS = ("post-commit", "post-merge", "post-checkout", "post-rewrite")  # post-rewrite: pull --rebase, rebase, amend (#158)

AGENTS_BLOCK = """## devkb: ask the graph before you read or change code

This repository has a graph of its code in `.devkb/`: calls, tests, raised errors, commits, configuration. One call
returns what would take a dozen searches and file reads, and every item carries the line of code that proves it. The
graph does not hold *how the code is written*: to copy a pattern or learn a style, read the file.

**Choose by what you are about to do.** Every row gives the shell command; where the devkb MCP server is configured
(`.mcp.json`), the tool named in brackets does the same.

**Instead of grep, to read code**: the graph holds every definition with its exact lines, so ask it rather than guess
`grep -A25`:
- `devkb symbol QUERY --source` (MCP: `symbol`): where a name is defined, with exact lines and the signature, and its
  body. A query can be a name, `Class.method`, `Class::method`, `path::name`, a glob `parse_*`, `re:regex`, a prefix
  or a few words; a typo is tolerated, and below the confidence floor it says there is no match and suggests names.
- `devkb outline PATH` (MCP: `outline`): a file's symbols in order with line ranges, and its imports: look before you read.
- `devkb uses NAME` (MCP: `uses`): where a name, constant, module or key appears, grouped by the symbol that
  contains each use. Text matches, not resolved references.
- `devkb docs QUERY` (MCP: `search_docs`): what the documentation says, with the heading of each hit.
A symbol in a language that stores no end line (TypeScript, JavaScript) is reported as "end unknown": read from its start.

| You are about to... | Run | You get |
|---|---|---|
| open a file to see what depends on it, or edit it | `devkb pack --project . file PATH` (MCP: `pack(kind="file", subject=PATH)`) | the functions other files call, the files that depend on it, the tests to run |
| change a function's behaviour or signature | `devkb pack --project . refactor NAME` (MCP: `pack(kind="change", subject=NAME, path=PATH)`); `NAME` may be `Class::method` | callers at any depth, tests among them |
| start from an error message or a failing request | `devkb pack --project . error "MESSAGE"` (MCP: `pack(kind="error", subject="MESSAGE")`) | what raises it, the handlers that reach it |
| find who calls a function | `devkb uses NAME` (with the devkb guardrail installed, a grep for it is answered from the graph when the answer is Complete) | the callers, grouped by function, with the line of each |
| learn how a pattern is written, to copy it | read the file | the graph does not store this |
| decide which tests to run | `devkb pack --project . file PATH`: its "tests to run" (MCP: `tests_to_run`, `tests_for`) | the tests, ranked |
| review a diff | `devkb pack --project . file PATH` for each changed file (MCP: `review_pack`) | outside callers and the tests that reach the change |
| find a setting or a service | `devkb uses KEY` (MCP: `config`) | where the key is declared and read |
| see where the graph could not answer | `devkb misses --project .` | searches that fell through to grep and found code, as ticket drafts to check and file |

`pack` accepts `Class::method`. When the graph has no answer for a name it does not stop: it gives the text matches
for it, grouped by function as `uses` does, and says so.

**How to work:**
1. Ask first, read second. Run the pack for a file before you read it to judge impact and before your first edit of it.
   Nothing does this for you unless you installed a hook with `devkb init --claude-hook`.
2. A pack marked **Complete** is the whole answer: do not search again to check it. If it is Incomplete, search only the
   files it names. If it says files changed since the graph was built, re-read those files.
3. After editing, run the tests the pack named first, then the full suite. If you edited many files, rebuild first:
   `devkb build --project .` (a few seconds on most repositories)."""


def _between(text: str, begin: str, end: str) -> re.Pattern:
    return re.compile(rf"\n?{re.escape(begin)}.*?{re.escape(end)}\n?", re.S)


def _set_block(text: str, body: str, begin: str = BEGIN, end: str = END) -> str:
    block = f"{begin}\n{body}\n{end}\n"
    rx = _between(text, begin, end)
    if rx.search(text):
        return rx.sub(lambda _m: "\n" + block if _m.group(0).startswith("\n") else block, text, count=1)
    sep = "" if not text else ("\n" if text.endswith("\n") else "\n\n")
    return text + sep + block


def _drop_block(text: str, begin: str = BEGIN, end: str = END) -> str:
    return _between(text, begin, end).sub("\n", text, count=1).strip("\n") + "\n" if begin in text else text


def _unpaired(text: str, begin: str, end: str) -> int | None:
    """The line of the first marker without its partner, or None. A BEGIN whose END was deleted by hand would make the
    block regex run on to the next END and take the user's text between them with it (#50)."""
    marks = sorted([(m.start(), begin) for m in re.finditer(re.escape(begin), text)]
                   + [(m.start(), end) for m in re.finditer(re.escape(end), text)])
    for i, (pos, kind) in enumerate(marks):
        partner = marks[i + 1][1] if i + 1 < len(marks) else None
        if (i % 2 == 0 and (kind != begin or partner != end)) or (i % 2 == 1 and kind != end):
            return text.count("\n", 0, pos) + 1
    return None


def _refuse_unpaired(root: Path, files: dict[str, tuple[str, str, str]]) -> None:
    """Fail closed before anything is written: a file whose managed markers do not pair up is not touched."""
    for rel, (text, begin, end) in files.items():
        line = _unpaired(text, begin, end)
        if line is not None:
            raise SystemExit(f"{root / rel}, line {line}: a devkb block marker has no partner, so devkb init "
                             f"changed nothing. Restore or delete the marker by hand, then run it again")


class Plan:
    def __init__(self, root: Path, dry_run: bool) -> None:
        self.root, self.dry_run, self.changes = root, dry_run, []

    def write(self, rel: str, text: str | None) -> None:
        path = self.root / rel
        old = _read(path, newline="") if path.exists() else None
        if text is not None and not text.strip():
            text = None
        eol = "\r\n" if old and "\r\n" in old.split("\n", 1)[0] + "\n" else "\n"  # the file's first line ending (#52)
        if text is not None:
            text = text.replace("\n", eol)
        if old == text:
            return
        self.changes.append(f"{'remove' if text is None else 'create' if old is None else 'update'} {rel}")
        if self.dry_run:
            return
        if text is None:
            path.unlink(missing_ok=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, newline="")


def _read(path: Path, newline: str | None = None) -> str:
    """The file's text, "" when absent; newline="" keeps its line endings as they are (Path.read_text has no newline
    argument before Python 3.13)."""
    if not path.exists():
        return ""
    with path.open(newline=newline) as f:
        return f.read()


def _mcp(root: Path, toolset: str | None) -> str | None:
    path = root / ".mcp.json"
    try:
        cfg = json.loads(path.read_text()) if path.exists() else {}
    except ValueError:
        raise SystemExit(f"{path} is not valid JSON; fix it or add the devkb server by hand")
    servers = cfg.setdefault("mcpServers", {})
    if toolset is None:
        servers.pop("devkb", None)
        if not servers:
            cfg.pop("mcpServers")
        return json.dumps(cfg, indent=2) + "\n" if cfg else None
    servers["devkb"] = {"command": "devkb", "args": ["mcp", "--project", ".", "--toolset", toolset]}
    return json.dumps(cfg, indent=2) + "\n"


HOOK_COMMAND = "devkb hook pre-edit"
PROMPT_COMMAND = "devkb hook prompt"         # the router: pushes the graph's answer for the prompt's SDLC stage (devkb/router.py)
CONTEXT_COMMAND = "devkb hook context"       # records the task's words only; pushes nothing (devkb/session_context.py)


def _settings(root: Path, install: bool, prompt_hook: str | None = None) -> str | None:
    """`.claude/settings.json` with devkb's hooks: PreToolUse gives the agent the file's pack at its first edit; UserPromptSubmit
    only when asked (`prompt_hook` "context": record the task's words; "router": route the prompt to the graph's answer). Other
    settings and hooks are kept, and removing devkb removes only these entries; installing one prompt hook replaces the other."""
    path = root / ".claude" / "settings.json"
    try:
        cfg = json.loads(path.read_text()) if path.exists() else {}
    except ValueError:
        raise SystemExit(f"{path} is not valid JSON; fix it or add the devkb hook by hand")
    mine = {"PreToolUse": (HOOK_COMMAND, {"matcher": "Edit|Write|MultiEdit|NotebookEdit|Bash"}, 30, (HOOK_COMMAND,)),
            "UserPromptSubmit": (PROMPT_COMMAND if prompt_hook == "router" else CONTEXT_COMMAND, {}, 20, (PROMPT_COMMAND, CONTEXT_COMMAND))}
    for event, (command, extra, timeout, owned) in mine.items():
        groups = cfg.setdefault("hooks", {}).setdefault(event, [])
        for g in groups:
            g["hooks"] = [h for h in g.get("hooks", []) if not any(o in h.get("command", "") for o in owned)]
        groups[:] = [g for g in groups if g.get("hooks")]
        if install and (event != "UserPromptSubmit" or prompt_hook):
            groups.append({**extra, "hooks": [{"type": "command", "command": command, "timeout": timeout}]})
        if not groups:
            cfg["hooks"].pop(event)
    if not cfg["hooks"]:
        cfg.pop("hooks")
    return json.dumps(cfg, indent=2) + "\n" if cfg else None


def _hooks_dir(root: Path) -> Path:
    out = subprocess.run(["git", "rev-parse", "--git-path", "hooks"], cwd=root, capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit(f"{root} is not a git repository")
    return (root / out.stdout.strip()).resolve()


def _hook(text: str, install: bool) -> str | None:
    """The block calls the devkb that ran `devkb init`, by absolute path, never whichever `devkb` is first on PATH (#158):
    this interpreter with this package's directory on PYTHONPATH, so in devkb's own checkout the graph is built with the
    code at HEAD. The build runs in the background, serialised and logged by `devkb build --hook` (devkb/buildlog.py)."""
    pkg_parent = Path(__file__).resolve().parent.parent
    body = (f"( R=\"$(git rev-parse --show-toplevel)\" && PYTHONPATH={shlex.quote(str(pkg_parent))} "
            f"{shlex.join(devkb_argv('build', '--hook', '--project'))} \"$R\" > /dev/null 2>&1 & )")
    if install:
        return _set_block(text or "#!/bin/sh\n", body, HASH_BEGIN, HASH_END)
    out = _drop_block(text, HASH_BEGIN, HASH_END)
    return None if out.strip() in ("", "#!/bin/sh") else out


def run(root: Path, toolset: str | None, hooks: bool, dry_run: bool, claude_hook: bool = False, prompt_hook: str | None = None) -> list[str]:
    """toolset None removes devkb. Returns the changes made (or planned, with dry_run)."""
    (refuse_unsafe_links if toolset is None else refuse_unsafe_repository)(root)      # removing stays possible where devkb will not work
    p = Plan(root, dry_run)
    install = toolset is not None
    agents, claude, ignore = _read(root / "AGENTS.md"), _read(root / "CLAUDE.md"), _read(root / ".gitignore")
    hdir = _hooks_dir(root)
    _refuse_unpaired(root, {"AGENTS.md": (agents, BEGIN, END), "CLAUDE.md": (claude, BEGIN, END),
                            ".gitignore": (ignore, HASH_BEGIN, HASH_END),
                            **{str(hdir / n): (_read(hdir / n), HASH_BEGIN, HASH_END) for n in HOOKS}})
    p.write("AGENTS.md", _set_block(agents, AGENTS_BLOCK) if install else _drop_block(agents))
    if (root / "CLAUDE.md").resolve() != (root / "AGENTS.md").resolve():  # one file under two names: block once (#51)
        p.write("CLAUDE.md", _set_block(claude, "@AGENTS.md") if install else _drop_block(claude))
    p.write(".gitignore", _set_block(ignore, ".devkb/", HASH_BEGIN, HASH_END) if install else _drop_block(ignore, HASH_BEGIN, HASH_END))
    p.write(".mcp.json", _mcp(root, toolset))
    if claude_hook or not install:
        p.write(".claude/settings.json", _settings(root, install, prompt_hook))
    for name in HOOKS:
        path = hdir / name
        if not install or hooks:
            before = len(p.changes)
            p.write(str(path), _hook(_read(path), install))  # an absolute path joins as itself (worktrees)
            if install and len(p.changes) > before and not dry_run:
                path.chmod(0o755)
    return p.changes


def server_command_problem() -> str | None:
    """Why agents could not start the `devkb` command that `.mcp.json` names, or None. Claude Code, Cursor and Codex
    start it from the user's normal PATH, so a devkb installed only inside a virtual environment never starts and the
    agent silently has no devkb tools (found dogfooding, 2026-11-15)."""
    import shutil  # noqa: PLC0415
    import sys  # noqa: PLC0415
    found = shutil.which("devkb")
    fix = 'install it as a tool so it is on your PATH everywhere: `uv tool install "devkb[mcp]"` (or `pipx install "devkb[mcp]"`)'
    if found is None:
        return f"the `devkb` command is not on your PATH, so agents cannot start the devkb server; {fix}"
    in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
    # The directory on PATH decides, not where the command's symlink leads: `uv tool install` and pipx put a shim on
    # PATH that resolves into the tool's own venv, which is where init then runs from (#73).
    if in_venv and Path(found).parent.resolve().is_relative_to(Path(sys.prefix).resolve()):
        return (f"`devkb` is only on the PATH of this virtual environment ({sys.prefix}); agents start it from your "
                f"normal PATH and will not find it; {fix}")
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="devkb init", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", default=".")
    ap.add_argument("--toolset", default="lean-pack", help="the MCP toolset agents get (lean-pack, lean, dev, core, workflow, all)")
    ap.add_argument("--hooks", action="store_true", help="rebuild the graph after commits, merges and checkouts")
    ap.add_argument("--claude-hook", action="store_true", help="give Claude Code the file's pack at its first Edit or Write (.claude/settings.json)")
    ap.add_argument("--prompt-hook", choices=("context", "router"), help="with --claude-hook: also a UserPromptSubmit hook; context records the task's words (pushes nothing), router routes the prompt to the graph's answer. Off by default: no measured gain. Running init --claude-hook again without it removes a prompt hook installed earlier")
    ap.add_argument("--no-build", action="store_true")
    ap.add_argument("--remove", action="store_true", help="take devkb out of the repository again")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    root = Path(a.project).resolve()
    changes = run(root, None if a.remove else a.toolset, a.hooks, a.dry_run, a.claude_hook, a.prompt_hook)
    print(("would " if a.dry_run else "") + ("\n".join(changes) if changes else "nothing to change"))
    problem = None if a.remove else server_command_problem()
    if problem:
        print(f"WARNING: {problem}", file=sys.stderr)
    if not (a.remove or a.no_build or a.dry_run):
        from devkb import cli  # noqa: PLC0415
        return cli.main(["build", "--project", str(root)])
    if not a.remove and not a.dry_run:
        print(f"next: devkb build --project {a.project}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
