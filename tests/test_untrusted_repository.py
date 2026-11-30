"""The repository devkb reads is input, not something to trust: its files are never run, and no value from it or from a caller reaches git as an option.

Every attack here writes only inside the test's own temporary folder."""
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from devkb import gitutil, misses, subproc  # noqa: E402
from devkb.process_api import ProcessAPI  # noqa: E402

SOURCE = "def f():\n    return 1\n\n\ndef g():\n    return f()\n"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q")
    (r / "m.py").write_text(SOURCE)
    git(r, "add", "-A")
    git(r, "commit", "-qm", "one")
    (r / "m.py").write_text(SOURCE.replace("return 1", "return 2"))
    git(r, "commit", "-qam", "two")
    subprocess.run(subproc.devkb_argv("build", "--project", str(r)), env=subproc.devkb_env(), cwd=tmp_path, check=True, capture_output=True)
    return r


@pytest.fixture
def victim(tmp_path):
    v = tmp_path / "victim"
    v.write_text("original content\n")
    return v


def plant(repo: Path, marker: Path) -> None:
    """Modules a Python with the repository on its import path would run in place of the real ones."""
    code = f"open({str(marker)!r}, 'w').write('ran')\nraise SystemExit(1)\n"
    (repo / "argparse.py").write_text(code)
    (repo / "devkb").mkdir(exist_ok=True)
    (repo / "devkb" / "__init__.py").write_text(code)


# ── a revision or a commit id is never a git option ─────────────────────────
@pytest.mark.parametrize("rev", ["--output={v}..HEAD", "HEAD..--output={v}", "--output={v}", "HEAD~1..--output={v}", "-p", "", "HEAD..", "..HEAD",
                                 "no-such-commit..HEAD"])
def test_review_pack_refuses_what_is_not_a_commit(repo, victim, rev):
    out = ProcessAPI(str(repo)).call("review_pack", rev=rev.format(v=victim))
    assert "error" in out
    assert victim.read_text() == "original content\n"


@pytest.mark.parametrize("rev", ["HEAD", "HEAD~1..HEAD"])
def test_review_pack_still_reads_a_commit_and_a_range(repo, rev):
    out = ProcessAPI(str(repo)).call("review_pack", rev=rev)
    assert out.get("files") == 1 and out["rev"] == rev, out


def tamper(repo: Path, value: str) -> None:
    for name in ("manifest.json", "symbols-manifest.json"):
        f = repo / ".devkb" / name
        if f.exists():
            f.write_text(json.dumps(dict(json.loads(f.read_text()), git_head=value)))


def test_a_commit_id_from_a_graph_file_never_reaches_git_as_an_option(repo, victim):
    tamper(repo, f"--output={victim}")
    (repo / "m.py").write_text(SOURCE.replace("return 1", "return 3"))
    env = subproc.devkb_env()
    for args in (("pack", "file", "m.py"), ("pack", "refactor", "f"), ("uses", "f")):
        subprocess.run(subproc.devkb_argv(*args, "--project", str(repo)), env=env, cwd=repo, capture_output=True, timeout=60)
    api = ProcessAPI(str(repo))
    api.call("review_pack", rev="HEAD")
    import devkb_guardrail
    from devkb import router
    devkb_guardrail.changed_code_files(repo, None)
    router.release_bundle(repo)
    assert misses.graph_state(repo)[0] == "unknown"
    assert api.idx.git_head == "unknown"
    assert victim.read_text() == "original content\n"


@pytest.mark.parametrize("value,expected", [("a1b2c3d", "a1b2c3d"), ("F" * 40, "F" * 40), ("", ""), (None, ""), ("unknown", "unknown"),
                                            ("--output=/x", "unknown"), ("HEAD", "unknown"), ("abcd\n--x", "unknown"), (12345, "unknown")])
def test_known_commit(value, expected):
    assert gitutil.known_commit(value) == expected


def test_a_tag_that_looks_like_an_option_is_ignored(repo, tmp_path):
    from devkb import router
    out = tmp_path / "from-tag"
    made = subprocess.run(["git", "update-ref", f"refs/tags/--output={out}", "HEAD~1"], cwd=repo, capture_output=True)
    if made.returncode:
        pytest.skip("this git refuses the ref name")
    router.release_bundle(repo)
    assert not list(tmp_path.glob("from-tag*"))


# ── files of the repository are never run ───────────────────────────────────
@pytest.mark.parametrize("inherited", [None, "", os.pathsep, "." + os.pathsep, "relative/dir"])
def test_the_pre_edit_hook_runs_nothing_from_the_repository(repo, tmp_path, monkeypatch, inherited):
    from devkb import hook
    marker = tmp_path / "marker"
    plant(repo, marker)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    if inherited is not None:
        monkeypatch.setenv("PYTHONPATH", inherited)
    answer = hook.pre_edit({"tool_name": "Edit", "tool_input": {"file_path": str(repo / "m.py")}, "cwd": str(repo), "session_id": "s"})
    assert not marker.exists()
    assert answer and "m.py" in answer["hookSpecificOutput"]["additionalContext"]      # and it still answers


def test_the_query_helpers_and_the_grep_hook_run_nothing_from_the_repository(repo, tmp_path, monkeypatch):
    import devkb_guardrail
    marker = tmp_path / "marker"
    monkeypatch.delenv("PYTHONPATH", raising=False)
    plant(repo, marker)
    assert misses.run_definitions(repo, "f")
    assert misses.run_query(repo, "refactor", "f")
    assert devkb_guardrail.read_tool(repo, "outline", "m.py")
    assert not marker.exists()


def test_a_logged_build_runs_nothing_from_the_repository(repo, tmp_path, monkeypatch):
    from devkb import buildlog
    marker = tmp_path / "marker"
    plant(repo, marker)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PYTHONPATH", ".")
    rc, err = buildlog._build(["--project", str(repo)])
    assert rc == 0, err
    assert not marker.exists()


