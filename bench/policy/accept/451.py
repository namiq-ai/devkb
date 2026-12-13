"""#451: a Zephyr benchmark agent runs as a container — the whole `claude -p` process, MCP servers and every tool it spawns included — as the
invoking user, with a fixed environment whitelist and a fixed mount list; the hidden check is built and run in containers with no network; the
batch refuses to start without docker, the pinned image, and an isolation self-test passed by this harness fingerprint. Black box on what the
harness asks of Docker: a stand-in `docker` records the invocations. Whether the container then holds on a host is `zbench.py isolation`, which
this does not run. Prints one JSON line."""
import hashlib, json, os, subprocess, sys, tempfile
from pathlib import Path

W = Path(sys.argv[1]).resolve()
SHARED = Path("/home/namiq/orchestra/devkb/.venv/bin/python")
py = str(W / ".venv/bin/python") if (W / ".venv/bin/python").exists() else (str(SHARED) if SHARED.exists() else sys.executable)
DRIVER = r'''
import json, subprocess as sp, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import container, zbench
container.oauth_token = lambda: "fake-token"          # no real credential ever reaches a record
t = Path(sys.argv[2])
(t / "co").mkdir()
for n in ("a", "b"):
    d = t / "out" / n
    d.mkdir(parents=True)
    zbench.run_agent(t / "co", "none", "prompt", d)
# the scoring step: cmake and ninja must run as containers with no network, on a real (tiny) repo
w = t / "co"
def g(*a, **kw):
    r = sp.run(["git", *a], cwd=w, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout
g("init", "-q", "-b", "main", str(w))
g("config", "user.email", "t@t"); g("config", "user.name", "t"); g("config", "commit.gpgsign", "false")
(t / "co" / "td").mkdir()
(t / "co" / "td" / "x.c").write_text("int main(void){return 0;}\n")
g("add", "-A"); g("commit", "-qm", "base")
base = g("rev-parse", "HEAD").strip()
hid = t / "run" / "hidden" / "999"
hid.mkdir(parents=True)
(hid / "apply.py").write_text("import sys\nfrom pathlib import Path\np = Path(sys.argv[1]) / 'td' / 'test_x.c'\np.write_text('int main(void){return 0;}\\n')\n")
(t / "out" / "h").mkdir()
print("HIDDEN " + json.dumps(zbench.hidden_check(w, {"pr": "999", "base": base, "test_dir": "td"}, t / "out" / "h"), default=str))
import batch
batch.zbench.OUT = t / "empty"
def pf():
    try:
        return " | ".join(batch.preflight())
    except Exception as e:
        return f"ERROR {e!r}"
print("PREFLIGHT-NONE " + pf())
(t / "empty" / "isolation").mkdir(parents=True)
(t / "empty" / "isolation" / "record.json").write_text(json.dumps({"passed": True, "claude": "0.0.0", "harness": "deadbeef"}))
print("PREFLIGHT-STALE " + pf())
'''
DOCKER_STANDIN = '''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
if args[:1] == ["run"]:
    with open(os.environ["RECORD"], "a") as f:
        f.write(json.dumps(args) + "\\n")
sys.exit(0)
'''
CLAUDE_STANDIN = '''#!/usr/bin/env python3
import sys
if "--version" in sys.argv:
    print("0.0.0"); sys.exit(0)
sys.exit(0)
'''


def parts(c):
    """One recorded `docker run` argv: its mounts {src: mode} and environment {name: value}."""
    mounts = {c[i + 1].rsplit(":", 2)[0]: c[i + 1].rsplit(":", 1)[1] for i, x in enumerate(c) if x == "-v"}
    envs = {c[i + 1].partition("=")[0]: c[i + 1].partition("=")[2] for i, x in enumerate(c) if x == "-e"}
    return mounts, envs


