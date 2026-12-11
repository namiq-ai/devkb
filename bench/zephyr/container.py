#!/usr/bin/env python3
"""The container boundary (#451): every agent run and every hidden check executes as `docker run`, never on the host.

- The image is pinned by fingerprint: tag `zbench-agent:<sha256 of container/Dockerfile, 8 hex>`. Deterministic, computable without
  Docker, and it changes exactly when the recipe does — a record's `harness` fingerprint tells you which recipe produced it.
- `docker run --user uid:gid` with every mount source pre-created on the host: whatever a run writes lands user-owned, and Docker never
  creates a missing mount source as root.
- Host paths are mounted at the identical absolute path inside the container, so git alternates, the virtualenvs' `/usr/bin/python3.14`
  symlinks (the base image matches the host's python), and the absolute-path hooks all keep working unrewritten.
- Auth: `CLAUDE_CODE_OAUTH_TOKEN` is read fresh from ~/.claude/.credentials.json for each run — the access token only (~30h validity);
  the refresh token never enters a container, because rotating it there could break the host login.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
DOCKERFILE = HERE / "container" / "Dockerfile"
PREFIX = "zbench-agent"


def fingerprint() -> str:
    """The image tag suffix: sha256 of the Dockerfile's bytes."""
    return hashlib.sha256(DOCKERFILE.read_bytes()).hexdigest()[:8]


def image() -> str:
    return f"{PREFIX}:{fingerprint()}"


def image_present() -> bool:
    return subprocess.run(["docker", "image", "inspect", image()], capture_output=True).returncode == 0


def ensure_image() -> str:
    """Build the pinned image if it is not there yet; returns its tag."""
    if not image_present():
        r = subprocess.run(["docker", "build", "-t", image(), str(HERE / "container")], capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        if r.returncode:
            raise RuntimeError(f"docker build failed: {(r.stdout + r.stderr)[-400:]}")
    return image()


def user() -> str:
    """Runs as the invoking user, so every file a run creates on a mounted path stays user-owned on the host."""
    return f"{os.getuid()}:{os.getgid()}"


def oauth_token() -> str:
    """The session's access token, read fresh for each run: valid for about 30 hours. The refresh token never leaves the host."""
    d = json.loads((Path.home() / ".claude" / ".credentials.json").read_text())
    return d["claudeAiOauth"]["accessToken"]


def run(argv: list, *, mounts: list, env: dict, cwd: Path, timeout: float | None = None, name: str | None = None,
        network: str | None = None) -> subprocess.CompletedProcess:
    """`docker run --rm`: an explicit environment (one -e per whitelisted key), mounts at identical absolute paths, the invoking user.
    On timeout the container is force-removed, so a timed-out run cannot keep eating CPU after the harness has moved on."""
    cmd = ["docker", "run", "--rm", "--user", user(), "--workdir", str(cwd), "-i"]
    if name:
        cmd += ["--name", name]
    if network:
        cmd += ["--network", network]
    for k, v in env.items():
        cmd += ["-e", f"{k}={v}"]
    for src, mode in mounts:
        cmd += ["-v", f"{src}:{src}:{mode}"]
    cmd += [image()]
    cmd += [str(a) for a in argv]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        if name:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        raise