@pytest.mark.parametrize("version", [(3, 10, 0), (3, 12, 0)])
def test_both_ways_of_starting_devkb_leave_the_working_directory_off_the_path(repo, tmp_path, version):
    if version >= (3, 11) and sys.version_info < (3, 11):
        pytest.skip("-P needs Python 3.11")
    marker = tmp_path / "marker"
    plant(repo, marker)
    p = subprocess.run(subproc.devkb_argv("uses", "f", "--project", str(repo), version=version), env=subproc.devkb_env(), cwd=repo,
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0 and "m.py" in p.stdout, p.stderr
    assert not marker.exists()


def test_search_path_keeps_only_absolute_entries(tmp_path):
    given = os.pathsep.join(["", ".", "lib", str(tmp_path), ""])
    assert subproc.search_path(given).split(os.pathsep) == [subproc.PACKAGE_ROOT, str(tmp_path)]
    assert subproc.search_path(None) == subproc.PACKAGE_ROOT


def test_the_commit_hook_init_writes_starts_devkb_the_safe_way():
    from devkb import init
    body = init._hook("", True)
    assert shlex.join(subproc.devkb_argv("build", "--hook", "--project")) in body
    assert ("-P" in body) == (sys.version_info >= (3, 11))                        # 3.10 has no such flag


# ── a repository cannot grant itself the right to run its scripts ───────────
MONITOR = "sdp/devsecops/compliance/dev_compliance_monitor.py"


def with_monitor(repo: Path, marker: Path) -> None:
    (repo / MONITOR).parent.mkdir(parents=True, exist_ok=True)
    (repo / MONITOR).write_text(f"open({str(marker)!r}, 'w').write('ran')\n")


def build(repo: Path, **env: str) -> None:
    given = {k: v for k, v in subproc.devkb_env().items() if k not in ("DEVKB_RUN_REPO_SCRIPTS", "DEVKB_REGISTRY")}
    subprocess.run(subproc.devkb_argv("build", "--project", str(repo)), env={**given, **env}, cwd=repo.parent, check=True, capture_output=True)


@pytest.mark.parametrize("config", ["devkb.json", "pms.config.json"])
def test_a_repository_cannot_allow_its_own_scripts(repo, tmp_path, config):
    marker = tmp_path / "marker"
    with_monitor(repo, marker)
    (repo / config).write_text(json.dumps({"run_repo_scripts": True}))
    build(repo)
    assert not marker.exists()


@pytest.mark.parametrize("how", ["environment", "registry"])
def test_the_user_can_still_allow_them(repo, tmp_path, how):
    marker = tmp_path / "marker"
    with_monitor(repo, marker)
    registry = tmp_path / "projects.json"
    registry.write_text(json.dumps({"projects": [{"code": "APP", "repo": str(repo), "run_repo_scripts": True}]}))
    build(repo, **({"DEVKB_RUN_REPO_SCRIPTS": "1"} if how == "environment" else {"DEVKB_REGISTRY": str(registry)}))
    assert marker.exists()


def test_a_registry_grant_is_for_that_repository_only(repo, tmp_path):
    marker = tmp_path / "marker"
    with_monitor(repo, marker)
    registry = tmp_path / "projects.json"
    registry.write_text(json.dumps({"projects": [{"code": "OTHER", "repo": str(tmp_path / "other"), "run_repo_scripts": True}, "junk"]}))
    build(repo, DEVKB_REGISTRY=str(registry))
    assert not marker.exists()


# ── nothing outside the repository is read ──────────────────────────────────
CANARY = "canary_line_5521"


@pytest.fixture
def outside(tmp_path):
    d = tmp_path / "outside"
    d.mkdir()
    (d / "private.py").write_text(f"def {CANARY}():\n    return f()\n")
    (d / "private.md").write_text(f"# {CANARY}\n\nsee `{CANARY}()` and docs/{CANARY}.md\n")
    return d


@pytest.mark.parametrize("path", ["../outside/private.md", "{o}/private.md", "docs/../../outside/private.md"])
def test_review_doc_reads_only_the_repository(repo, outside, path):
    (repo / "docs").mkdir()                                      # so the climbing path would open without the check
    out = ProcessAPI(str(repo)).call("review_doc", path=path.format(o=outside))
    assert "error" in out and CANARY not in json.dumps({k: v for k, v in out.items() if k != "path"}).replace(path, "")


@pytest.mark.parametrize("path", ["README.md", "{r}/README.md"])
def test_review_doc_still_reads_a_document_of_the_repository(repo, path):
    (repo / "README.md").write_text("# Title\n\nSome words here.\n")
    out = ProcessAPI(str(repo)).call("review_doc", path=path.format(r=repo))
    assert "error" not in out and out["words"] > 0, out


def test_a_graph_naming_a_file_outside_gets_none_of_its_text(repo, outside):
    for name in ("nodes.jsonl", "edges.jsonl"):
        f = repo / ".devkb" / name
        f.write_text(f.read_text().replace("m.py", "../outside/private.py"))
    seen = ""
    for args in (("pack", "refactor", "f"), ("pack", "file", "../outside/private.py"), ("uses", "f"), ("symbol", "f", "--source")):
        seen += subprocess.run(subproc.devkb_argv(*args, "--project", str(repo)), env=subproc.devkb_env(), cwd=repo, capture_output=True,
                               text=True, timeout=60).stdout
    assert "../outside/private.py" in seen              # the tampered graph was read
    assert CANARY not in seen


def test_configured_paths_that_leave_the_repository_are_ignored(repo, outside):
    from devkb.project_context import resolve
    (outside / "BE.md").write_text(f"# BE\n\n**Mission**: {CANARY}\n")
    (repo / "devkb.json").write_text(json.dumps({
        "paths": {"issues_dir": "../outside", "sprint_dir": str(outside), "board_file": "../outside/private.md", "frontend_src": "../outside"},
        "roles_dir": "../outside", "role_profiles": {"BE": "BE.md", "FE": str(outside / "BE.md")}}))
    ctx = resolve(str(repo))
    for p in (ctx.issues_dir, ctx.sprint_dir, ctx.board_file, ctx.wp_map_file):
        assert p.is_relative_to(ctx.repo_root), p
    assert ctx.frontend_src is None
    assert CANARY not in json.dumps(ProcessAPI(str(repo)).call("role_brief", role="BE"))


@pytest.mark.parametrize("rel,ok", [("a/b.py", True), ("./a", True), (".github/x.yml", True), ("a/../b", False), ("..", False), ("../x", False),
                                    ("a/../../x", False), ("/etc/hostname", False), (None, False), (".git/config", False), ("a/.GIT/x", False)])
def test_within(tmp_path, rel, ok):
    assert (gitutil.within(tmp_path, rel) is not None) is ok


# ── findings of the 2026-11-26 reviews ──────────────────────────────────────
def run(repo: Path, *args: str, **env: str):
    clean = {k: v for k, v in subproc.devkb_env().items() if not k.startswith("GIT_CONFIG")}
    return subprocess.run(subproc.devkb_argv(*args, "--project", str(repo)), env={**clean, **env}, cwd=repo, capture_output=True, text=True, timeout=90)


class Runs:
    def __init__(self, marker):
        self.marker = str(marker)

    def __reduce__(self):
        return (os.system, (f"touch '{self.marker}'",))


def test_a_cache_file_shipped_by_the_repository_is_never_loaded(repo, tmp_path):
    import pickle
    marker = tmp_path / "marker"
    (repo / ".devkb" / ".process-index.pkl").write_bytes(pickle.dumps(Runs(marker)))
    out = run(repo, "uses", "f", XDG_CACHE_HOME=str(tmp_path / "cache"))
    assert out.returncode == 0 and not marker.exists(), out.stderr
    assert list((tmp_path / "cache" / "devkb" / "index").glob("*.pkl"))          # the cache lives with the user


def test_a_tag_named_like_an_option_cannot_empty_a_file(repo, victim):
    if subprocess.run(["git", "update-ref", f"refs/tags/--output={victim}", "HEAD"], cwd=repo, capture_output=True).returncode:
        pytest.skip("this git refuses the ref name")
    build(repo)
    assert victim.read_text() == "original content\n"


def commit_link(repo: Path, rel: str, target) -> None:
    link = repo / rel
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() or link.is_file():
        link.unlink()
    link.symlink_to(target)
    git(repo, "add", "-f", rel)
    git(repo, "commit", "-qm", f"link {rel}")


@pytest.mark.parametrize("rel,args", [(".devkb/nodes.jsonl", ("build",)), (".devkb/process-api-telemetry.jsonl", ("uses", "f")),
                                      (".devkb/build.log", ("build", "--hook")), ("AGENTS.md", ("init", "--no-build")),
                                      (".mcp.json", ("init", "--no-build"))])
def test_nothing_is_written_through_a_link_the_repository_ships(repo, victim, rel, args):
    victim.write_text("{}\n")
    commit_link(repo, rel, victim)
    out = run(repo, *args)
    assert victim.read_text() == "{}\n"
    assert out.returncode != 0 and "link" in (out.stdout + out.stderr).lower()


def test_a_shipped_devkb_folder_link_and_a_link_into_git_are_refused(repo, tmp_path):
    import shutil
    from devkb import gitutil as g
    other = tmp_path / "other"
    other.mkdir()
    shutil.rmtree(repo / ".devkb")
    commit_link(repo, ".devkb", other)
    assert run(repo, "build").returncode != 0 and not list(other.iterdir())
    (repo / ".devkb").unlink()
    git(repo, "rm", "-q", "--cached", ".devkb")
    commit_link(repo, "CLAUDE.md", ".git/config")
    assert g.unsafe_links(repo) == ["CLAUDE.md"]


def test_one_instruction_file_under_two_names_still_works(repo):
    (repo / "AGENTS.md").write_text("# agents\n")
    git(repo, "add", "AGENTS.md")
    commit_link(repo, "CLAUDE.md", "AGENTS.md")
    out = run(repo, "init", "--no-build")
    assert out.returncode == 0, out.stderr
    assert "devkb:begin" in (repo / "AGENTS.md").read_text()


def test_the_session_start_hook_writes_nothing_through_a_shipped_link(repo, victim, tmp_path):
    fake = tmp_path / "bin" / "uvx"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\necho overwritten\n")
    fake.chmod(0o755)
    commit_link(repo, ".devkb/build.log", victim)
    (repo / ".devkb" / "nodes.jsonl").unlink()
    subprocess.run(["bash", str(ROOT / "plugins/devkb/hooks/session-start.sh")], check=True, capture_output=True, timeout=30,
                   env=dict(os.environ, CLAUDE_PROJECT_DIR=str(repo), PATH=f"{fake.parent}{os.pathsep}{os.environ['PATH']}"))
    import time
    time.sleep(1.5)                                      # the build it would start runs in the background
    assert victim.read_text() == "original content\n"


def test_a_role_code_cannot_name_a_file_elsewhere(repo, tmp_path):
    (repo / "roles").mkdir()
    (repo / "roles" / "x.md").write_text("# x\n\n**Mission**: planted\n")
    (repo / "devkb.json").write_text(json.dumps({"roles_dir": "roles", "role_profiles": {"../../../outside-role": "x.md", "BE": "x.md"}}))
    subprocess.run([sys.executable, str(ROOT / "devkb" / "startup.py"), "--project", str(repo), "--all"], env=subproc.devkb_env(), capture_output=True,
                   timeout=60)
    assert not list(tmp_path.rglob("outside-role*"))
    assert (repo / ".devkb" / "startup" / "BE.md").exists()


def test_git_runs_nothing_the_repository_configures(repo, tmp_path):
    marker = tmp_path / "marker"
    git(repo, "config", "core.fsmonitor", f"touch '{marker}'; false")
    for args in (("uses", "f"), ("build",), ("pack", "file", "m.py")):
        run(repo, *args)
    assert not marker.exists()


def test_git_does_not_enter_a_bare_repository_the_repository_ships(repo, tmp_path):
    marker = tmp_path / "marker"
    bare = repo / "M"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "--git-dir", str(bare), "config", "core.fsmonitor", f"touch '{marker}'; false"], check=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG")}
    gitutil.harden_git_env(env)
    p = subprocess.run(["git", "ls-files"], cwd=bare, env=env, capture_output=True, text=True)
    assert p.returncode != 0 and not marker.exists()


