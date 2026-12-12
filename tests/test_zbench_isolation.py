"""A Zephyr benchmark agent is held inside its own run (#451): the boundary is a container, so these pin the assembly run_agent asks of Docker
— who it runs as, what is mounted, which environment crosses — and that the standalone gitdir shows the agent nothing but its own commit.
That the boundary holds on a host is `zbench.py isolation`; these need no Docker."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench" / "zephyr"))
import container  # noqa: E402
import isolation  # noqa: E402
import zbench  # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the harness and its container are for Linux hosts")


def test_the_agent_gets_none_of_the_launching_sessions_variables():
    env = {"PATH": "/usr/bin", "HOME": str(Path.home()), "CLAUDECODE": "1", "CLAUDE_EFFORT": "max", "CLAUDE_CODE_SESSION_ID": "x",
           "TMPDIR": "/shared", "CLAUDE_CODE_OAUTH_TOKEN": "t", "ZEPHYR_BASE": "/zb"}
    out = isolation.agent_env(env)
    assert {k for k in out if k.startswith("CLAUDE")} == {"CLAUDE_CODE_OAUTH_TOKEN"}
    assert out["PATH"] == "/usr/bin" and out["ZEPHYR_BASE"] == "/zb"
    assert env["TMPDIR"] == "/shared"                       # the caller's environment is left as it was


def test_the_inner_sandbox_is_off_and_the_file_tools_stay_held_to_the_working_directory():
    s = isolation.container_settings()
    assert s["sandbox"]["enabled"] is False                   # the container is the boundary; a nested bubblewrap fails under this host's policy
    assert s["permissions"]["blockWritesOutsideWorkingDirectories"] is True


def test_every_agent_run_is_started_as_a_container_as_the_invoking_user(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_EFFORT", "max")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "launcher")
    monkeypatch.setattr(zbench, "RUN", tmp_path / "run")
    monkeypatch.setattr(zbench, "ZSRC", tmp_path / "run" / "zephyr-src")
    monkeypatch.setattr(zbench, "env_for", lambda arm, w, run_dir: dict(os.environ, ZEPHYR_BASE=str(w)))
    monkeypatch.setattr(container, "oauth_token", lambda: "fake-token")
    seen = {}

    def fake(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout='{"type":"system"}\n', stderr="warned")

    monkeypatch.setattr(container.subprocess, "run", fake)
    run_dir = tmp_path / "out" / "z1-none-r0"
    run_dir.mkdir(parents=True)
    zbench.run_agent(tmp_path / "w", "none", "p", run_dir)
    assert (run_dir / "stream.jsonl").read_text() == '{"type":"system"}\n'   # the container's output is kept, not discarded
    assert (run_dir / "stderr.log").read_text() == "warned"
    cmd = seen["cmd"]
    assert cmd[:2] == ["docker", "run"]
    assert cmd[cmd.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
    env_flags = [cmd[i + 1] for i, x in enumerate(cmd) if x == "-e"]
    names = {f.split("=", 1)[0] for f in env_flags}
    assert "CLAUDE_EFFORT" not in names and "CLAUDE_CODE_SESSION_ID" not in names
    assert "CLAUDE_CODE_OAUTH_TOKEN=fake-token" in env_flags and "TMPDIR=/tmp" in env_flags
    assert any(f.startswith(f"HOME={run_dir / 'home'}") for f in env_flags)     # the agent's HOME is the run's own folder
    mounts = [cmd[i + 1] for i, x in enumerate(cmd) if x == "-v"]
    modes = {m.rsplit(":", 2)[0]: m.rsplit(":", 1)[1] for m in mounts}
    assert str(tmp_path / "w") in modes and str(run_dir / "home") in modes     # the checkout and the run's own HOME
    assert modes.get(str(zbench.RUN / "zephyr-src" / ".git")) == "ro"         # the shared clone's objects, read-only through alternates
    assert not any(m != "ro" for s, m in modes.items() if s.startswith(str(zbench.RUN)))   # nothing under RUN is writable
    assert not any(s.startswith(str(zbench.RUN / x)) for x in ("hidden", "tasks", "zbench-runs") for s in modes)


def test_the_standalone_gitdir_shows_the_agent_nothing_but_its_own_commit(tmp_path, monkeypatch):
    import shutil
    zsrc, w = tmp_path / "zephyr-src", tmp_path / "co" / "z1-none-r0"
    zsrc.mkdir()
    w.parent.mkdir()
    monkeypatch.setattr(zbench, "ZSRC", zsrc)

    def g(*args, cwd=zsrc, ok=True):
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
        assert (r.returncode == 0) is ok, r.stderr
        return r.stdout

    g("init", "-q", "-b", "main", str(zsrc))
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    g("config", "commit.gpgsign", "false")
    (zsrc / "a.txt").write_text("base\n")
    g("add", "-A")
    g("commit", "-qm", "base")
    base = g("rev-parse", "HEAD").strip()
    g("checkout", "-qb", "fix")
    (zsrc / "a.txt").write_text("fixed\n")
    g("commit", "-aqm", "fix")
    g("worktree", "add", "--detach", str(w), base)
    zbench.standalone(w, "z1-none-r0")
    assert g("status", "--porcelain", cwd=w) == ""                            # the agent's git works
    assert [x.split()[-1] for x in g("log", "--oneline", "--all", cwd=w).splitlines()] == ["base"]
    assert g("branch", "-a", cwd=w).strip() in ("", "* (no branch)")              # no ref but the detached HEAD
    g("rev-parse", "fix", cwd=w, ok=False)                                       # the fix commit cannot be named
    assert g("show", "HEAD:a.txt", cwd=w).strip() == "base"
    (w / "own.txt").write_text("agent\n")                                        # the agent can still commit its own work
    g("add", "-A", cwd=w)
    g("commit", "-qm", "own", cwd=w)
    assert g("log", "--oneline", cwd=w).splitlines()[0].endswith("own")
    shutil.rmtree(w)
    g("worktree", "prune")
    listing = g("worktree", "list").splitlines()
    assert len(listing) == 1 and listing[0].startswith(str(zsrc))