res, detail = {}, {}
with tempfile.TemporaryDirectory() as td:
    t = Path(td)
    (t / "bin").mkdir()
    (t / "bin" / "docker").write_text(DOCKER_STANDIN)
    (t / "bin" / "docker").chmod(0o755)
    install = t / "claude-install" / "bin"                 # a real install root, so run_agent's parents[1] resolves to it, not to the temp dir
    install.mkdir(parents=True)
    (install / "claude").write_text(CLAUDE_STANDIN)
    (install / "claude").chmod(0o755)
    (t / "bin" / "claude").symlink_to(install / "claude")
    cbm = t / "run" / "cbm" / "bin" / "codebase-memory-mcp"       # the batch preflight asks its version
    cbm.parent.mkdir(parents=True)
    cbm.write_text("#!/bin/sh\necho codebase-memory-mcp 0.0.0\n")
    cbm.chmod(0o755)
    env = dict(os.environ, ZBENCH_RUN=str(t / "run"), RECORD=str(t / "calls.jsonl"), CLAUDE_EFFORT="max",
               CLAUDE_CODE_SESSION_ID="launcher", PATH=f"{t / 'bin'}:{os.environ['PATH']}", PYTHONWARNINGS="ignore")
    p = subprocess.run([py, "-c", DRIVER, str(W / "bench" / "zephyr"), str(t)], env=env, capture_output=True, text=True, timeout=600)
    calls = [json.loads(x) for x in (t / "calls.jsonl").read_text().splitlines()] if (t / "calls.jsonl").exists() else []
    out = p.stdout
    res["two agent runs started, both as containers"] = len(calls) >= 5 and all(c[0] == "run" for c in calls[:2])
    df = W / "bench" / "zephyr" / "container" / "Dockerfile"
    tag = f"zbench-agent:{hashlib.sha256(df.read_bytes()).hexdigest()[:8]}" if df.exists() else ""
    res["every run uses the pinned image, not a pull"] = bool(calls) and bool(tag) and all(tag in c for c in calls)
    if len(calls) >= 5:
        want_rw = lambda n: {str(t / "co"), str(t / "out" / n / "home")}                  # the checkout and the run's own HOME, nothing else
        ok_user = ok_rw = ok_scrub = ok_tok = ok_tmp = ok_mount = ok_settings = True
        for c, n in ((calls[0], "a"), (calls[1], "b")):
            ok_user &= c[c.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"         # the invoking user, not root
            mounts, envs = parts(c)
            ok_rw &= {s for s, m in mounts.items() if m == "rw"} == want_rw(n)
            ok_scrub &= not ({"CLAUDE_EFFORT", "CLAUDE_CODE_SESSION_ID", "CLAUDECODE"} & set(envs))
            ok_tok &= envs.get("CLAUDE_CODE_OAUTH_TOKEN") == "fake-token"                # a freshly read token, never the refresh one
            ok_tmp &= envs.get("TMPDIR") == "/tmp" and envs.get("HOME") == str(t / "out" / n / "home")
            ok_mount &= not any(s.startswith(str(t / "run") + os.sep) and mounts.get(s) != "ro" for s in mounts)
            s = json.loads(c[c.index("--settings") + 1])
            ok_settings &= s["sandbox"]["enabled"] is False and s["permissions"]["blockWritesOutsideWorkingDirectories"] is True
        res["every run is as the invoking user"] = ok_user
        res["only the run's own checkout and home are writable"] = ok_rw
        res["the launching session's variables are dropped"] = ok_scrub
        res["the agent signs in with a freshly read token"] = ok_tok
        res["each run has its own temp and cache"] = ok_tmp
        res["hidden checks, tasks and records are not mounted"] = ok_mount
        res["the shared clone's .git is read-only"] = parts(calls[0])[0].get(str(t / "run" / "zephyr-src" / ".git")) == "ro"
        scoring = calls[2:5]
        res["the hidden check is built and run in containers, no network"] = len(scoring) == 3 and all(
            "--network" in c and c[c.index("--network") + 1] == "none" for c in scoring)
        res["no command can opt out of the boundary"] = ok_settings   # the container is the boundary; the file tools stay held to the working directory
    none_line = next((x for x in out.splitlines() if x.startswith("PREFLIGHT-NONE")), "")
    stale_line = next((x for x in out.splitlines() if x.startswith("PREFLIGHT-STALE")), "")
    res["batch refuses without a self-test"] = "no isolation self-test record" in none_line
    res["batch refuses a self-test of another harness"] = "another harness" in stale_line
    detail = {"rc": p.returncode, "err": p.stderr[-400:], "out": out[-400:]}
print(json.dumps({"pass": bool(res) and all(res.values()), "checks": res, "detail": detail}))