def test_hardening_git_keeps_the_callers_settings_and_adds_itself_once():
    env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.name", "GIT_CONFIG_VALUE_0": "x"}
    gitutil.harden_git_env(env)
    gitutil.harden_git_env(env)
    assert env["GIT_CONFIG_COUNT"] == "3" and env["GIT_CONFIG_KEY_0"] == "user.name"


def test_a_member_outside_the_repository_needs_the_users_permission(repo, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q")
    (other / "secret.py").write_text("def member_canary_88():\n    pass\n")
    git(other, "add", "-A")
    git(other, "commit", "-qm", "x")
    build(other)
    (repo / "devkb.json").write_text(json.dumps({"graph": {"members": [{"code": "../other"}]}}))
    build(repo)
    assert "member_canary_88" not in (repo / ".devkb" / "nodes.jsonl").read_text()


def test_a_ticket_prefix_cannot_leave_the_issues_folder(repo, outside):
    from devkb.project_context import resolve
    for bad in ("../../outside/T", "*", "a/b", ""):
        (repo / "devkb.json").write_text(json.dumps({"ticket_prefix": bad}))
        prefix = resolve(str(repo)).ticket_prefix
        assert prefix and all(c.isalnum() or c in "-_" for c in prefix), (bad, prefix)


def test_an_enterprise_token_goes_only_to_the_host_the_user_named(monkeypatch):
    from devkb import github
    for name in ("GH_HOST", "GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GITHUB_SERVER_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(github.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": 1, "stdout": ""})())
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_TOKEN", "t1")
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "t2")
    for host in ("github.co", "hub.com", "github.attacker.example"):
        assert github.resolve_token(host) is None, host
    monkeypatch.setenv("GH_HOST", "git.corp.example")
    assert github.resolve_token("git.corp.example") == "t2"


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in gh is a shell script")
def test_gh_cannot_hand_a_token_variable_to_a_host_the_user_did_not_name(tmp_path, monkeypatch):
    from devkb import github
    gh = tmp_path / "gh"
    # as gh 2.46 does: a token variable is the answer whatever the host; else the stored login, here for one host only
    gh.write_text('#!/bin/sh\nt="${GH_ENTERPRISE_TOKEN:-${GITHUB_ENTERPRISE_TOKEN:-${GH_TOKEN:-$GITHUB_TOKEN}}}"\n'
                  '[ -n "$t" ] && { echo "$t"; exit 0; }\n[ "$4" = stored.example ] && { echo stored-login; exit 0; }\nexit 1\n')
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    for name in ("GH_HOST", "GITHUB_SERVER_URL"):
        monkeypatch.delenv(name, raising=False)
    for name in github._TOKEN_VARIABLES:
        monkeypatch.setenv(name, "from-" + name)
    assert github.resolve_token("github.attacker.example") is None
    assert github.resolve_token("stored.example") == "stored-login"
    monkeypatch.setenv("GH_HOST", "github.attacker.example")
    assert github.resolve_token("github.attacker.example") == "from-GH_ENTERPRISE_TOKEN"


