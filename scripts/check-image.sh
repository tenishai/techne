#!/usr/bin/env bash
# Smoke-check a techne container image (release.yml, issue #1427).
#
#   scripts/check-image.sh IMAGE VERSION [ARCH]
#
# Passes when the image runs on ARCH (uname -m, if given), `techne --version`
# reports VERSION, and the MCP server, the image's entrypoint, answers a JSON-RPC
# `initialize` on stdin with serverInfo.name "techne", the embedding model loads with no
# network, and starting the image on a store embeds its rows without writing to stdout.
# Exits non-zero, with an ::error:: line for Actions, on the first check that fails.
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

# A stored row gets its vector when a container starts on that store, in the background,
# and nothing but the MCP server may write to stdout.
volume="$(docker volume create)"
container=""
cleanup() {
  [ -z "$container" ] || docker rm -f "$container" >/dev/null
  docker volume rm "$volume" >/dev/null
}
trap cleanup EXIT
docker run --rm --network none -v "$volume:/root/.techne" --entrypoint python "$image" -c '
from techne.config import Config
from techne.core.database import init_db
from techne.core.knowledge import store
path = Config.load().db_path
init_db(path).close()
store(path, "The release check stored this row.", type="fact", confidence="high")
' || fail "could not store a row"
container="$(docker run -d -i --network none -v "$volume:/root/.techne" "$image")"
status=""
for _ in $(seq 30); do
  status="$(docker exec "$container" techne vectors status 2>&1 || true)"
  case "$status" in *"knowledge_vec: 1 row(s)"*) break ;; esac
  sleep 2
done
case "$status" in
  *"knowledge_vec: 1 row(s)"*) ;;
  *) fail "a container started on a store did not embed its row: $status" ;;
esac
[ -z "$(docker logs "$container" 2>/dev/null)" ] || fail "the entrypoint wrote to stdout, which carries JSON-RPC"
echo "a container started on a store embeds its rows"
