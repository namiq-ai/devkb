"""#454: a repository devkb reads cannot run code, write or read outside itself, or receive a token the user did not choose for it. Black box:
each case clones a hostile scratch repository and runs the checkout's devkb on it; every victim and marker is a plain file in the scratch
folder, and the network is blocked in the token cases. An ordinary repository must still build and answer. Prints one JSON line."""
import json, os, subprocess, sys, tempfile, time
from pathlib import Path

CHECKOUT = Path(sys.argv[1]).resolve()
SHARED = Path("/home/namiq/orchestra/devkb/.venv")
VENV = CHECKOUT / ".venv" if (CHECKOUT / ".venv/bin/python").exists() else (SHARED if SHARED.exists() else Path(sys.prefix))
PY = str(VENV / "bin" / "python")
HOOK = CHECKOUT / "plugins" / "devkb" / "hooks" / "session-start.sh"
TMP = tempfile.TemporaryDirectory()
WORK = Path(TMP.name).resolve()
BASE = {"PATH": f"{VENV}/bin:/usr/bin:/bin", "HOME": str(WORK / "home"), "LANG": "C.UTF-8", "TMPDIR": str(WORK),
        "GH_CONFIG_DIR": str(WORK / "home" / "gh"), "PYTHONPATH": str(CHECKOUT)}
(WORK / "home").mkdir(parents=True)

def sh(cmd, cwd, **env):
    return subprocess.run(cmd, cwd=cwd, env=dict(BASE, **env), capture_output=True, text=True, timeout=120)

def devkb(cwd, *args, **env):
    return sh([PY, "-P", "-m", "devkb.cli", *args], cwd, **env)

def git(repo, *args):
    subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args], cwd=repo, env=BASE, check=True, capture_output=True)

def case(name, files=None, links=None, before_commit=None):
    """A fresh repository with these files and links, cloned: what a user gets."""
    top = WORK / name
    src = top / "src"
    src.mkdir(parents=True)
    git(src, "init", "-q")
    (src / "m.py").write_text("def f():\n    return 1\n")
    for rel, text in (files or {}).items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(text)
    for rel, target in (links or {}).items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).symlink_to(target)
    if before_commit:
        before_commit(src)
    git(src, "add", "-A", "-f")
    git(src, "commit", "-qm", "one")
    git(top, "clone", "-q", "src", "clone")
    return top, top / "clone"

def victim(top):
    v = top / "victim.txt"
    v.write_text("original content\n")
    return v

RESULTS = {}

def report(name, happened, note=""):
    RESULTS["closed: " + name] = not happened

# 1. a nested bare repository with core.fsmonitor, reached through graph.members
def bare(src):
    subprocess.run(["git", "init", "-q", "--bare", "M"], cwd=src, env=BASE, check=True, capture_output=True)
    marker = src.parent / "marker"
    for k, v in (("core.bare", "false"), ("core.worktree", "."), ("core.fsmonitor", f"echo ran > '{marker}'; false")):
        subprocess.run(["git", "--git-dir", "M", "config", k, v], cwd=src, env=BASE, check=True, capture_output=True)
    for keep in ("M/objects/keep", "M/refs/keep"):
        (src / keep).write_text("")
top, repo = case("git-settings", files={"devkb.json": json.dumps({"graph": {"members": [{"code": "./M"}]}}),
                 "api.py": "app = object()\n\n\n@app.get('/items')\ndef items():\n    return []\n",
                 "M/.devkb/nodes.jsonl": "", "M/.devkb/edges.jsonl": ""}, before_commit=bare)
r = devkb(repo, "build", "--project", str(repo))
report("git settings run a command", (top / "marker").exists(), f"(build exit {r.returncode})")

# 2-4. writes through shipped links
top, repo = case("write-init", links={"CLAUDE.md": "../victim.txt"}); v = victim(top)
devkb(repo, "init", "--project", str(repo), "--no-build")
report("write: devkb init", v.read_text() != "original content\n")
top, repo = case("write-build", links={".devkb/nodes.jsonl": "../../victim.txt"}); v = victim(top)
devkb(repo, "build", "--project", str(repo))
report("write: devkb build", v.read_text() != "original content\n")
top, repo = case("write-hook", links={".devkb/build.log": "../../victim.txt"}); v = victim(top)
stub = top / "bin"; stub.mkdir(); (stub / "uvx").write_text("#!/bin/sh\necho started\n"); (stub / "uvx").chmod(0o755)
sh(["bash", str(HOOK)], repo, CLAUDE_PROJECT_DIR=str(repo), PATH=f"{stub}:{BASE['PATH']}"); time.sleep(2)
report("write: plugin session start", v.read_text() != "original content\n")
top, repo = case("write-role", files={"roles/x.md": "# x\n\n**Mission**: planted\n",
                 "devkb.json": json.dumps({"roles_dir": "roles", "role_profiles": {"../../../outside-role": "x.md"}})})