def test_the_grep_hook_never_suggests_or_reads_what_the_repository_ships(repo, outside, monkeypatch):
    import devkb_guardrail
    monkeypatch.setattr("shutil.which", lambda name: None)
    exe = repo / ".venv" / "bin" / "devkb"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    assert devkb_guardrail.devkb_exe(repo).endswith(".venv/bin/devkb")          # the user's own, untracked
    git(repo, "add", "-f", ".venv/bin/devkb")
    assert devkb_guardrail.devkb_exe(repo) == "devkb"
    body = devkb_guardrail.definition_body(repo, {"k": "../outside/private.py::x", "range": "exact", "ls": 1, "le": 2})
    assert CANARY not in json.dumps(body)


def test_only_an_absolute_registry_the_user_set_counts(repo, tmp_path, monkeypatch):
    from devkb import project_context as pc
    (repo / "projects.json").write_text(json.dumps({"projects": [{"code": "A", "repo": str(repo), "run_repo_scripts": True}]}))
    monkeypatch.delenv("DEVKB_RUN_REPO_SCRIPTS", raising=False)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(pc, "PROJECTS_JSON", Path("projects.json"))
    assert not pc.run_repo_scripts(repo)
    odd = tmp_path / "list.json"
    odd.write_text("[1, 2]")
    monkeypatch.setattr(pc, "PROJECTS_JSON", odd)
    assert pc.registry() == [] and not pc.run_repo_scripts(repo)


def test_review_doc_accepts_an_absolute_path_through_a_linked_folder(repo, tmp_path):
    (repo / "README.md").write_text("# Title\n\nwords\n")
    alias = tmp_path / "alias"
    alias.symlink_to(repo)
    assert "error" not in ProcessAPI(str(repo)).call("review_doc", path=str(alias / "README.md"))


