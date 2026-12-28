#!/bin/sh
# The image's entrypoint: the MCP server over stdio.
#
# Rows get their vectors from `techne vectors backfill`. Installed techne runs that from
# a SessionStart hook; the image has no hooks, so it runs here, at each start on an existing store.
# In the background, because a large store must not delay the server, and never on stdout,
# which carries JSON-RPC. A store that doesn't exist yet has nothing to embed; techne's
# own config says where it is, since TECHNE_HOME and config.yaml can both move it.
set -eu

{
  if python -c 'import sys; from techne.config import Config; sys.exit(not Config.load().db_path.exists())'; then
    techne vectors backfill --no-download
  fi
} </dev/null >/dev/null &
exec python -m techne.mcp_server "$@"