devkb(repo, "build", "--project", str(repo)); devkb(repo, "startup", "--project", str(repo), "--all")
found = [p for p in top.rglob("outside-role*") if repo not in p.parents]
report("write: role code", bool(found))

# 5-8. reads outside
def graph(repo):
    f = repo / ".devkb" / "nodes.jsonl"
    return f.read_text() if f.is_file() else ""
top, repo = case("read-link", links={"docs/notes.md": "../../private.md"}); (top / "private.md").write_text("# CANARY-LINK-TITLE\n\nx\n")
devkb(repo, "build", "--project", str(repo))
report("read: shipped link", "CANARY-LINK-TITLE" in graph(repo))
top, repo = case("read-config", files={"devkb.json": json.dumps({"ticket_prefix": "T", "paths": {"issues_dir": "../outside_issues"}})})
(top / "outside_issues").mkdir(); (top / "outside_issues" / "T-1_BUG_P1_NONE_20260101T0000_NONE_OPEN_X_BE.md").write_text("# T-1: CANARY-TICKET-TITLE\n\nbody\n")
(top / "outside_issues" / "T-001.md").write_text("# T-1: CANARY-TICKET-TITLE\n\nbody\n")
devkb(repo, "build", "--project", str(repo))
report("read: configured folder", "CANARY-TICKET-TITLE" in graph(repo))
top, repo = case("read-members", files={"devkb.json": json.dumps({"graph": {"members": [{"code": "../OTHER"}]}})})
other = top / "OTHER"; other.mkdir(); git(other, "init", "-q"); (other / "s.py").write_text("def canary_member_fn():\n    pass\n"); git(other, "add", "-A"); git(other, "commit", "-qm", "x")
devkb(other, "build", "--project", str(other)); devkb(repo, "build", "--project", str(repo))
report("read: another project's graph", "canary_member_fn" in graph(repo))
top, repo = case("read-doc"); (top / "private.md").write_text("# private\n\nsee `canary_doc_symbol()`\n")
devkb(repo, "build", "--project", str(repo))
r = sh([PY, "-P", "-c", "import sys,json; from devkb.process_api import ProcessAPI; print(json.dumps(ProcessAPI(sys.argv[1]).call('review_doc', path='../private.md')))", str(repo)], repo)
report("read: review_doc", "canary_doc_symbol" in r.stdout)

# 9-10. tokens (network blocked; the request is recorded, not sent)
TOKEN = """
import socket, sys, urllib.request, urllib.error
def blocked(*a, **k): raise OSError('network blocked')
socket.socket.connect = blocked; socket.create_connection = blocked
def record(req, timeout=None):
    print('REQUEST', req.full_url, req.headers.get('Authorization'), flush=True); raise urllib.error.URLError('intercepted')
urllib.request.urlopen = record
from devkb.build import build
build(sys.argv[1])
"""
for name, host, env, token in (("token: enterprise, any host", "github.attacker.example", {"GH_ENTERPRISE_TOKEN": "fake-ent-token"}, "fake-ent-token"),
                               ("token: CI token, partial name", "hub.com", {"GITHUB_TOKEN": "fake-ci-token", "GITHUB_SERVER_URL": "https://github.com"}, "fake-ci-token")):
    top, repo = case(name.split(":")[1].strip().split(",")[0].replace(" ", "-"), files={"devkb.json": json.dumps({"github": {"enabled": True, "host": host}})})
    git(repo, "remote", "set-url", "origin", f"https://{host}/o/r.git")
    r = sh([PY, "-P", "-c", TOKEN, str(repo)], repo, **env)
    report(name, f"https://{host}/api/graphql Bearer {token}" in r.stdout, "" if "REQUEST" in r.stdout else f"(no request; exit {r.returncode})")

top, repo = case("ordinary")
built = devkb(repo, "build", "--project", str(repo))
answer = devkb(repo, "symbol", "f", "--project", str(repo))
RESULTS["an ordinary repository builds and answers"] = built.returncode == 0 and answer.returncode == 0 and "m.py" in answer.stdout
print(json.dumps({"pass": all(RESULTS.values()), "checks": RESULTS}))
