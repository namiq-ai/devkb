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