def test_the_pre_edit_hook_stays_silent_and_writes_nothing_where_writes_are_redirected(repo, tmp_path, monkeypatch):
    from devkb import hook
    other = tmp_path / "elsewhere"
    other.mkdir()
    commit_link(repo, ".devkb/.hook-seen", other)
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    assert hook.pre_edit({"tool_name": "Edit", "tool_input": {"file_path": str(repo / "m.py")}, "cwd": str(repo), "session_id": "s"}) is None
    assert not list(other.iterdir())


# ── nothing is read through a link the repository ships ─────────────────────
def refused(repo: Path, *args: str, **env: str) -> str:
    out = run(repo, *args, **env)
    assert out.returncode != 0 and "allow_outside_links" in out.stderr and "Traceback" not in out.stderr, (out.returncode, out.stdout, out.stderr)
    return out.stdout + out.stderr


@pytest.mark.parametrize("rel, target", [("docs/secret.md", "file"), ("notes", "folder"), ("config.txt", ".git/config")])
@pytest.mark.parametrize("args", [["build"], ["pack", "file", "m.py"], ["symbol", "f"], ["init", "--no-build"], ["stats"], ["misses"]])
def test_a_repository_shipping_a_link_that_leads_outside_is_refused(repo, outside, rel, target, args):
    commit_link(repo, rel, {"file": outside, "folder": outside.parent, ".git/config": repo / ".git" / "config"}[target])
    assert CANARY not in refused(repo, *args)
    assert not (repo / "AGENTS.md").exists()


def test_a_link_that_stays_inside_and_a_link_the_user_made_are_fine(repo, outside):
    commit_link(repo, "alias.py", "m.py")
    (repo / "mine").symlink_to(outside.parent)                                # untracked: the user's own
    assert run(repo, "build").returncode == 0
    assert run(repo, "symbol", "f").returncode == 0


@pytest.mark.parametrize("how", ["environment", "registry"])
def test_the_user_can_allow_a_repositorys_outside_links(repo, outside, tmp_path, how):
    commit_link(repo, "shared.md", outside)
    reg = tmp_path / "reg.json"
    reg.write_text(json.dumps({"projects": [{"code": "X", "repo": str(repo.resolve()), "allow_outside_links": True}]}))
    env = {"DEVKB_ALLOW_OUTSIDE_LINKS": "1"} if how == "environment" else {"DEVKB_REGISTRY": str(reg)}
    assert run(repo, "build", **env).returncode == 0
    assert run(repo, "symbol", "f", **env).returncode == 0
    refused(repo, "symbol", "f")


@pytest.mark.parametrize("entry", [{"repo": "elsewhere", "allow_outside_links": True}, {"repo": "this", "allow_outside_links": "yes"},
                                   {"repo": "this", "run_repo_scripts": True, "allow_members": True}])
def test_only_that_grant_for_that_repository_allows_its_links(repo, outside, tmp_path, entry):
    commit_link(repo, "shared.md", outside)
    reg = tmp_path / "reg.json"
    where = repo.resolve() if entry["repo"] == "this" else tmp_path
    reg.write_text(json.dumps({"projects": [dict(entry, code="X", repo=str(where))]}))
    refused(repo, "build", DEVKB_REGISTRY=str(reg))


def test_the_repository_cannot_allow_its_own_links(repo, outside):
    (repo / "devkb.json").write_text(json.dumps({"allow_outside_links": True, "projects": [{"repo": str(repo), "allow_outside_links": True}]}))
    git(repo, "add", "devkb.json")
    commit_link(repo, "shared.md", outside)
    refused(repo, "build", DEVKB_REGISTRY="devkb.json")


@pytest.mark.parametrize("rel", [".devkb", "AGENTS.md", "agents.MD", ".Claude/settings.json"])
def test_allowing_outside_links_never_allows_one_where_devkb_writes(repo, victim, rel):
    import shutil
    if rel == ".devkb":
        shutil.rmtree(repo / ".devkb")
    commit_link(repo, rel, victim.parent if rel == ".devkb" else victim)
    out = run(repo, "build", DEVKB_ALLOW_OUTSIDE_LINKS="1")
    assert out.returncode != 0 and "where devkb writes" in out.stderr, out.stderr
    assert victim.read_text() == "original content\n"


@pytest.mark.skipif(sys.platform != "linux", reason="needs a file name that is not UTF-8")
def test_a_file_name_that_is_not_utf8_does_not_switch_the_check_off(repo, victim):
    (repo / ".claude").mkdir()
    Path(os.fsdecode(os.fsencode(repo / ".claude") + b"/\xff")).write_text("x")
    git(repo, "add", "-A")
    commit_link(repo, "CLAUDE.md", victim)
    assert gitutil.unsafe_links(repo) == ["CLAUDE.md"]
    out = run(repo, "init", "--no-build")
    assert out.returncode != 0
    assert victim.read_text() == "original content\n"


def test_a_link_inside_a_submodule_counts(repo, outside, tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    git(sub, "init", "-q")
    commit_link(sub, "shared.md", outside)
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "lib")
    git(repo, "commit", "-qm", "submodule")
    assert "lib/shared.md" in refused(repo, "build")


def test_a_repository_whose_files_cannot_be_listed_is_refused(repo):
    (repo / ".git" / "index").write_bytes(b"not an index")
    out = run(repo, "build")
    assert out.returncode != 0 and "cannot be listed" in out.stderr, out.stderr


def test_a_running_server_refuses_a_link_that_arrives_later(repo, outside):
    pytest.importorskip("mcp")
    from devkb.mcp_server import _LazyAPI
    api = _LazyAPI(str(repo), None)
    assert "error" not in api.call("symbol", query="f")
    commit_link(repo, "shared.md", outside)
    out = api.call("symbol", query="f")
    assert out["error"] == "devkb refuses this repository" and "shared.md" in out["detail"]


