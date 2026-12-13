# Zbench agent image (#451): every agent run and every hidden check happens
# inside a container built from this file, so agent-written code never executes
# on the host. Base is Ubuntu 26.04 to match the host python (3.14): the RUN
# directory's virtualenvs are bind-mounted read-only and their bin/python
# symlinks point at /usr/bin/python3.14, which this image provides.
FROM ubuntu:26.04

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        git \
        build-essential \
        cmake \
        ninja-build \
        python3 \
        python3-venv \
        device-tree-compiler \
        diffutils \
    && rm -rf /var/lib/apt/lists/*

# The harness runs the container as the invoking user (--user uid:gid) so every
# file a run creates stays user-owned on the host. No entrypoint: the harness
# passes the full command (claude ... or cmake/ninja ...) itself.