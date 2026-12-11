"""What keeps a benchmark agent inside its own run (#451).

An agent gets `Bash`, so without a boundary one empty variable (`rm -rf $B $B.*`) or one wildcard reaches whatever the user can reach.
The boundary is a container: every agent run and every hidden check executes as `docker run --user uid:gid` from an image the harness
pins by fingerprint (`container.py`). The container is the only place agent-written code runs.

What the agent can reach is exactly the mount list (`zbench.run_agent`): its checkout (rw), the shared clone's objects (ro, through the
standalone gitdir's alternates), the venvs and tools, the Claude Code install (ro), and its own HOME folder and CBM cache (rw). Everything
else — the RUN folder's hidden checks and task files, past records, ~/.ssh, the Docker socket, every unix socket — simply is not mounted,
so it does not exist for the agent. The environment does not travel: the agent gets a fixed whitelist, never the launching session's
variables, and its HOME is the run's own folder, so transcripts and the guardrail log stay per-run.
"""
from __future__ import annotations


# The fixed environment every agent run gets, and nothing else: no CLAUDE* variable of the launching session, no effort, no session id.
KEEP = ("PATH", "HOME", "TMPDIR", "XDG_CACHE_HOME", "CLAUDE_CODE_TMPDIR", "CLAUDE_CODE_OAUTH_TOKEN",
        "ZEPHYR_BASE", "ZEPHYR_TOOLCHAIN_VARIANT", "BASH_DEFAULT_TIMEOUT_MS", "BASH_MAX_TIMEOUT_MS",
        "CBM_CACHE_DIR", "DEVKB_GUARDRAIL_KEEP", "PYTHONPATH", "LANG", "LC_ALL")


def agent_env(env: dict) -> dict:
    """`env` reduced to the whitelist: the launching session's variables never reach the agent."""
    return {k: v for k, v in env.items() if k in KEEP}


def container_settings() -> dict:
    """Passed with `claude --settings` inside the container: the container is the boundary, so Claude Code's own bubblewrap is off
    (a nested sandbox fails under this host's AppArmor/user-namespace policy); the file tools stay held to the working directory."""
    return {"sandbox": {"enabled": False}, "permissions": {"blockWritesOutsideWorkingDirectories": True}}