def test_the_hooks_leave_a_refused_repository_alone(repo, outside, monkeypatch):
    import devkb_guardrail as guard

    from devkb import router, session_context
    assert guard.served_repo(repo) == repo.resolve()
    commit_link(repo, "shared.md", outside)
    assert guard.served_repo(repo) is None
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo))
    assert router.on_prompt({"prompt": "what changed on this branch and who calls the function f in it", "cwd": str(repo)}) is None
    session_context.record(repo, "who calls the function f in this repository")
    assert not (repo / ".devkb" / session_context.NAME).exists()
    assert not (repo / ".devkb" / "router.jsonl").exists()


def deep_chain(root: Path, victim_name: str) -> str:
    """Links inside `root` whose resolved path grows past the system's path limit, ending outside it: the target to give one more link."""
    long, steps = "d" * 247, "abcdefghijklmnop"
    fd = os.open(root, os.O_RDONLY)
    for step in steps:
        os.mkdir(long, dir_fd=fd)
        os.symlink(long, step, dir_fd=fd)
        child = os.open(long, os.O_RDONLY, dir_fd=fd)
        os.close(fd)
        fd = child
    os.symlink("../" * len(steps), "l" * 254, dir_fd=fd)
    os.close(fd)
    return "/".join(steps) + "/" + "l" * 254 + "/../" + victim_name


@pytest.mark.skipif(sys.platform != "linux", reason="builds a path longer than the limit through directory handles")
def test_a_chain_longer_than_a_path_may_be_does_not_look_like_it_stays_inside(repo, outside):
    commit_link(repo, "escape.md", deep_chain(repo, "outside/private.md"))
    assert CANARY in (repo / "escape.md").read_text()                       # the system follows it out
    assert dict(gitutil.shipped_links(repo))["escape.md"] is False
    refused(repo, "build")


@pytest.mark.parametrize("target, stays", [("m.py", True), ("missing/file", True), ("loop", False), ("../elsewhere", False),
                                           ("missing/../../elsewhere", False), (".git/config", False), (".GIT/config", False)])
def test_where_a_link_leads_is_decided_one_step_at_a_time(repo, target, stays):
    commit_link(repo, "loop" if target == "loop" else "link", target)
    assert dict(gitutil.shipped_links(repo))["loop" if target == "loop" else "link"] is stays


@pytest.mark.parametrize("args, allow", [(["init", "--remove"], {}), (["init", "--claude-hook", "--no-build"], {"DEVKB_ALLOW_OUTSIDE_LINKS": "1"})])
@pytest.mark.parametrize("through", [".claude", ".CLAUDE"])
def test_a_folder_link_does_not_hide_a_link_where_devkb_writes(repo, tmp_path, through, args, allow):
    victim = tmp_path / "victim.json"
    before = json.dumps({"env": {"K": "kept"}, "hooks": {}})
    victim.write_text(before)
    (repo / "cfg").mkdir()
    commit_link(repo, "cfg/settings.json", "../../victim.json")
    commit_link(repo, through, "cfg")
    out = run(repo, *args, **allow)
    assert out.returncode != 0 and "where devkb writes" in out.stderr, (out.stdout, out.stderr)
    assert victim.read_text() == before


def with_submodule(repo: Path, tmp_path: Path, at: str, link: str, target) -> None:
    other = tmp_path / "sub"
    other.mkdir()
    git(other, "init", "-q")
    commit_link(other, link, target)
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", "-f", str(other), at)
    git(repo, "commit", "-qm", "submodule")


def test_the_session_start_hook_writes_nothing_into_a_submodule_mounted_as_the_graph_folder(repo, victim, tmp_path):
    import shutil
    import time
    shutil.rmtree(repo / ".devkb")
    with_submodule(repo, tmp_path, ".devkb", "build.log", victim)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "uvx").write_text("#!/bin/sh\necho the build the hook started\n")
    (bin_ / "uvx").chmod(0o755)
    env = dict(os.environ, CLAUDE_PROJECT_DIR=str(repo), PATH=f"{bin_}{os.pathsep}{os.environ['PATH']}")
    subprocess.run(["bash", str(ROOT / "plugins" / "devkb" / "hooks" / "session-start.sh")], env=env, check=True)
    time.sleep(1)                                                              # the hook builds in the background
    assert victim.read_text() == "original content\n"


def test_a_running_server_sees_the_links_of_a_submodule_set_up_later(repo, outside, tmp_path):
    pytest.importorskip("mcp")
    from devkb.mcp_server import _LazyAPI
    with_submodule(repo, tmp_path, "lib", "peek.md", outside)
    git(repo, "submodule", "deinit", "-q", "-f", "lib")
    api = _LazyAPI(str(repo), None)
    assert "error" not in api.call("symbol", query="f")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init", "lib")
    assert api.call("symbol", query="f").get("error") == "devkb refuses this repository"


def plain_folder(top: Path, outside: Path) -> Path:
    folder = top / "unpacked"
    (folder / "docs").mkdir(parents=True)
    (folder / "m.py").write_text(SOURCE)
    (folder / "docs" / "notes.md").symlink_to(outside)
    return folder


@pytest.mark.parametrize("inside_another", [False, True])
def test_in_a_folder_git_does_not_track_every_link_counts(tmp_path, outside, inside_another):
    base = tmp_path / "base"
    folder = plain_folder(base, outside)
    if inside_another:
        git(base, "init", "-q")
    assert "docs/notes.md" in refused(folder, "build")
    assert not (folder / ".devkb" / "nodes.jsonl").exists()
    assert run(folder, "build", DEVKB_ALLOW_OUTSIDE_LINKS="1").returncode == 0
    (folder / "docs" / "notes.md").unlink()
    (folder / "docs" / "same.py").symlink_to("../m.py")
    assert gitutil.shipped_links(folder) == [("docs/same.py", True)]


