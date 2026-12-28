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

# The embedding model, in its own stage so that a release which changes only techne
# reuses this layer, and built once because the files are the same on every architecture.
# Nothing downloads the model at recall time, so without it search matches words only.
# The model is the fastembed default in techne/core/embeddings.py; scripts/check-image.sh
# loads it with no network and fails if the two drift apart.
FROM --platform=$BUILDPLATFORM ghcr.io/tenishai/tenish-base:py314@sha256:97bf834cd3e98c31ba0d55ce902f133353bf6615f965941f8979f9ee52ed396c AS model
RUN pip install --no-cache-dir fastembed \
    && python -c "from fastembed import TextEmbedding; TextEmbedding('sentence-transformers/all-MiniLM-L6-v2', cache_dir='/model')"

# The base tenish services are moving to (tenishai/tenish-base): Python 3.14 and current Debian
# patches, rebuilt every Monday. It carries the patches, so nothing is upgraded here;
# Dependabot bumps the digest every month. Before a tag, docs/releasing.md step 6 scans
# the image; if an OS package has a fix by then, bump the digest by hand. After the tag it
# is too late: a rebuild gets the same base, so the fix needs a new version.
FROM ghcr.io/tenishai/tenish-base:py314@sha256:97bf834cd3e98c31ba0d55ce902f133353bf6615f965941f8979f9ee52ed396c

WORKDIR /app

COPY --from=model --link /model /root/.cache/fastembed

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
ENTRYPOINT ["/app/scripts/docker-entrypoint.sh"]
