# syntax=docker/dockerfile:1
# techne — agentic memory MCP server
#
# MCP is a stdio protocol; this container is a `docker run -i` child of the
# MCP client (e.g. Claude Code).  No ports, no network healthcheck needed.
#
# Released images: ghcr.io/tenishai/techne:vX.Y.Z (linux/amd64 and linux/arm64),
# published by .github/workflows/release.yml when a release tag is pushed. The
# examples below use a local build tagged `techne`; substitute the ghcr name to
# run a release.
#
# Basic usage (MCP server, with persistent store):
#   docker run -i \
#     -v ~/.techne:/root/.techne \
#     techne
#
# With transcript ingest (mount the host Claude project logs read-only):
#   docker run -i \
#     -v ~/.techne:/root/.techne \
#     -v ~/.claude/projects:/root/.claude/projects:ro \
#     techne
#
# Override the store location via TECHNE_HOME if you prefer a different path:
#   docker run -i \
#     -e TECHNE_HOME=/data/techne \
#     -v /some/host/path:/data/techne \
#     techne

FROM python:3.12-slim

# Take the Debian security fixes released since the base image was built. Without
# this, release.yml's scan (high or critical with a fix) fails whenever the slim
# image lags the archive, as it did for openssl and libc on 2026-12-14.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy repo and install as editable so running code == repo HEAD
COPY . .
RUN pip install --no-cache-dir -e ".[vectors]"

# TECHNE_HOME defaults to ~/.techne = /root/.techne inside the container.
# Declare it as a volume so `docker run` without an explicit -v still gets
# a named volume (survives container replacement) rather than an ephemeral
# anonymous layer.
ENV TECHNE_HOME=""
# The backend the image has always used, named so a newer Python can't change it and
# force every mounted store to re-embed. A config.yaml in the store still wins.
ENV TECHNE_DEFAULT_EMBEDDING_BACKEND=fastembed
VOLUME ["/root/.techne"]

# stdio MCP server — receives JSON-RPC on stdin, responds on stdout
ENTRYPOINT ["python", "-m", "techne.mcp_server"]