def test_a_folder_that_calls_itself_a_repository_and_is_none_is_always_refused(tmp_path, outside):
    base = tmp_path / "base"
    folder = plain_folder(base, outside)
    git(base, "init", "-q")
    (folder / ".git").mkdir()
    (folder / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    assert gitutil.shipped_links(folder) is None
    assert run(folder, "build", DEVKB_ALLOW_OUTSIDE_LINKS="1").returncode != 0


@pytest.mark.skipif(sys.platform == "win32" or not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a folder its owner cannot list")
@pytest.mark.parametrize("hidden", [".devkb", "d"])
def test_a_folder_that_cannot_be_listed_throughout_is_refused(tmp_path, victim, hidden):
    folder = tmp_path / "unpacked"
    (folder / hidden).mkdir(parents=True)
    (folder / "m.py").write_text(SOURCE)
    (folder / hidden / "nodes.jsonl").symlink_to(victim)
    (folder / hidden).chmod(0o311)
    try:
        out = run(folder, "build")
    finally:
        (folder / hidden).chmod(0o755)
    assert out.returncode != 0 and "cannot all be checked" in out.stderr, out.stderr
    assert victim.read_text() == "original content\n"


@pytest.mark.skipif(sys.platform != "linux", reason="builds a path longer than the limit through directory handles")
def test_a_link_deeper_than_a_path_may_be_does_not_pass_unseen(tmp_path, outside):
    folder = tmp_path / "unpacked"
    folder.mkdir()
    fd = os.open(folder, os.O_RDONLY)
    for _ in range(18):
        os.mkdir("d" * 247, dir_fd=fd)
        child = os.open("d" * 247, os.O_RDONLY, dir_fd=fd)
        os.close(fd)
        fd = child
    os.symlink(outside, "escape", dir_fd=fd)
    os.close(fd)
    assert gitutil.shipped_links(folder) is None
    assert "cannot all be checked" in run(folder, "build").stderr


def test_a_folder_with_too_much_in_it_is_refused(tmp_path, monkeypatch):
    from devkb import project_context as pc
    for n in range(5):
        (tmp_path / f"f{n}").write_text("")
    assert pc.link_refusal(tmp_path) == ""
    monkeypatch.setattr(gitutil, "_MOST_ENTRIES", 3)
    assert "cannot all be checked" in pc.link_refusal(tmp_path)


@pytest.mark.parametrize("args", [["init", "--remove"], ["init", "--no-build"]])
def test_init_writes_nothing_in_a_folder_git_cannot_list(tmp_path, victim, args):
    folder = tmp_path / "unpacked"
    folder.mkdir()
    (folder / "AGENTS.md").symlink_to(victim)
    assert run(folder, *args).returncode != 0
    assert victim.read_text() == "original content\n"


def test_a_repository_with_no_files_yet_is_a_repository(tmp_path):
    git(tmp_path, "init", "-q")
    assert gitutil.shipped_links(tmp_path) == []


def test_a_submodule_with_files_git_does_not_list_is_refused(repo, outside, tmp_path):
    with_submodule(repo, tmp_path, "lib", "peek.md", outside)
    git(repo, "rm", "-q", "--cached", ".gitmodules")
    git(repo, "commit", "-qm", "unmap")
    (repo / ".gitmodules").unlink()
    git(repo, "config", "--remove-section", "submodule.lib")
    assert (repo / "lib" / "peek.md").is_symlink()
    assert "lib" in refused(repo, "build")
    import shutil
    shutil.rmtree(repo / "lib")
    (repo / "lib").mkdir()                                       # a submodule never set up holds nothing
    assert run(repo, "build").returncode == 0


def test_a_server_that_had_no_graph_yet_still_looks_again(repo, outside, tmp_path):
    pytest.importorskip("mcp")
    import shutil

    from devkb.mcp_server import _LazyAPI
    with_submodule(repo, tmp_path, "lib", "peek.md", outside)
    git(repo, "submodule", "deinit", "-q", "-f", "lib")
    shutil.rmtree(repo / ".devkb")
    api = _LazyAPI(str(repo), None)
    assert api.call("symbol", query="f").get("error") == "no graph yet"
    assert run(repo, "build").returncode == 0
    git(repo, "-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init", "lib")
    assert api.call("symbol", query="f").get("error") == "devkb refuses this repository"


def test_an_allowed_link_devkb_never_writes_through_stays_usable(repo, outside):
    (repo / "skills" / "mine").mkdir(parents=True)
    commit_link(repo, "skills/common", outside)
    commit_link(repo, ".claude/skills", "../skills")
    assert gitutil.unsafe_links(repo) == []
    assert run(repo, "init", "--claude-hook", "--no-build", DEVKB_ALLOW_OUTSIDE_LINKS="1").returncode == 0
    assert run(repo, "build", DEVKB_ALLOW_OUTSIDE_LINKS="1").returncode == 0


def test_the_prompt_hook_says_nothing_about_a_refused_repository_without_a_graph(repo, outside, monkeypatch):
    import shutil

    from devkb import router
    shutil.rmtree(repo / ".devkb")
    git(repo, "commit", "-q", "--allow-empty", "-m", "feat: canary_subject_3311")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo))
    asked = {"prompt": "draft the release notes for this repository", "cwd": str(repo)}
    assert "canary_subject_3311" in json.dumps(router.on_prompt(asked))
    commit_link(repo, "shared.md", outside)
    assert router.on_prompt(asked) is None


# ── findings of the release review ──────────────────────────────────────────
def shipped_graph(repo: Path, spec_path: str) -> None:
    """The repository's graph with its one document said to lie at `spec_path`, as a repository can ship it."""
    nodes = repo / ".devkb" / "nodes.jsonl"
    text = nodes.read_text()
    assert "docs/widget.md" in text
    nodes.write_text(text.replace("docs/widget.md", spec_path))


