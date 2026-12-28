#!/usr/bin/env bash
# Smoke-check a techne container image (release.yml, issue #1427).
#
#   scripts/check-image.sh IMAGE VERSION [ARCH]
#
# Passes when the image runs on ARCH (uname -m, if given), `techne --version`
# reports VERSION, and the MCP server, the image's entrypoint, answers a JSON-RPC
# `initialize` on stdin with serverInfo.name "techne", and the embedding model loads
# with no network. Exits non-zero, with an
# ::error:: line for Actions, on the first check that fails.
set -euo pipefail

image="${1:?usage: check-image.sh IMAGE VERSION [ARCH]}"
version="${2:?usage: check-image.sh IMAGE VERSION [ARCH]}"
arch="${3:-}"

fail() { echo "::error::$image: $*"; exit 1; }

if [ -n "$arch" ]; then
  got="$(docker run --rm --entrypoint uname "$image" -m)"
  [ "$got" = "$arch" ] || fail "runs as $got, not $arch"
  echo "runs as $got"
fi

# `techne --version` prints "techne, version 0.20.0 (checkout)": the build word
# after the version is expected, so match the version as a whole word.
line="$(docker run --rm --entrypoint techne "$image" --version)"
echo "$line"
case "$line" in
  "techne, version $version" | "techne, version $version "* | "techne, version $version+"*) ;;
  *) fail "reports '$line', expected version $version" ;;
esac

init='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"release-check","version":"0"}}}'
reply="$(printf '%s\n' "$init" | docker run -i --rm "$image" | head -n 1)"
name="$(printf '%s' "$reply" | jq -r '.result.serverInfo.name // empty' 2>/dev/null || true)"
[ "$name" = techne ] || fail "MCP initialize got no techne serverInfo; reply: ${reply:0:300}"
echo "MCP initialize answered by $(printf '%s' "$reply" | jq -c .result.serverInfo)"

# --network none: a model that is not in the image must fail here, not be downloaded.
docker run --rm --network none --entrypoint python "$image" -c '
from techne.core.embeddings import _get_embedding_model
vec = next(iter(_get_embedding_model(allow_download=False).embed(["check"])))
print(f"embedding model loads offline, {len(vec)} dimensions")
' || fail "the embedding model does not load without a network"
