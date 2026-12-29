# Installing techne

Every way to install it, the extras, the container image and what to run after an upgrade.

## Run techne

On Debian/Ubuntu, `venv` isn't preinstalled: `sudo apt update && sudo apt install python3-venv`.

```bash
git clone https://github.com/tenishai/techne.git
cd techne
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
techne init
```

> **Just want to _run_ techne, not develop it?** Install the release from PyPI — no
> clone, non-editable, and the Claude Code hook launcher repairs itself on most
> interpreter changes:
>
> On Debian/Ubuntu, `pipx` isn't preinstalled: `sudo apt update && sudo apt install pipx` (macOS: `brew install pipx`).
>
> ```bash
> pipx install "tenish-techne[recommended]"
> pipx ensurepath
> ```
>
> Now open a new shell. `pipx` puts `techne` in `~/.local/bin`, which is not on PATH in
> the shell you ran `ensurepath` from, so `techne init` there fails with `command not found`.
> In the new shell:
>
> ```bash
> techne init
> ```
>
> **The PyPI name is `tenish-techne`.** The package named `techne` is a different project;
> `pip install techne` gets you that one. It declares none of the extras below, so pip only
> warns about them and installs nothing extra.
>
> `[recommended]` pulls semantic recall + `pip-audit` (`vectors` + `security`). techne does not call `pip-audit` itself; it is there for `shell_guard.audit_install`, a helper you can import.
> With a vectors backend installed, `techne init` downloads the embedding model once (59 to
> 87 MB depending on the backend, then cached) so search is semantic from the first session; `--no-vectors` skips it.
> Drop it for a **core-only** install, or swap in any other set — see the
> [extras matrix](#extras--what-to-install) for the full possibility space.
>
> **Semantic recall needs a Python whose `sqlite3` can load extensions.** The python.org
> and Apple system builds can't, and pipx uses the Python it was installed with. Pick
> another with `pipx install --python <path-to-python> ...`, or use
> `uv tool install --managed-python ...`; `techne init` says which case you are in.
>
> Upgrade later with `pipx install --force "tenish-techne[recommended]"`
> (a plain `pipx install` on an already-installed techne refuses without `--force`).
>
> **Upgrading from 0.18.1 or earlier:** the distribution was renamed from `techne` to
> `tenish-techne` in 0.18.2 (the `techne` command and import are unchanged). pipx keeps
> the old `techne` environment and its `techne` command, so remove it first, then
> install, then re-run `techne init` so the hooks point at the new interpreter:
> `pipx uninstall techne`, the install line above, `techne init`.
>
> **An upgrade replaces the code and nothing else. Run these afterwards:**
>
> ```sh
> techne init              # ONLY init writes the SessionStart hook chain — an upgrade
>                          #   leaves whatever chain was written last. It also rewrites a
>                          #   0.17-or-earlier config.yaml to the sparse form, downloads
>                          #   the embedding model and embeds what is stored, and
>                          #   refreshes the bundled skills, so the next line is
>                          #   belt-and-braces.
> techne skills install    # for anyone who skipped init (or passed `--no-skills`)
> techne agents install    # SAME flag, separate command — `--no-skills` skips the research
>                          #   sandbox too, and `skills install` does not bring it back
> ```
>
> Run `techne init` **before you change any config key.** A `config.yaml` written by 0.17.0
> or earlier pinned every key; until init rewrites it, each load un-pins any value that was
> once a default, so a `false` you type there may not take effect. `techne doctor` and the
> session-start banner name every such key. See [Configuration](configuration.md#configuration).
>
> The third line is not belt-and-braces the way the second is. `techne guide investigating`
> tells an agent to do its web research inside the `research-readonly` sandbox — a
> definition with WebFetch and WebSearch and nothing else. Without the file that
> instruction is unenforceable: the agent reaches for a general research agent, which has a
> shell, and one that can both read attacker-controlled pages and write to the pattern
> store is one injection away from writing whatever a page tells it to. `techne agents
> status` reports each definition as unchanged / edited / **widened** / absent, and
> `widened` is called out separately from `edited` because a sandbox that gained tools is
> the failure that matters.
>
> `techne init` reports the embedding step as `Semantic recall ready: embedded N stored
> row(s).` Run `techne vectors backfill` yourself only if init printed a download failure
> instead, or you passed `--no-vectors`. That run worked only if it printed a JSON counts
> block. A `vector search unavailable` line means it embedded nothing and exited 0 — run
> `techne vectors status` to see whether a backend resolved at all, then re-run
> `techne vectors backfill` somewhere the model cache can be fetched. The bare command
> downloads by default; only the SessionStart hook and the container image's entrypoint pass `--no-download`. See the
> CHANGELOG's Upgrading section.
>
> **If you ever ran `techne init --posture observe` (or `--posture spool-primary`), pass it
> again.** `--posture` defaults to `auto` and `init` re-resolves it every run, so a bare
> `init` can flip a posture you chose — in either direction. It is machine-wide, and `init`
> reports the resolved state rather than announcing a change.
> The `git clone` + `pip install -e .` flow above is for **developing** techne (live local edits).

> **Bundled procedures.** `techne init` also installs two operator procedures as slash
> commands: **`/self-care`** (hygiene pass — sweep the outbox, prune backups and snapshots,
> drain the rails, reclaim disk) and **`/techne-promote`** (turn accumulated observations
> into reviewed knowledge without an API key). They ship *with* techne rather than from a
> skills marketplace because they drive its CLI and know the store layout of the version
> they came with — a procedure written for 0.12 can be wrong for 0.15. `techne skills status`
> shows what you have; a copy you have edited is reported, never silently overwritten.
> A copy that matches an earlier release byte for byte is recognised as unedited, so
> `techne skills install` refreshes it rather than keeping it as yours (#1072).
>
> init also installs two research stubs as Claude Code skills, **`investigate-url`** and
> **`survey-field`**, in `~/.claude/skills/<name>/SKILL.md`. Each holds one line that loads
> the matching bundled guide (`techne guide investigating` / `techne guide surveying`), so
> the procedure lives in one place and the stub cannot drift from it (#1040).
> Install without any of them via `techne init --no-skills`.

## Install from a clone

techne is in alpha. It is on PyPI as `tenish-techne` (the PyPI name `techne` belongs to an
unrelated project); to run it, use the `pipx install` above. The steps below install from a
clone, for developing techne.

**Requires:** Python 3.11+, git. CI runs the suite on 3.12, 3.13 and 3.14 for pull requests
and main, and the vector eval on 3.14; 3.11 is supported but not in CI.

Use a virtual environment — required on Debian/Ubuntu (PEP 668), recommended everywhere else.
On Debian/Ubuntu, `venv` isn't preinstalled: `sudo apt update && sudo apt install python3-venv`.

```bash
git clone https://github.com/tenishai/techne.git
cd techne
python3 -m venv .venv && source .venv/bin/activate
pip install -e .          # core only
techne init
```

You can run `techne init` before Claude Code is installed. It registers the hooks, skills
and MCP server anyway and prints `Claude Code not found; techne's hooks are registered and
take effect when you install it`, so installing Claude Code later needs no second init. For
no Claude Code integration at all, run `techne init --platform standalone`.

If no embedding backend is installed, init's closing lines give the command that adds
semantic recall, matched to how techne was installed: `pip install -e ".[recommended]"` in
the checkout for an editable install, `uv tool install --force` for a uv tool, that venv's
own pip for any other venv, and `pipx install --force` otherwise (#1124). `techne
capabilities` prints the same command.

## Extras — what to install

Everything past core is an opt-in extra. Nothing here is required — core (capture, FTS
recall, threads, knowledge, identity) runs standalone, and every extra **degrades
gracefully** when absent (vector search returns empty, the `shell_guard.audit_install`
helper allows an install unaudited, `watch`/`codex` subcommands are unavailable). Pick deliberately — this is the complete option space.

| Install                 | Enables                                                        | Pulls                                              | Reach for it when |
|-------------------------|---------------------------------------------------------------|----------------------------------------------------|-------------------|
| `.`                     | Core: capture, FTS5 recall, threads, knowledge, identity      | `click`, `pyyaml`, `structlog` (lightweight)       | Always — the baseline. |
| `.[vectors]`            | Semantic (vector) recall alongside FTS                        | `sqlite-vec`, `numpy`, + `fastembed` (not on Python 3.14 on a Mac), + `model2vec` (py≥3.14) | You want similarity search, not just keyword match. |
| `.[security]`           | `pip-audit` for `shell_guard.audit_install`, a standalone helper techne does not call (nothing in techne runs shell commands through it) | `pip-audit`                                         | You import `techne.security.shell_guard` in your own code and want its CVE audit (fails open without). techne itself does not need it. |
| `.[watch]`              | `techne watch <dir>` — continuous filesystem-change ingest    | `watchdog`                                          | You want a background daemon ingesting file changes (vs per-session hook capture). |
| `.[llm]`                | Operator-model path for autonomous/headless reflect/consolidate | `litellm`                                        | Running headless/autonomous loops that can't use the agent's own model. |
| `.[codex]`              | `techne codex index <repo>` — Tree-sitter code graph (experimental) | `tree-sitter`, `tree-sitter-python`, `tree-sitter-typescript`, `tree-sitter-go`, `watchdog` | Indexing a repo's symbols/edges for reachability/blast-radius queries. |
| `.[rerank]`             | Opt-in cross-encoder reranking for architect search (`architect.rerank: minilm`) | `numpy`, `safetensors`, `tokenizers`, `huggingface_hub`; the 91 MB model downloads on first use | Architect search should rank by how well a pattern answers the query; ~5.6 s per search on one core (measured 2026-11-23: 5.4 to 5.8 s warm to rerank 20 patterns that each fill 512 tokens, `OPENBLAS_NUM_THREADS=1`, Python 3.13 on Linux; the first search in a process also loads the model). |
| **`.[recommended]`**    | **`vectors` + `security`** as one bundle                      | union of those two                                 | **The blessed default** — semantic recall + `pip-audit` (an unused-by-techne helper dependency), skipping situational/experimental deps. |
| `.[dev]`                | Test/lint toolchain                                            | `pytest`, `pytest-cov`, `pytest-xdist`, `ruff`, `litellm`        | Developing techne itself. |

Combine freely — extras compose: `pip install -e ".[vectors,watch,llm]"`. For a
non-editable install from PyPI, name the extras on the distribution:
`pipx install "tenish-techne[recommended]"`, or `pipx install "tenish-techne[recommended]==0.22.0"` to pin a release.

**Alpine (musl) note:** `[vectors]` does not install on Alpine on any Python version, because `sqlite-vec` publishes no musl wheel and no source package. Use a Debian-based image such as `python:3.14-slim`, or install without the extra for full-text search only.

**Python 3.14 note:** `techne` auto-selects `model2vec` (a numpy-only static embedding backend, no onnxruntime/torch) on 3.14+ and `fastembed` below it. On Linux and Windows the extra installs both on 3.14, so `search.embedding_backend: fastembed` works there too. On a Mac it installs `model2vec` alone, because `onnxruntime`, which `fastembed` needs, has no 3.14 wheel for Intel Macs or for macOS before 14; on Apple Silicon with macOS 14 or later you can add it with `pip install fastembed`. FTS5 search works fully on every supported Python (3.11+); vector search works via whichever backend is available.

**Upgrading an existing `[vectors]` DB to Python 3.14:** switching interpreters swaps the active embedding backend (fastembed/MiniLM-384 → model2vec/potion-256) — the two are not comparable vector spaces, so existing embeddings are dropped on next backfill. Until then search matches words only; while the backfill runs, semantic search covers only the rows embedded so far. Run `techne vectors status` to check, then `techne vectors backfill` to restore the vector channel.

**The backend is your choice, not just the interpreter's.** Auto-selection is a default, not a constraint — set it explicitly and it wins on any Python:

```yaml
search:
  embedding_backend: model2vec   # or: fastembed   ("" = auto-select, the default)
  embedding_model: ""            # optional; defaults per backend
```

An image or service can set `TECHNE_DEFAULT_EMBEDDING_BACKEND` to `fastembed` or `model2vec` instead. It replaces auto-selection, and a value in `config.yaml` still wins over it. techne's own container image sets it to `fastembed`.

`model2vec` works on **every supported Python (3.11+)**, not only 3.14 — the `<3.14` fastembed default exists because `onnxruntime` had no 3.14 wheel at the time, which is a fact about *onnxruntime*, not a judgment that fastembed is better below it. Verified 2026-08-17: `model2vec` 0.9.0 installs and runs on 3.13.

**It costs disk, and the difference is large.** Measured 2026-11-23 at `10e5b61` (the 0.19.1 release plus the unreleased changes), each in a fresh `python -m venv` with `pip install ".[recommended]"`, sizes from `du -sm` (MiB) on Linux with uv-managed CPython, with pip's own ~13 MB counted (an earlier run at `d10cf4a` on a `python:3.x-bookworm` image gave 267 MB for fastembed):

| backend | install | why |
|---|---|---|
| `fastembed` (py<3.14 default; measured on 3.13, fastembed 0.9.1) | **266 MB** | `onnxruntime` 78M + `numpy` 43M (+ 23M `numpy.libs`) + `pillow.libs` 15M + `tokenizers` 12M + `hf_xet` 11M |
| `model2vec` (py3.14 default; measured on 3.14, model2vec 0.9.0) | **172 MB** | numpy-only static embeddings; no onnxruntime, no PIL; `numpy` 43M (+ 23M `numpy.libs`) + `tokenizers` 12M + `hf_xet` 11M |

fastembed no longer pulls in `sympy` (it was 72 MB in the v0.15.0 measurement, 290 MB). The model2vec row was 85 MB in the v0.14.0 measurement; that figure did not reproduce and is gone. The two rows differ in interpreter as well as backend, since each is its backend's default interpreter, so read the gap as the cost of the stock install on each, not as a clean backend-versus-backend comparison.

The model files come on top, in each backend's model cache: 87 MB for fastembed's `all-MiniLM-L6-v2` (ONNX), 59 MB for model2vec's `potion-base-8M`.

The techne wheel itself is **1.3 MB** (`pip wheel --no-deps`); effectively all of the difference between the two installs is the embedding backend's dependency tree.

**Choosing `model2vec` on py<3.14 is a real decision with a real cost:** it is 256-d against fastembed's 384-d, so the same "not comparable vector spaces" warning above applies — an existing store must be re-embedded (`techne vectors backfill`), and until then search matches words only. Set it before you build up a vector channel, or budget for the re-embed. On a fresh install it is free.

Note the smaller model was chosen on merit rather than only availability: `potion-base-8M` (256-d) measured *better* than `potion-retrieval-32M` (512-d) for natural-language paraphrase queries, which is how recall is actually used.

`embedding_backend: ""` means **auto-select (or `TECHNE_DEFAULT_EMBEDDING_BACKEND`, if set), not disabled** — so read the live backend from `techne vectors status` rather than inferring it from an empty config value.

## Container image

From 0.21.0 every release also publishes `ghcr.io/tenishai/techne:vX.Y.Z` (and the
commit's short sha) for linux/amd64 and linux/arm64. It pulls without a login, and there
is no `latest` tag, so name the version. The image runs the MCP server over stdio with the
`[vectors]` extra and keeps its store in `/root/.techne`; mount a volume there, or the
store is deleted with the container:

```bash
docker run -i --rm -v techne-home:/root/.techne ghcr.io/tenishai/techne:v0.22.0
# the CLI, against the same store:
docker run --rm -v techne-home:/root/.techne --entrypoint techne \
  ghcr.io/tenishai/techne:v0.22.0 architect search "memory"
```

The image includes the fastembed model, so search by meaning needs no download. Each time
the container starts it embeds the rows that have no vectors yet, in the background, so a
new row is found by meaning from the next start and by its words at once. Images up to
0.22.0 did neither; the first start of a newer one catches up on their rows.

The image registers no hooks. Capture and per-turn recall need techne installed where
Claude Code runs (the `pipx` path above).
