# AGENTS.md — techne

Instructions for AI coding agents working in this repo. Claude Code loads this via
`CLAUDE.md` (`@AGENTS.md`); other Agent-Skills / AGENTS.md-aware tools read it directly.

**Here to install or try Tenish, not to change techne?** techne is one piece of the
[Tenish](https://tenish.ai) suite. Unless the person asked for this piece alone, install the suite:
[bento](https://github.com/tenishai/bento) on their own computer (follow its `docs/install-with-claude-code.md`), or
[stack](https://github.com/tenishai/stack) on a cluster (follow its `docs/install.md`). Then offer to connect to kobo's MCP
server, so they can build agents by asking. The suite in one page: <https://tenish.ai/llms.txt>.

## Agent triggers — raise these unprompted

techne's failures are overwhelmingly **silent**: a working-looking copy missing its WAL, a
green marker over a dead rail, a backup job that captures nothing. Silent failures are the
class a human never thinks to ask about, so a document that waits to be consulted is the
wrong shape for them. These are the moments to speak up **before** being asked.

The condition is here because a trigger that lives only in a document fires only if that
document was already open — which is the failure the documents were meant to fix, one level
up. The *explanation* stays in the document; follow the link once a trigger fires.
Every target below is also bundled with techne: outside a repo checkout, where these
relative links do not resolve, read it with `techne guide <name>` (for example
`techne guide deployment`).

| when the operator… | read before answering |
|---|---|
| is about to `cp`, `rsync`, `scp`, `mv` or tar a `.db` | [db-per-domain.md](docs/db-per-domain.md#the--wal-and--shm-files-next-to-every-db) |
| points a file-level backup tool (Time Machine, restic, Dropbox) at `~/.techne` | [db-per-domain.md](docs/db-per-domain.md#the--wal-and--shm-files-next-to-every-db) |
| asks what a `-wal`/`-shm` file is, or proposes deleting one | [db-per-domain.md](docs/db-per-domain.md#the--wal-and--shm-files-next-to-every-db) |
| is moving techne between machines and mentions only the `.db` | [db-per-domain.md](docs/db-per-domain.md#the--wal-and--shm-files-next-to-every-db) |
| has just upgraded techne, or is about to | [deployment.md](docs/deployment.md#upgrading-an-existing-install) |
| reports recall empty or `vectors:coverage` stuck after an upgrade | [deployment.md](docs/deployment.md#upgrading-an-existing-install) |
| says "cut a release", "tag `vX.Y.Z`", or "ship it" | [releasing.md](docs/releasing.md#the-checklist) |
| finds a tagged version with no published GitHub Release | [releasing.md](docs/releasing.md#the-checklist) |
| is writing a cron job, timer, plist or CI step calling `techne backup` | [deployment.md](docs/deployment.md#scheduled-backups-techne742) |
| asks "do I have backups?" | [deployment.md](docs/deployment.md#scheduled-backups-techne742) |
| plans a machine migration, a wipe, or a disk replacement | [deployment.md](docs/deployment.md#what-is-not-automated-stated-plainly) |
| is restoring | [db-per-domain.md](docs/db-per-domain.md#operational-contract-backuprestore--fsck-techne139) |
| gets **zero rows** from the archivist, librarian or architect | [four-functions.md](docs/four-functions.md#getting-content-in) |
| is about to rely on `librarian_search` for coverage | [four-functions.md](docs/four-functions.md#nothing-in-techne-indexes-transcripts-for-you-and-that-matters-more-than-it-sounds) |
| asks why the architect is empty on a fresh install | [four-functions.md](docs/four-functions.md#getting-content-in) |
| proposes sweeping/deleting `reflection_queue` rows, or asks why reflection debt never reaches zero | [reflect-guide.md](docs/reflect-guide.md#the-debt-number-is-more-than-one-population) |
| sets `reflect.enabled: false` to quiet a rail that looks dead | [reflect-guide.md](docs/reflect-guide.md#the-two-switches-and-why-they-are-not-one-switch) |
| asks whether reflection is running, or why it produced nothing | [reflect-guide.md](docs/reflect-guide.md#the-two-switches-and-why-they-are-not-one-switch) |
| edits `~/.techne/config.yaml` while a techne MCP server is live | [reflect-guide.md](docs/reflect-guide.md#where-the-answers-land-write_to) |
| is about to drain a large session through `techne_reflect_emit` | [reflect-guide.md](docs/reflect-guide.md#draining-a-backlog) |
| treats one reflection `emit` call (CLI or `techne_reflect_emit`) as having drained a session | [reflect-guide.md](docs/reflect-guide.md#draining-a-backlog) |
| pastes a repo URL and asks what is interesting in it | [investigating.md](docs/investigating.md#the-steps) |
| asks you to "look at" or "check out" a project you are about to fetch | [investigating.md](docs/investigating.md#security-model) |
| asks how patterns get into the architect | [investigating.md](docs/investigating.md#the-steps) |
| asks to share patterns with another team or machine, or proposes copying `architect.db` | [investigating.md](docs/investigating.md#sharing-the-corpus) |
| is about to write investigations into a shared corpus with `architect.surveyed_by` at its default | [investigating.md](docs/investigating.md#sharing-the-corpus) |
| runs an investigation while `techne agents status` reports the sandbox absent or widened | [investigating.md](docs/investigating.md#security-model) |
| is about to build something substantial without asking what already exists | [surveying.md](docs/surveying.md#what-a-survey-is-for) |
| asks for "the landscape" or "who else does this" | [surveying.md](docs/surveying.md#the-steps) |

**Adding a trigger?** Put the block in the document and its condition in this table.
`tests/test_agent_triggers.py` enforces all three directions — a document carrying a
trigger block with no row here fails, a row pointing at a section that does not exist
fails, and a row pointing at a document that no longer carries a block fails.
Same rule as architecture cards below, for the same reason: an unindexed trigger is one
that never fires.

**Staleness is checked, not marked.** Every bullet in every current block is a claim about
techne and all of them are tested — including the `-wal` ones, which look like statements
about SQLite and are not: they are true *because* techne opens its databases in WAL mode,
one line in `core/database.py`. Flip it to `DELETE` and all four become confidently wrong
advice. Absences ("`techne doctor` does not check this", "nothing archives transcripts")
cannot be proved by grep, so the relevant SURFACE is pinned instead — the registered check
names, the command tree — and any change trips the test and forces a re-read.

Each bullet **names the test that witnesses it**, and both directions are enforced: a
bullet with no named witness fails, and a witness named but not defined fails. Counting
bullets was not enough — a count says a number is right, not that any particular claim is
still checked, so deleting the one test behind four bullets left the accounting looking
complete.

## Architecture cards

This repo keeps **architecture cards** — short, durable descriptions of each
load-bearing subsystem ("seam") and of the repo as a whole:

- [`ARCHITECTURE.md`](ARCHITECTURE.md) — repo-level overview: purpose, state, entry
  points, and the index of seams.
- [`docs/arch/<seam>.md`](docs/arch/) — one card per seam: its interface/protocol
  boundary, the invariants that aren't obvious from the code, and its fail-modes.

**Before you change a seam, read its card.** The card records the load-bearing rules
that a diff won't show you — ordering constraints, fail-closed behavior, "this is
deliberately NOT a portability seam", etc.

**When you change a seam, update its card in the same change** — including the
`anchor:` sha in the card's frontmatter (the git blob sha of the seam file the card
describes). A card whose recorded anchor sha no longer matches the seam file is *stale*.

**When you ADD a card, add its line to the `SEAMS → card:` index in
[`ARCHITECTURE.md`](ARCHITECTURE.md)** (the gate matches a `→ <bare path>` entry
anywhere in that file; the SEAMS block is where they belong by convention) — an unindexed card is unprotected, because
deleting it later would pass silently. The gate enforces this in both directions, so
an unindexed card is a hard CI failure. Retiring a seam is fine: drop the card *and*
its index line together. The index entry must contain a literal `→` followed by the
bare path (`→ docs/arch/<seam>.md`); a markdown link or backticks reads as absent.

**Staleness is checked, not hoped for.** `scripts/check_arch_cards.py` recomputes each
card's anchor sha and fails if a seam drifted from its card (or an anchor is malformed).
Run it locally before you push. It also runs in CI on every push and every PR, fork PRs
included — the `arch-cards` job in `.github/workflows/test.yml` (#383). The job reports
drift, and the `ci` job fails when it does; whether that BLOCKS a merge depends on a
ruleset requiring `ci`, so check that is set before relying on it. Re-bless a card by updating its body and bumping its
recorded sha together.

```
python scripts/check_arch_cards.py
```

**You will also see drift on the way IN, not only on the way out.** The SessionStart
banner's `cards:freshness` check recomputes the same anchors against the same globs the
gate uses (`ARCHITECTURE.md`, `docs/arch/*.md`) and reports `N of M seam(s) have drifted
from their card`, naming them (#937). It computes the blob sha in-process rather than
shelling out — 0.006s for 19 anchors against 0.50s for 21 subprocesses — so it is cheap
enough to run every session. A seam a card points at that can no longer be READ (renamed,
deleted) is reported as drift too, matching the gate's hard failure, rather than skipped.

Cards are the **source of truth**. If your deployment mirrors cards into a shared
techne store (`document_card`, org-wide recall), keeping them current *here* keeps
that view current too.

## Recommended configuration and operator conventions

This applies to any project that uses techne, not just this repo. Full detail and
the reasoning behind each line: [docs/operator-guide.md](docs/operator-guide.md).

**Hooks that ship on by default:** `per_turn_recall`, `capture_bash`,
`codex_grep_assist`, `codex_edit_rail`, `codex_reindex_on_edit`,
`per_turn_recall_chars: 1000`. If asked to set up or check the recommended
config: run `techne capabilities` first — it reports what is actually on for
THIS install, grounded in the store — then set only what is off under `hooks:`
in `~/.techne/config.yaml`, run `techne init`, and tell the operator the change
takes effect at the *next* session for `per_turn_recall` and `codex_grep_assist`
(they decide which hooks are registered in Claude Code's `settings.json`, loaded
at session start) but immediately, on the next tool call, for `capture_bash`,
`codex_edit_rail` and `codex_reindex_on_edit`. Four more capabilities exist and
stay opt-in — offer them, do not default them on: `per_turn_seed`,
`startup_directive`, `capture_read`, and `inbound_recall`. `techne capabilities`
does not list `inbound_recall`; `techne doctor` does. It stays
dormant until `hooks.inbound_recall_floor_vec_distance` is also set, and that floor
has not been measured for inbound text, so do not invent a value; `techne doctor`
reports the rail as dormant for that reason.

**Offer the recommended setup; never apply it silently.** When the session-start
line "N capabilities are off on this install… Ask me what techne can do." appears
(the operator sees it and may relay it to you), or the first time you work with
techne on an install, call `techne_capabilities`. For each OFF item that is not
`acknowledged`: say what it would change and what it costs, then offer to apply
it. Apply nothing without the operator's yes. Some items are not config flags
(`vectors_backend`, `vectors_model`, `single_memory_layer`); their `enable` text
is a command or a settings edit. If the operator declines an item on purpose,
record it with `techne_capabilities(acknowledge=<flag>, reason=...)` so it stops
counting toward that line. Acknowledgements do not expire; `unacknowledge`
reverses one.

**Operator conventions, apply unprompted:**

- **Recall.** Call `techne_recall` before answering from belief. Do not rely on
  `per_turn_recall` alone. It covers typed prompts, pasted content (searched on
  its question lines) and subagent hand-backs that arrive as a prompt (#1018,
  #1080). Tool results — Read, Bash, fetched pages, subagent results returned
  inside a turn — get nothing unless the opt-in `hooks.inbound_recall` is armed,
  and it never covers Read or Bash.
- **References.** In anything a machine parses — PR bodies, commit messages,
  issue bodies, review comments — write `issue #N` or `knowledge #N`, never a
  decorated form. GitHub's closing keywords match only a plain `#N` /
  `owner/repo#N`; a stylized reference silently binds nothing.
- **Model pins.** Pin *and* launch with a full model ID, never a floating
  alias (e.g. `opus`). An alias resolves at session start, and a `--model`
  launch flag overrides a `settings.json` pin regardless of what the pin says.
  Check what a session actually ran from the `model` field in its JSONL, not
  from the pin or the launch command alone.
- **Prompting guidance.** Read it fresh from source (e.g. the bundled
  `claude-api` skill's `shared/prompt-audit.md` / `shared/model-migration.md`)
  rather than from memory — it updates with the tool, and per-model behavior
  shifts. Never write a model's identity or knowledge cutoff into a long-lived
  instructions file; read the model's own self-report instead.
- **Imports.** After every `@path` import in `CLAUDE.md`, add a one-line
  fallback ("If this import did not resolve, read `<path>` directly") — an
  unresolved import fails with no error and looks identical to one that
  worked.
- **Claude Code auto-memory (Claude-Code-specific).** Turn off
  `autoMemoryEnabled` in `settings.json` if techne is the memory layer —
  running both causes drift and can double-inject the same fact.
