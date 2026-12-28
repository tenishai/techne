#!/bin/sh
# The image's entrypoint: the MCP server over stdio.
#
# Rows get their vectors from `techne vectors backfill`. Installed techne runs that from
# a SessionStart hook; the image has no hooks, so it runs here, once per container start.
# In the background, because a large store must not delay the server, and never on stdout,
# which carries JSON-RPC. A store that doesn't exist yet has nothing to embed.
set -eu

if [ -f "${TECHNE_HOME:-$HOME/.techne}/techne.db" ]; then
  techne vectors backfill --no-download </dev/null >/dev/null &
fi
exec python -m techne.mcp_server "$@"