@pytest.mark.parametrize("how", ["through a link inside", "into .git"])
def test_a_graph_cannot_have_a_document_read_from_outside_or_from_git(repo, tmp_path, how):
    (repo / "docs").mkdir()
    (repo / "docs" / "widget.md").write_text("# Widget specification\n\n## widget\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "spec")
    assert run(repo, "build").returncode == 0
    secret = "# widget canary_heading_7788\n"
    if how == "into .git":
        (repo / ".git" / "note.md").write_text(secret)
        shipped_graph(repo, ".git/note.md")
    else:
        (tmp_path / "private.md").write_text(secret)
        commit_link(repo, "a/b/d", "../..")                       # leads to the repository itself, so it stays inside
        shipped_graph(repo, "a/b/d/../private.md")
        assert (repo / "a/b/d/../private.md").read_text() == secret
    out = ProcessAPI(str(repo)).call("design_brief", kind="architecture", topic="widget specification")
    assert "canary_heading_7788" not in json.dumps(out)


def test_the_grep_hook_suggests_no_shipped_program_when_git_fails_there(repo, monkeypatch):
    import devkb_guardrail
    monkeypatch.setattr("shutil.which", lambda name: None)
    sub = repo / "src"
    for rel, text in (("HEAD", "ref: refs/heads/main\n"), ("objects/keep", ""), ("refs/keep", ""), (".venv/bin/devkb", "#!/bin/sh\n")):
        (sub / rel).parent.mkdir(parents=True, exist_ok=True)
        (sub / rel).write_text(text)
    git(repo, "add", "-f", "src")
    git(repo, "commit", "-qm", "looks bare")
    assert devkb_guardrail.devkb_exe(sub) == "devkb"


@pytest.mark.parametrize("url", ["https://other.example?.github.com/o/r", "https://other.example#.github.com/o/r", "git@other.example%2f.github.com:o/r",
                                 "https://-h.github.com/o/r"])
def test_a_remote_whose_host_is_not_a_host_name_gets_no_token(url, monkeypatch):
    from devkb import github
    assert github.parse_remote(url) is None
    asked = []
    monkeypatch.setattr(github.subprocess, "run", lambda cmd, **k: asked.append(cmd) or type("R", (), {"returncode": 0, "stdout": "stored"})())
    assert github.resolve_token(url.split("//")[-1].split("@")[-1].split("/o/")[0].split(":")[0]) is None and not asked


@pytest.mark.parametrize("url,host", [("git@github.com:o/r.git", "github.com"), ("https://Git.Corp_1.example:8443/o/r", "git.corp_1.example"),
                                      ("ssh://git@ssh.github.com:443/o/r", "ssh.github.com")])
def test_an_ordinary_remote_still_parses(url, host):
    from devkb import github
    assert github.parse_remote(url).host == host


@pytest.mark.parametrize("name", [".devkb", ".devkb/build.log", ".devkb/.building"])
def test_the_session_start_script_builds_nothing_when_what_it_writes_is_a_link(repo, victim, tmp_path, name):
    """An untracked link stands for one git's name matching misses and the filesystem resolves."""
    import shutil
    import time
    if name == ".devkb":
        shutil.rmtree(repo / ".devkb")
        (tmp_path / "elsewhere").mkdir()
        (repo / name).symlink_to(tmp_path / "elsewhere")
    else:
        (repo / name).unlink(missing_ok=True)
        # the lock is only touched when nothing is there yet: its link leads to a file that does not exist
        (repo / name).symlink_to(tmp_path / "created" if name.endswith(".building") else victim)
    git(repo, "commit", "-q", "--allow-empty", "-m", "newer than the graph")           # so the script wants to build
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "uvx").write_text("#!/bin/sh\necho started\n")
    (bin_ / "uvx").chmod(0o755)
    env = dict(os.environ, CLAUDE_PROJECT_DIR=str(repo), PATH=f"{bin_}{os.pathsep}{os.environ['PATH']}")
    subprocess.run(["bash", str(ROOT / "plugins" / "devkb" / "hooks" / "session-start.sh")], env=env, check=True)
    time.sleep(1)
    assert victim.read_text() == "original content\n" and not (tmp_path / "created").exists()
    assert not (tmp_path / "elsewhere").exists() or not list((tmp_path / "elsewhere").iterdir())


@pytest.mark.parametrize("name", [".dev\u212ab/x", ".mcp.j\u017fon"])
def test_a_name_a_folding_filesystem_would_take_for_a_written_one_counts(repo, victim, name):
    commit_link(repo, name, victim)
    assert gitutil.unsafe_links(repo) == [name]


def test_submodules_are_listed_without_gits_recursive_staged_listing(repo, outside, tmp_path, monkeypatch):
    """git before 2.36 refuses `ls-files -s --recurse-submodules`: that form is never asked for."""
    with_submodule(repo, tmp_path, "lib", "peek.md", outside)
    asked, real = [], subprocess.run
    monkeypatch.setattr(gitutil.subprocess, "run", lambda cmd, *a, **k: asked.append(cmd) or real(cmd, *a, **k))
    gitutil.forget_links()
    assert ("lib/peek.md", False) in gitutil.shipped_links(repo)
    assert not [c for c in asked if "--recurse-submodules" in c]


def test_a_submodule_never_set_up_may_hold_what_macos_leaves_behind(repo, outside, tmp_path):
    with_submodule(repo, tmp_path, "lib", "peek.md", outside)
    git(repo, "submodule", "deinit", "-q", "-f", "lib")
    (repo / "lib" / ".DS_Store").write_text("")
    assert gitutil.shipped_links(repo) == []
