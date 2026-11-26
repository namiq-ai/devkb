"""The repository devkb reads is input, not something to trust: its files are never run, and no value from it or from a caller reaches git as an option.

Every attack here writes only inside the test's own temporary folder."""
import json
import os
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
    monkeypatch.setenv("PYTHONPATH", os.pathsep)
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
    assert "devkb.cli" in body and ("-P -m devkb.cli build --hook" in body or "del sys.path[0]" in body)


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


@pytest.mark.parametrize("rel,ok", [("a/b.py", True), ("./a", True), ("a/../b", True), ("..", False), ("../x", False), ("a/../../x", False),
                                    ("/etc/hostname", False), (None, False)])
def test_within(tmp_path, rel, ok):
    assert (gitutil.within(tmp_path, rel) is not None) is ok
