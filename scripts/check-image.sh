#!/usr/bin/env bash
# Smoke-check a techne container image (release.yml, issue #1427).
#
#   scripts/check-image.sh IMAGE VERSION [ARCH]
#
# Passes when the image runs on ARCH (uname -m, if given), `techne --version`
# reports VERSION, and the MCP server, the image's entrypoint, answers a JSON-RPC
# `initialize` on stdin with serverInfo.name "techne", the embedding model loads with no
# network and tells an unrelated text from a paraphrase, and starting the image on a store
# embeds its rows without writing to stdout.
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
# A broken model can raise no error and still return the same vector for every text past
# some length, so the texts are long, but within the length the model reads (issue 1485).
docker run --rm --network none --entrypoint python "$image" -c '
import sys
import numpy as np
from techne.core.embeddings import _get_embedding_model

ORIGINAL = """
The harbour office opens at six in the morning, when the first fishing boats come back with
their catch. The clerk weighs every crate, writes the weight and the name of the boat in a
ledger, and hangs a numbered tag on the crate. Buyers from the town walk along the quay, look at
the fish, and make their offers before eight. When the bell rings, the highest offer for each
crate wins, and the clerk writes the price beside the weight. The crews are paid at noon, after
the office has taken its share for the upkeep of the pier and the lights. On stormy days no
boats go out, the scales stay covered, and the clerk spends the morning checking the sums of the
week before.
"""
PARAPHRASE = """
Fishing crews return to the port at dawn, and an official at the dock records how heavy each box
of fish is and which vessel it came from. Every box gets a label with a number. Merchants stroll
beside the water, inspect the catch and bid on it during the next two hours. A bell ends the
bidding, each box goes to whoever bid most, and the official notes the amount paid. The
fishermen get their money at midday, once a cut has been kept back to maintain the dock and its
lamps. In bad weather the fleet stays in port, nothing is weighed, and the official goes over
the accounts from the week before.
"""
UNRELATED = """
A compiler reads the source text of a program and turns it into a tree that shows how the
statements fit together. It checks that each variable has a type and that every function is
called with the right arguments. Next it rewrites the tree into a simpler form, removes work
whose result is never used, and moves constant expressions out of loops. The last stage chooses
machine instructions, decides which values live in registers, and writes an object file. A
linker then joins the object files with the libraries they need. If a symbol is missing or
defined twice, the linker stops with an error, and the programmer has to find the module that
caused it before the build can finish.
"""

texts = [" ".join(t.split()) for t in (ORIGINAL, PARAPHRASE, UNRELATED)]
vectors = np.stack(list(_get_embedding_model(allow_download=False).embed(texts)))
print(f"embedding model loads offline, {vectors.shape[1]} dimensions")
vectors = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)
near, far = float(vectors[0] @ vectors[1]), float(vectors[0] @ vectors[2])
print(f"similarity to a paraphrase {near:.2f}, to an unrelated text {far:.2f}")
# The gap matters: random vectors would put the paraphrase nearer half the time.
# Written so that a NaN fails.
if not (far < 0.9 and near - far > 0.3):
    sys.exit("the embedding model does not tell the texts apart")
' || fail "the embedding model does not load without a network, or returns wrong vectors"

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
