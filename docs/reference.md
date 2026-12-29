# techne reference

The quick starts in full, the MCP tools, the command line, the Python library and the ways to extend techne.

## What techne is

*Technē* (τέχνη) is the ancient Greek word for **craft**: practical, applied know-how — the knowledge you build by *doing*, as opposed to *epistēmē*, abstract theoretical knowledge. That's the idea here. techne is the craft knowledge an agent accumulates across sessions — what it did, what it learned, who it works with — so it gets better at the work over time instead of starting cold every session.

Concretely: a SQLite-backed memory store whose core is a **single local file** (`techne.db`) — yours, offline, inspectable with `sqlite3`. It gives an agent three things to be useful over time: a structured record of *what it did* (sessions + auto-detected threads), a curated record of *what it learned* (knowledge), and a stable record of *who it is and who it works with* (identity). Its self-maintenance — distilling sessions into durable memory, deduping, evidence-checking claims — runs on **the agent's own model** (no API key, no extra inference bill). Larger or team-scoped domains — documents, patterns, code — each get their own SQLite file behind a `StoreAdapter` (db-per-domain).

> **New here? Start with the brochure:** [**Welcome to your new memory**](welcome.md) — the friendly first-timer tour (the memory loop, the good bits you'd never find on your own, the defaults, and what's worth turning on next). This page is the reference manual; read the welcome guide first.
>
> **Tour the pieces:** [`docs/modules.md`](modules.md) — a short sales-pitch for each module (what it does, why it's different, how to enable it).
>
> **Running techne day to day, or across a fleet of machines?** [**The operator guide**](operator-guide.md) — the recommended hook configuration (what's on by default, what it costs, how to turn it off) and the operating habits that came from running techne ourselves: the recall rule's limits, the knowledge-row/issue reference convention, the model-pin trap, and why CLAUDE.md imports need a fallback line.

## The four functions

techne has four knowledge domains, and you address each one **by name**:

| | The question it answers | Ask it |
|---|---|---|
| **archivist** | *What does the team know?* | `archivist_search` · `techne archivist query` |
| **librarian** | *What is written down?* | `librarian_search` · `techne librarian search` |
| **architect** | *What is worth borrowing?* | `architect_search` · `techne architect search` |
| **codex** | *What does the code look like?* | `codex_search` · `techne codex search` |

The codex needs `techne codex index <repo>` run once before it can answer.

Every answer says **what it resolved to** — a `binding` (`absent` / `local` / `store` — not every domain can reach every value)
and the concrete `target` path — so the call stays the same while the infrastructure
underneath it changes. `techne bindings` reports all four at once.

The point of learning four names rather than four file paths is that the names
outlive this tool: an operator learns *archivist, librarian, architect, codex* here
and keeps them when a store moves from a local file to a team service, where a local
librarian may become a shared one.

**→ [The four functions](four-functions.md)** — the tutorial: ask each one, read
the `binding`, and watch the same call answer from a different store. Start there.

`techne_recall` remains the default for *"what do we know about X"* — it escalates
across memory, the archivist (local and remote) and the librarian. Ask the architect
and the codex by name. Address a domain by name when you already know which function you
want.

## What's inside

| Layer | Role |
|---|---|
| **Sessions** | Discrete agent runs. Each session accumulates observations and ends with auto-detected topic threads. Carries three typed summary columns by provenance — `summary` (manual override), `summary_llm` (e.g. Claude Code's `ai-title`), `summary_heuristic` (auto-detector output). Read priority is manual > LLM > heuristic. |
| **Threads** | Distinct topics within a session, detected by a structural heuristic (default) or by LLM. Boundary signals: temporal gap, tool-family change, repo change, file/entity overlap, **and user prompts** — `UserPrompt` observations don't break alone but amplify other weak signals. Threads link across sessions (`parent_thread_id`) so a chain of work is traceable over weeks. |
| **Observations** | Tool calls and content captures during a session. Includes user prompts (`tool_name = UserPrompt`) when ingested via the historical transcript backfill. Source material for thread detection. |
| **Knowledge** | Durable facts, decisions, patterns, evaluations, and procedures. Supersession-aware (revisions tracked). |
| **Identity** | Key-value store for who-the-agent-is and who-it-works-with. Ingests structured markdown (`contacts.md`, `invariants.md`) and YAML on init. |
| **Outbox** | Pluggable sync for shipping curated knowledge to a team-memory backend. Default adapter is `noop`; ships with a `filesystem` adapter. Installed packages can add sync adapters, outbox sinks and recall sources through entry points; see [Extension points](#extension-points). |
| **Search** | FTS5 across all content layers. Optional vector search via `sqlite-vec` and an embedding backend (`fastembed`, or `model2vec` on Python 3.14) for semantic similarity. |
| **Domain stores** | Where [the four functions](#the-four-functions) keep their data — the *layout*, not the mental model. `techne.db` is personal memory and answers as the **archivist** when unbound; larger or team-scoped domains get their own db file behind a `StoreAdapter` (db-per-domain) — **librarian** (`librarian.db`, documents), **architect** (`architect.db`, patterns), **codex** (code graph, *experimental* — **one db per repo** at `codex/<slug>-<hash>.db`). Each db carries only its own schema. Address the domain by name; the db path is what it happens to resolve to today, and the answer's `target` tells you. See [Domain stores](#domain-stores-db-per-domain) and `docs/db-per-domain.md`. |

`techne.db`'s schema and triggers live in `techne/core/database.py`; each domain db's live in its own module. Schema migrations are tracked in a `schema_version` table; `connect()` is lazy-init so library callers don't need to remember to call `init_db()` first.

## Quick start — Claude Code integration

The primary way to use techne is as a memory backend for [Claude Code](https://claude.com/claude-code). One command sets up the database, registers Claude Code hooks (session start, stop, session end, post-tool-use, pre/post-compact, plus UserPromptSubmit for per-turn recall and PreToolUse for grep-assist, both on by default), and registers the MCP server so the agent can query its own memory.

```bash
techne init --platform claude-code
techne status
```

From there, every Claude Code session is captured, thread-summarized at session end, and queryable via the CLI or MCP tools.

`techne status` also **self-checks hook registration** — if a hook is enabled in config but not actually wired into Claude Code's `settings.json`, it prints a `⚠ Hook registration drift` warning; `techne init` reconciles it. (Claude Code loads hooks at session *start*, so a newly-registered hook — e.g. [grep-assist](welcome.md), on by default — fires from the *next* session, not the current one.)

`techne doctor` goes further and asks whether each subsystem is actually **working**, which
includes two freshness checks added in 0.17.0 (#937). `codex:freshness` compares the repo's
recorded `indexed_head` against the current HEAD — a stale code index answers "not found" with
the same confidence as a correct miss, so it now says so on the way in:

```
! codex:freshness   stale   techne was indexed at 21813c1, HEAD is now d0a42a5 — codex
                            may answer 'not found' for code that exists
                              remedy: techne codex index /path/to/repo
✓ cards:freshness   live    20 anchor(s) match the card vouching for them
```

`cards:freshness` does the same for architecture cards: every `anchor: <file> sha=<blob>` line
in `ARCHITECTURE.md` and `docs/arch/*.md` is compared against the seam it vouches for, using the
same globs as the pre-push gate so the banner and the gate cannot disagree. Both are cheap by
construction rather than deferred — 29 checks in 0.02s warm against the hook's 5s budget (measured 2026-11-23 at `d10cf4a` on Python 3.13 with a fresh home and no store; the first call in a new process took 0.18 to 0.6s, and the count depends on what is configured).

Inspect what's been captured:

```bash
techne status                              # session count, thread count, db location
techne history --days 7                    # recent sessions with thread labels
techne threads --active                    # threads with unfinished resume points
techne search "auth migration"             # full-text across threads, observations, knowledge
```

## Quick start — Library use

techne also exposes a stable public API for embedding in custom agent runtimes — long-running Python processes, notebooks, or alternative platforms. The hook business logic was extracted into `techne.lifecycle` for exactly this case.

```python
import techne

# Read ~/.techne/config.yaml, then override what you need.
# (techne.Config() on its own gives the defaults and ignores the file.)
config = techne.Config.load()
config.db_path = "/path/to/your/agent/memory.db"
config.platform = "standalone"
config.model = "claude-haiku-4-5-20251001"  # or any LiteLLM model ID

# Start a session
session_id = techne.run_session_start(
    config,
    project_path="/where/the/agent/is/working",
    agent_identity="my-custom-agent",
)

# … your agent does its work, capturing tool uses as it goes …
techne.capture_tool_use(
    config, session_id,
    tool_name="Edit",
    tool_input={"path": "src/auth.py"},
    tool_output="modified 12 lines",
)

# End the session — detects threads, links them across sessions,
# saves to DB, ages old threads, enqueues outbox sync. Returns a summary dict.
result = techne.run_session_end(config, session_id)
# {'threads': 2, 'linked': 1, 'aged_completed': 0, 'aged_stale': 0, 'queued': 2}
```

### Create the database without opening it

`techne.ensure_db(path)` creates the database, or brings an old one up to the current schema, and
leaves nothing open. `techne.init_db(path)` does the same and returns a connection you must close:
while it's open, `techne restore` waits for it, then refuses. Use `ensure_db` when you only want the
schema.

```python
from pathlib import Path

techne.ensure_db(Path("/path/to/your/agent/memory.db"))
```

### Recall and publish

`techne.api` gives an embedded agent the recall the `techne_recall` tool runs, installed recall sources included, and the publish lane session end runs:

```python
rows = techne.api.recall("deploy runbook", limit=10, config=config)
# A team-pool row names its source: row["recall_source"] == "liminal_archivist"

techne.api.publish(config=config)
# {'enqueued': 1, 'synced': 1, 'failed': 0}; never raises, adds 'error' if a step failed
```

### Knowledge store

Knowledge entries are first-class — curated facts, decisions, patterns, evaluations, and procedures that survive across sessions. With supersession, you keep revision history without losing the original.

```python
# Store
entry_id = techne.knowledge.store(
    config.db_path,
    "We chose Postgres over MongoDB for the orders table because of join semantics.",
    type="decision",
    tags="storage,architecture",
    confidence="high",
)

# Update (supersession — links new entry to the old via superseded_by)
new_id = techne.knowledge.supersede(
    config.db_path, entry_id,
    "Postgres confirmed in production; we explored MongoDB and rejected for join cost.",
)

# Query
entries = techne.knowledge.list_entries(
    config.db_path,
    type="decision",
    tags="storage",
)

# Or full-text search across everything
results = techne.search.search(config.db_path, "Postgres", table="knowledge", limit=10)
```

### Identity registry

Identity is a key-value store keyed by dotted paths. `sync_from_markdown()` ingests `contacts.md`, `invariants.md`, and any YAML files in a directory:

```python
techne.identity.set_value(config.db_path, "agent.role", "code reviewer")
techne.identity.set_value(config.db_path, "team.lead.email", "alice@example.com")

# Or load from markdown:
techne.identity.sync_from_markdown(config.db_path, "/path/to/identity/")

print(techne.identity.list_entries(config.db_path, prefix="team."))
```

## MCP tools

The complete agent-facing surface — 39 tools, grouped by purpose — is documented in
**[`docs/mcp-tools.md`](mcp-tools.md)**, generated from the live registry and
pinned by a test so a new tool cannot ship undocumented.

With `connections` configured, `techne_recall` merges rows from the other stores into the
local page. Each federated row names its source in `store` (the connection name, or
`local`) and `role`. The underscore forms `_store` / `_role` still appear with the same
values but are deprecated; read `store` / `role` (#1102). The merge keeps the local page's
order and its reserved head slots, and interleaves each remote store's rows in their own
order (#1089).

## CLI reference

Every command, by group. `techne COMMAND --help` lists all of its options.

### Set up and status

```
techne init [--platform claude-code|codex|opencode|standalone|cabal] [--identity-dir DIR]
            [--posture auto|observe|spool-primary] [--skills/--no-skills] [--force-skills]
            [--vectors/--no-vectors] [--allow-worktree]
                                           # create the store, register hooks + MCP server,
                                           # install skills, download the embedding model.
                                           # Then embed what is stored (--no-vectors skips).
                                           # Only claude-code registers anything; the other
                                           # platforms are recorded in config and stamped on
                                           # sessions, and standalone prints embedding steps.
                                           # Also rewrites a pre-0.18 config.yaml to the
                                           # sparse form (backup: config.yaml.bak-<stamp>)
techne status                              # session and storage stats
techne --version                           # the installed version, and — on a build installed
                                           #   from a git ref — the commit it was built from,
                                           #   read from PEP 610 direct_url.json (#965). A build
                                           #   carrying unreleased merges no longer reports the
                                           #   last tag as if that were what is running.
techne capabilities [--json]               # what techne can do on THIS install and what is
                                           # switched off, grounded in your own store — the
                                           # operator twin of the techne_capabilities MCP tool
techne capabilities ack FLAG [--reason T]  # mark FLAG as off on purpose: it stops counting
                                           # toward the session-start invitation (no expiry)
techne capabilities unack FLAG             # undo that
techne serve                               # run as a stdio MCP server (non-Claude-Code clients)
techne guide [NAME]                        # print a bundled guide, or list them (no checkout needed)
techne bindings [--json]                   # what each of the four domains resolved to
```

### Bundled skills and subagents

See [Bundled procedures](install.md#bundled-procedures).

```
techne skills                              # the same as `techne skills status`
techne skills install [--force]            # /self-care, /techne-promote + the research stubs
techne skills status                       # current / outdated / user-modified / absent
techne skills remove                       # remove only the copies techne wrote and still owns
techne agents                              # the same as `techne agents status`
techne agents install [--force]            # the research-readonly subagent definition
techne agents status                       # unchanged / edited / widened / absent
techne agents remove                       # remove only the copies techne wrote and still owns
```

### Threads

```
techne threads [--active] [--topic QUERY] [--limit N]
techne threads show SESSION_ID [--no-color] [--detector auto|live|stored]
                                           # per-pair score breakdown for one session:
                                           # which boundaries the detector saw and why
techne threads redetect SESSION_ID [--sync]
                                           # re-run heuristic thread detection on a finished
                                           # session. Refreshes summary_heuristic; leaves
                                           # ended_at, summary, and summary_llm alone.
                                           # --sync re-enqueues thread_summary outbox entries.
techne history [--days N] [--limit N]
```

### Knowledge

```
techne knowledge list [--type fact|decision|evaluation|procedure|document|document_card|lesson|grant|charter] [--tags T] [--limit N]
techne knowledge add CONTENT [--type T] [--tags T] [--confidence high|medium|low]
techne knowledge supersede OLD_ID CONTENT  # new revision; OLD_ID stops being recalled
techne knowledge supersede OLD_ID --by ID  # retire OLD_ID into an existing entry
                                           # (patterns go to `techne architect ingest`)
techne knowledge archive-scan [--floor F] [--window DAYS] [--dry-run]
                                           # soft-archive stale, uncertain, unreaffirmed
                                           # entries (hidden from injection, never deleted)
techne knowledge unarchive ENTRY_ID        # restore an archived entry as 'uncertain'
techne knowledge export [-o DIR] [--include-superseded]
                                           # live knowledge as a git-diffable markdown tree
```

### Identity

```
techne identity show [--prefix PREFIX]
```

### Search

```
techne search QUERY [--table all|threads|observations|knowledge] [--limit N]
techne vectors status                      # embedding backend, stamp, rows not yet embedded
techne vectors backfill [--no-download] [--tags [--all-tags]]
                                           # embed un-embedded rows; re-embed all if the
                                           # backend changed. init already runs this once
```

### Outbox

Sends curated knowledge to another store.

```
techne outbox status                       # pending / synced / dead counts
techne outbox flush                        # ship pending entries via configured adapter
techne outbox dead                         # entries that failed permanently
techne outbox flush-sinks                  # flush pending rows to registered sinks
techne outbox prune-orphans [--target T]   # mark pending rows for unregistered targets as dead;
                                           # refuses while a sink entry point is refused or
                                           # failed, unless --target names what to prune
techne outbox purge [--target T] [--yes]   # delete drainable-but-unconfigured pending rows
techne outbox sweep [--retain-days N] [--apply]
                                           # drop delivered rows nothing reads again (#518):
                                           # collapse ledger lanes, age out the rest (default
                                           # 7 days); never pending or dead rows. Dry run
                                           # unless --apply
```

### Sinks

```
techne sinks list                          # all registered sinks: name, description, schema
                                           # fields; also refused and failed entry points
techne sinks describe NAME                 # full schema field list for a named sink
```

### Backfill + re-analysis

```
techne import [PATH] [--no-prompts] [--force]
                                           # ingest historical Claude Code JSONL transcripts as
                                           # observations + session rows. PATH defaults to
                                           # ~/.claude/projects/<slug>/ for the current cwd.
                                           # Idempotent — skips sessions that already have
                                           # observations unless --force.
techne usage-backfill [--force]            # fill sessions.tokens_* (in/out/cache write/cache
                                           # read, subagents included) from transcripts still on
                                           # disk. Only NULL rows unless --force. Idempotent.
```

### Capture + integration helpers

For non-Claude-Code runtimes.

```
techne observe --session-id ID [--content TEXT] [--tool-name NAME] [--platform P]
                                           # record an observation (platform-agnostic capture;
                                           # CLI sibling of the techne_observe MCP tool)
techne session-end SESSION_ID [--summary TEXT]
                                           # run end-of-session processing: detect threads,
                                           # summarize, age. Idempotent. Used by opencode plugin.
techne context [--project-path PATH] [--limit N]
                                           # emit a compact memory block for injecting into a
                                           # client's system prompt (e.g. opencode transform)
```

### Measuring and tuning

Is what techne recalls worth the tokens it costs?

```
techne audit [--since N] [--json]          # utilization audit (techne#329): which injection
                                           # sources fire, at what token cost, and whether the
                                           # injected item was used. Attribution is a PROXY and
                                           # biased in both directions — read the caveat it prints
techne profile [...]                       # profile the hot paths: import cost, thread detection
techne prompts                             # the maintenance prompts (reflect, consolidate,
                                           # dream), which you can edit; see prompts.md
techne prompts export                      # write the built-in ones out to edit from
techne prompts path                        # where your edited ones live
techne deposit --target DIR --session-id ID [...]
                                           # deposit a raw observation into a FOREIGN techne store
                                           # (cross-store handoff; not the normal capture path)
```

### Memory hygiene

Reflection, evidence and claims. Your own agent's model answers the prompts, so no API key is needed.

A thread that still needs reflection stays in a queue until it is done, even if its session
crashed or timed out. The session-start banner reports what is waiting.

```
techne reflect                             # show pending / promoted / discarded candidate counts
techne reflect review [--status pending|promoted|discarded|all] [--limit N]
techne reflect emit [--session ID] [--limit N] [-o FILE]
                                           # emit per-thread reflection prompts for agent to answer;
                                           # no --session = the newest session with unreflected
                                           # work, of any age, one session per call
techne reflect ingest RESPONSES_FILE       # feed agent-answered prompts back; writes candidates
techne reflect promote CANDIDATE_ID [--by WHO] [--reason TEXT]
techne reflect discard CANDIDATE_ID [--by WHO] [--reason TEXT]
techne reflect stats                       # candidate counts as JSON
techne reflect reconcile [--apply]         # retire queue rows left by a replaced thread
                                           # detection; park below-threshold ones (dry run
                                           # by default)
techne reflect undecline --session ID [--thread ID]
                                           # offer declined threads again
techne custodian status                    # what each emit→ingest rail is bound to, and
                                           # what it last did
techne custodian run [--rail R] [--limit N] [--dry-run] [--json]
                                           # run the rails headlessly with the bound model
                                           # (what a scheduler calls)

techne custodian revise [--dry-run] [--json]
                                           # find facts newer ones have overtaken, check them
                                           # at the source, write a note (run it nightly)

techne evidence SESSION_ID [--since ISO_TS]
                                           # evidence gate (#105): show what an agent actually did
                                           # (artifacts, commits, actions, test results) — verify
                                           # claims against the observation ledger before asserting
```

### Claude Code memory

Compare Claude Code's own memory files with what actually happened (issue #107).

```
techne memory doctor [--since N] [--claims] [--json]
                                           # diff CC's curated memory against the deed-log.
                                           # --claims uses the resident model to judge each
                                           # discrete fact (no API key required).
techne memory sync                         # drain CC curated memory files into techne.db
```

### Lessons

What an agent has learned about its own work.

```
techne lesson list                         # live lessons and how many entries each has
techne lesson show                         # the principles exactly as a session receives them
techne lesson review [--cold-days N]       # what needs attention: failing, unused, too long, unlinked
techne lesson add RULE [--tier principle|entry] [--body TEXT] [--parent ID]
                                           # add a principle, or an entry under one
techne lesson link ENTRY_ID PRINCIPLE_ID   # file an entry under a principle
techne lesson refine KNOWLEDGE_ID RULE     # reword a principle, grant or charter, keeping its entries
techne lesson retire KNOWLEDGE_ID          # stop showing one to the agent
techne lesson enforced-by KNOWLEDGE_ID [MECHANISM]
                                           # name the hook or test that now enforces a principle
techne lesson grant RULE                   # a standing permission the agent always sees
techne lesson charter RULE                 # a trust boundary the agent sees and can't change
techne lesson import PATH                  # load a personal-observations markdown file
```

### Maintenance

```
techne compact                             # age threads (active → completed → stale)
techne migrate-summaries [--dry-run]       # one-shot: reclassify pre-v4 sessions.summary
                                           # content that's heuristic-shaped into the typed
                                           # summary_heuristic column (so the manual slot
                                           # stops winning the priority read against newer
                                           # LLM/heuristic signals). Safe to re-run.
```

### Checks, backup and restore

```
techne fsck                                # run every cross-DB consistency check in one pass;
                                           # exits non-zero on any inconsistency (CI-friendly)
techne cards repair [--apply]              # retype document_cards that never had a doc pointer
                                           # (they were mistyped knowledge, not cards). Dry-run by
                                           # default. REFUSES to touch a card whose pointer exists
                                           # but doesn't resolve — that needs a human
techne scrub-credentials [--apply] [--json]
                                           # re-apply current credential redaction to rows
                                           # already stored (observations, knowledge, summaries,
                                           # coord, reminders, candidates, ...). Dry-run counts
                                           # only; --apply rewrites in one transaction. Does not
                                           # reach vectors, librarian.db, backups or remote sinks
techne reconcile                           # force the schema drift-reconcile passes on techne.db;
                                           # use when you suspect schema drift or after an
                                           # additive SCHEMA_SQL change at unchanged SCHEMA_VERSION
techne backup [--out DIR] [--keep N]       # snapshot ALL present domain DBs together into one
                                           # timestamped set (cross-DB invariants require
                                           # backup/restore of all DBs as a unit). DIR is the
                                           # backups ROOT, and a set is created INSIDE it —
                                           # it is NOT the set, so it is not what you pass to
                                           # `restore` (changed in 0.16.0). --keep N prunes to
                                           # the newest N sets; exit 3 = backup OK, prune failed,
                                           # exit 4 = nothing backed up
techne restore BACKUP_DIR [--yes] [--no-pre-backup]
                                           # restore all domain DBs from ONE backup set —
                                           # `<DIR>/backup-<stamp>`, not `<DIR>`; validates
                                           # the full set before touching any live file
```

### Diagnostics

```
techne doctor                              # subsystem liveness — is techne actually WORKING,
                                           # not just installed. Each check reports LIVE /
                                           # DORMANT / STALE / UNOBSERVABLE / BROKEN / UNKNOWN
                                           # with a remedy you
                                           # can act on. A check that cannot say what to do
                                           # about a failure is a bug, not a warning.
                                           # Also lists the keys your config.yaml pins.
                                           # --vacuum gives freed space back to the disk
                                           # hook:pre_compact / hook:post_compact read
                                           # DORMANT ("idle: no compaction since …") when
                                           # nothing has compacted, not STALE (#1075)
techne watch PATHS...                      # record file changes under PATHS as they happen;
                                           # exits 78 (EX_CONFIG) on a startup precondition
                                           # restarting cannot fix — e.g. a missing [watch]
                                           # extra. The shipped systemd unit sets
                                           # RestartPreventExitStatus=78, so it stops on the
                                           # FIRST failure instead of respawning forever.
                                           # BOTH halves are required; either alone loops.
techne probe [--runtime claude-code|opencode|pi] [--mode off-test|pull|differential]
                                           # differential-canary memory-attribution probe (#94):
                                           # seeds a canary, spawns a fresh session, checks
                                           # whether techne carried the codeword into context
```

### Archivist

Read-only SQL over the team (or local) knowledge store.

```
techne archivist schema                    # tables and columns `archivist query` can read
techne archivist query SQL [--limit N] [--json]
                                           # one guarded read-only SELECT, run in a worker
                                           # process with a capped heap and a timeout.
                                           # Exit 1 = bad SQL, 2 = denied by a guard,
                                           # 3 = the worker failed to start or died
```

### Librarian

Documents: transcripts and markdown, in `librarian.db`. Recall returns the gist; fetch the full text when you need it.

```
techne librarian                           # document + card counts
techne librarian index-transcripts [--platform claude-code] [--dir DIR]
techne librarian index-markdown DIR [--source-type docs]
techne librarian search QUERY              # full-text over document content
techne librarian show DOC_ID               # full document (the fetch-on-demand half)
techne librarian card CARD_ID              # gist + resolve the document cross-db
techne librarian cards list [--limit N]    # cards still waiting for a gist
techne librarian cards emit                # prompts for your agent to write gists (no API key)
techne librarian cards ingest RESPONSES_FILE
                                           # store the gists it wrote
techne librarian cards gist-transcripts    # build transcript gists from thread labels and dates
techne librarian doctor                    # cross-db health check: dangling or stale cards
techne librarian migrate-store             # one-time: move documents techne.db → librarian.db
```

### Architect

Architecture patterns worth borrowing, in `architect.db`.

```
techne architect                           # pattern / investigation counts
techne architect add --name N --source URL [--surveyed YYYY-MM-DD] [--commit SHA]
                     [--body T | --body-file F] [--verdict V] [--surveyed-by S] [--lens L]
                                           # add ONE pattern from its fields — the feeder
                                           # that ships. No markdown to hand-write, so no
                                           # format to get wrong; body also reads stdin.
                                           # The richer procedures ship as techne's own
                                           # guides — `techne guide investigating` /
                                           # `techne guide surveying` — with thin
                                           # `investigate-url` / `survey-field` stub
                                           # skills installed by `techne init --skills`.
techne architect ingest PATTERNS_MD [--verdict skip|skip-with-flag|patterns-only|full-eval]
                                           # seed from an architectural-patterns.md corpus.
                                           # --verdict records YOUR judgment of the
                                           # investigation; omitted, it records
                                           # 'patterns-only' (the modal outcome).
techne architect reverdict URL --verdict X # correct one investigation's verdict without
                                           # re-ingesting. Leaves surveyed_at alone:
                                           # correcting a judgment is not a re-survey.
techne architect sweep-legacy-verdicts --before DATE [--spare-with-eval-doc DIR]
    [--skip-url URL] [--apply]             # retire pre-#428 auto-assigned verdicts to
                                           # 'unknown'. Dry-run by default; --apply needs
                                           # a spare option, since a date alone also
                                           # catches real full-evals (#549).
techne architect search QUERY
techne architect show PATTERN_ID
techne architect export [-o FILE]          # regenerate shareable architectural-patterns.md
techne architect export --dir DIR          # every row as one JSON file each, for a shared repo
techne architect import DIR                # merge it in by id or row key (never deletes; an empty dir imports nothing)
techne architect related PATTERN_ID        # patterns linked via [[wikilink]] edges
techne architect applies TARGET            # patterns tagged as applying to TARGET
techne architect backfill                  # re-derive the relation/applies graph (idempotent)
techne architect retire-legacy [--dry-run] # delete superseded type='pattern' rows from techne.db
techne architect dedup URL [--json]        # was this URL investigated before? exit 0 = yes, 1 = new
techne architect snapshot                  # content hash of the corpus, to prove a run wrote nothing
techne architect targets                   # configured project names against those in the store
techne architect topic [NAME] [--as-of TS] # patterns grouped by the problem they solve
techne architect tag PATTERN_ID [--topic T] [--applies NAME] [--no-applies NAME]
                     [--superseded-by ID] [--status S --reason T]
                                           # curate one pattern
techne architect graph [--topic T] [--format mermaid|dot] [-o FILE]
                                           # draw how patterns relate
techne architect realized PATTERN_ID --ref REF [--state filed|shipped|rejected]
                                           # record what a pattern became, e.g. an issue or PR
techne architect outcomes                  # show what patterns became
techne architect unrealized [--topic T] [--limit N]
                                           # active patterns nothing has come of yet
```

### Codex

The code graph: symbols and the calls, imports and uses between them. Each repo has its own db.

```
techne codex                               # every indexed repo with its symbol, edge and file counts
techne codex index PATH [--language LIST] [--rebuild] [--lsp]
                                           # ingest a repo (Tree-sitter; needs the [codex] extra)
                                           #   → writes codex/<slug>-<hash>.db for THAT repo
techne codex index-all                     # re-index every repo that already has a codex db
techne codex stats [--repo PATH] [--all]   # symbol / edge counts — one repo, or every indexed repo
techne codex search QUERY [--repo PATH]    # symbols in the repo for cwd, or --repo
techne codex callers SYMBOL_ID
techne codex blast-radius SYMBOL_ID [--direction out|in] [--depth N]
techne codex watch REPO [--language LIST] [--debounce-ms N]
                                           # watch a repo for file changes; re-indexes
                                           # incrementally on each change (Ctrl-C to stop)
```

## Domain stores (db-per-domain)

`techne.db` holds **personal memory** (sessions, threads, observations, knowledge, identity). Larger or team-scoped domains live in their **own db file** beside it, behind a `StoreAdapter` — kept clean (each db carries only its own schema). Configure non-default locations under `stores:` in `~/.techne/config.yaml`; the default is `<data_dir>/<domain>.db`. Full design: [`docs/db-per-domain.md`](db-per-domain.md).

- **Librarian** (`librarian.db`) — **documents**: your session *transcripts* (the conversation prose, not just tool calls) and *markdown directories*. Recall returns a compact **gist card** that rides normal knowledge recall; the full document is fetched on demand via the card's pointer (a cross-db lookup). Long multi-topic transcripts get a deterministic **thread-index** gist; single-topic docs get an agent-written prose gist (`cards emit/ingest`, no API key). **New here, or setting up a teammate's machine? → [Using the Librarian](librarian-guide.md)** (the documents↔cards model, getting your transcripts in, and an agent-instructions block).
- **Architect** (`architect.db`) — the **architectural-patterns** corpus: `investigations` (lens-aware dedup, keyed `url × surveyed_by × lens`, so two reviewer lenses on one URL is a join) + the `patterns` lifted from them. Team-scope — queried directly, not folded into personal recall. A fresh store starts empty: add one pattern with `techne architect add`, or follow `techne guide investigating` to mine a repo for them. `techne architect export` writes a shareable markdown corpus and `techne architect ingest FILE.md` loads one (see [`patterns/README.md`](../patterns/README.md)).
- **Codex** — **a code graph (experimental):** `symbols` + call/import/def-use `edges`. Reachability and blast-radius are recursive CTEs (graph queries without a graph DB; `graphqlite` is an optional future upgrade, techne#89). Real-repo ingest works — a Tree-sitter `SourceAdapter` (`techne codex index <repo>`, Python, TypeScript and Go; needs the `[codex]` extra). **One db per repo (db-per-repo, techne#209):** each indexed repo lives at `<data_dir>/codex/<slug>-<hash8>.db`, derived deterministically from the repo's absolute root — a collision between repos is practically impossible, so indexing a second repo does not bleed into the first. A pre-#209 single `codex.db` migrates to its per-repo home automatically the first time any consumer resolves a codex db. **Experimental:** the first index is **manual** (`codex index`). After that, `hooks.codex_reindex_on_edit` (on by default) re-indexes each file the agent edits; changes made outside the agent still need `codex index` / `codex index-all`, or `codex watch`.

Personal `techne.db` deliberately stays raw-SQLite and local-only. techne is **SQLite-only by decision** (techne#135): the domains are isolated db files behind a thin path/schema registry, not a backend-portability seam.

## Embedding techne in a custom agent runtime

The `techne.lifecycle` module is the high-level library entry point for runtimes that aren't Claude Code — your own agent process, a notebook, a server-side service. Two patterns:

### Auto-generated session IDs (default)

```python
import techne
from techne.lifecycle import run_session_start, run_session_end

config = techne.Config.load()
session_id = run_session_start(config, project_path="/my/project")
# ... agent does work, observations get added ...
run_session_end(config, session_id)
```

### Caller-supplied session IDs

If your runtime has its own conversation / task / dispatch identifiers (an A2A Task ID, a Slack thread ID, an issue number), bind them 1:1 onto techne sessions:

```python
from techne.lifecycle import init_session_for_external_id, run_session_end

# Idempotent: safe to call multiple times for the same id (e.g. on agent restart).
session_id = init_session_for_external_id(
    config,
    external_id="a2a-task-abc-123",
    project_path="/my/project",
    agent_identity="my-agent",
)
# ... agent does work ...
run_session_end(config, session_id)
```

Caller is responsible for namespacing external IDs across runtimes that share a techne DB.

## Extension points

An installed package can extend techne through three entry-point groups. Each is
refused by default, because each one is an egress or ingress decision; the allow keys
belong to the [operator layer](configuration.md#operator-owned-config-egress-selecting-keys).

| Entry-point group | What it adds | Allowed by |
|---|---|---|
| `techne.sync_adapters` | A team-memory backend for `techne outbox flush` | `sync.adapter: <name>` plus `sync.allow_unlisted_adapter: true` |
| `techne.outbox_sinks` | An outbox sink that receives payloads | `sync.allowed_sinks: [<entry-point name>]`, or `sync.allow_unlisted_sinks: true` |
| `techne.recall_sources` | A read-only source for `techne_recall` | `recall.allowed_sources: [<entry-point name>]`, or `recall.allow_unlisted_sources: true` |

`techne doctor` (`sinks:entry-points`, `recall:sources`) shows which entry points
loaded; it and `techne sinks list` both show which were refused or failed, and why.

### Custom sync adapters

To ship knowledge to your own team-memory service, write a class implementing the
`SyncAdapter` Protocol and register it:

```toml
# in your package's pyproject.toml
[project.entry-points."techne.sync_adapters"]
mybackend = "mypackage.mybackend:MyBackendAdapter"
```

Then in techne config:

```yaml
sync:
  adapter: mybackend
  allow_unlisted_adapter: true   # a non-built-in adapter is refused without this
  url: https://my-team-memory.example.com/api
```

`techne outbox flush` will route through your adapter. The `FilesystemAdapter` in
`techne/sync/filesystem.py` is the simplest reference implementation.

An adapter whose class declares `supports_pull = True` also joins recall as the source
`team`, reading back through its `pull`. It is not governed by `recall.allowed_sources`,
since `sync.adapter` already admitted its code. With no `recall.order` set, `team` comes
after the built-in sources and recall groups results by source; to keep it out of
recall, set an order without it. See
[docs/mcp-tools.md](mcp-tools.md#choosing-what-recall-searches-and-in-what-order).

## Versioning

Semantic versioning. **Full release history: [`CHANGELOG.md`](../CHANGELOG.md).**

<details>
<summary>Pre-0.8.0 history (now canonical in CHANGELOG.md)</summary>

- **v0.7.0** — db-per-domain + staff review:
  - **One db file per domain, behind a `StoreAdapter`.** `techne.db` stays personal memory; documents → `librarian.db` (#99), patterns → `architect.db` (#87 P1), code graph → `codex.db` (#89 P1). Domain tables left core's `SCHEMA_SQL` — a memory-only db no longer gets empty unused tables.
  - **Store registry** (#98) — `load_store(config, domain)`, a `stores:` config block, `dsn:` overrides honored. Adding a domain is a module + `StoreAdapter`, **zero core edits** (umbrella #88 delivered).
  - **Option D document cards** — a `document_card` (gist + pointer) rides personal recall in `knowledge`; full content fetched cross-db by key (no ATTACH → backend-portable). Transcript + markdown-dir sources via a shared `index_document` unit; a `techne library` command group + `library doctor` cross-db health check.
  - **Staff-review batch (#100–#104):** migration verifies by (id+content) identity — no silent document drop (#100); `github_issues` source writes to `librarian.db` and stops core-polluting its db (#101); domains route through the registry so `config.stores` `dsn:` actually takes effect, and `resolve_card` exercises the `StoreAdapter.get` Protocol seam (#102, keystone); empty/whitespace query guard across domain searches (#103); LIKE-metachar escaping + reversible pre-drop backup (#104).
- **v0.6.2** — reliability + recall pass:
  - **FTS5 hardening** — query sanitizer always-quotes + strips backslashes (#74, kills `fts5: syntax error` on bare `AND`/`OR`/`NOT`/hyphens); Porter stemming (`tokenize='porter unicode61'`) + a v9 rebuild migration (#77).
  - **SessionStart health banner** + shared `core/health.py::collect_health`, reused by `techne_status` (#76); `version` + `package_path` added to `techne_status` so callers can tell if the server is current (#71).
  - **Migration hardening** (#78) — flock-serialized, WAL-safe pre-migration backup to `backups/`, stderr announce (lands ahead of #77 so a first v9 migration is backup-protected).
  - **Outbox gate + purge** (#79) — `enqueue()` gated on a live consumer (`sync.adapter != "noop"`); `outbox.purge_pending` + `techne outbox purge` for regenerable backlog.
  - Thread-lifecycle fix (#72), FTS OR-fallback for empty implicit-AND recall (#70), AWS redaction incl. JSON/SDK form (#69), and the eval-discipline harness (#68 — 2-arm recall eval + enforced kill-gate via `pytest -m eval`).
- **v0.6.1** — correctness + hygiene pass (Fable review):
  - **FTS crash fix** — double-quoted search terms no longer raise `OperationalError`; embedded `"` are escaped before wrapping.
  - **Search provenance fix** — `search()` no longer stamps `source = "fts"/"vec"` over the original knowledge provenance; match source is returned in a separate `match_source` field.
  - **Supersede guard** — re-superseding an already-superseded entry raises a clear error instead of silently orphaning the revision chain.
  - **Atomic redetect / session-end** — `redetect_threads` and `run_session_end` wrapped in umbrella transactions; a crash mid-operation leaves original history intact. `INSERT OR REPLACE` in `save_threads` replaced with `INSERT … ON CONFLICT UPDATE` that excludes `created_at`.
  - **Public API contract tests** — CI job asserts that `search.search`, `init_db`, `knowledge.store`, and `lifecycle` module exist with the right signatures. A breaking rename fails CI.
  - **`VALID_TYPES` exported** from `techne.__init__` so consumers (`limenal.handlers.memory`) import the canonical list instead of duplicating it.
  - **`lifecycle` module in `__all__`** — callers can now `import techne; techne.lifecycle.run_session_end(...)`.
  - **`schema_version` race fix** — `UNIQUE` constraint on `version` column + `INSERT OR IGNORE` prevents double-insert on concurrent `connect()` calls.
  - **`llm_api_key` file permission** — `config.save()` now `chmod 0600`s the YAML after writing when `llm_api_key` is present, matching the filesystem sync adapter.
- **v0.6.0** — embedding techne in custom agent runtimes:
  - **`llm_api_base` + `llm_api_key` config fields** for routing LLM calls through a LiteLLM proxy server (centralized budget enforcement, observability, model routing). Unset → falls back to LiteLLM's standard env-var-based provider routing.
  - **Caller-supplied session IDs** via `start_session(session_id=...)` and `run_session_start(session_id=...)` — runtimes with their own conversation / task IDs (e.g., A2A Tasks, Slack threads) can map them 1:1 onto techne sessions.
  - **`techne.lifecycle.init_session_for_external_id(config, external_id, ...)`** — idempotent helper for the caller-supplied-id pattern. Safe to call repeatedly (e.g., on agent restart mid-dispatch).
  - **`cabal` platform** added to the `Platform` enum.
  - **`run_session_start` now passes `config.platform` through to `start_session`** (was always defaulting to `claude-code`; harmless but wrong for non-Claude-Code runtimes).
- **v0.5.1** — review pass: 2 blockers (`session_end` exit code, `NoopAdapter` synced=0), 5 high-priority bugs (MCP version + ping, `db_stats` outbox query, SQL allowlist asserts, `busy_timeout` PRAGMA, `techne_store` content validation), 8 medium-priority cleanups (Filesystem leading-consecutive contract + chmod 0600, outbox failed-without-error handling, LIKE escape, Config sync round-trip, pre_compact utf-8 + stderr log, FTS sanitizer hyphen). +22 net new tests.
- **v0.5.0** — major additions over v0.4.x:
  - **JSONL backfill** (`techne import [PATH] [--no-prompts] [--force]`). Historical Claude Code transcripts at `~/.claude/projects/<slug>/` can be replayed into the database. Captures tool calls and user prompts; idempotent by default with `--force` for partial-overlap sessions.
  - **Dual-column session summary** with provenance routing. `sessions.summary` (manual override), `sessions.summary_llm` (LLM-derived, e.g. Claude Code's `ai-title`), `sessions.summary_heuristic` (auto-detector output). `effective_summary()` returns the highest-priority non-empty slot. Schema bumped to **v4**.
  - **User-prompt-anchored thread detection**. `UserPrompt` observations contribute a `USER_PROMPT_SCORE` signal (default 0.3) that amplifies other boundary signals without crossing the threshold alone. `family_change` is suppressed when crossing into a `UserPrompt` to avoid double-counting.
  - **`techne threads redetect <session>`** to re-run detection on a finished session without changing `ended_at` or touching manual/LLM summary slots. Default `--no-sync` so iterative tuning doesn't flood the outbox.
  - **`techne migrate-summaries`** one-shot to reclassify legacy `summary` content (heuristic-shaped) into the typed column.
  - **Platform code consolidated**: `techne/platforms/claude_code.py` → `techne/platforms/claude_code/` (package). Public import paths unchanged via `__init__.py` re-export.
  - **Cross-platform**: slug encoding uses `PurePosixPath` and skips `.resolve()` so macOS APFS firmlinks don't corrupt project slugs; JSONL reads pin `encoding="utf-8"`.
  - **Read-time provenance helper**: `effective_summary()` resolves the manual > LLM > heuristic priority chain; `end_session` and `set_session_summary` now require an explicit `source` (raises `ValueError` on unknown).
- **v0.4.1** — fix: hooks were registered in the legacy flat shape `{type, command}`; Claude Code's current validator (`/doctor`) requires the wrapped shape `{matcher, hooks: [{type, command}]}`. Symptom: every event silently skipped, sessions captured zero observations. `init` now writes the wrapped shape and replaces legacy entries on upgrade. Also: `_parse_timestamp` normalizes tz-aware ISO strings (e.g. `...Z`) to UTC-naive so they don't crash when compared against `datetime.now()` in resume-point rendering.
- **v0.4.0** — heuristic thread detection: structural signals (temporal gap, tool family, repo, entity overlap) replace per-session LLM calls for detecting topic boundaries. `ANTHROPIC_API_KEY` is no longer required for the default install. New `techne threads show <session>` audit view exposes the per-pair score breakdown. Config: `threads.detector` (`heuristic` | `llm`, default heuristic), `threads.summarizer` (`heuristic` | `llm`, default heuristic), `threads.tool_families` (user override for MCP tool naming), `threads.entity_patterns` (user-supplied regex extractors). Schema v3 adds `thread_boundaries` table.
- **v0.3.1** — fix: `init` writes hook + MCP commands as `sys.executable` (was bare `python`, broke on hosts without a `python` alias); `load_adapter` drops `None` kwargs so `NoopAdapter` and other zero-arg adapters work with default config
- **v0.3.0** — argument-order standardization on `should_capture` and `add_observation` (breaking)
- **v0.2.2** — bug fixes: `capture_read` and `post_tool_use=False` now actually work; `FilesystemAdapter.pull()` symmetric with push
- **v0.2.1** — polish: hook test coverage, contacts.md parser hardening, public API surface in `__init__.py`
- **v0.2.0** — LiteLLM as default LLM router, lazy schema init, outbox status refactor, `techne.lifecycle` module for library use
- **v0.1.0** — initial release

</details>

## Who's who

The docs and `CHANGELOG.md` cite people and agents by first name:

- **Richard** (also "Rich") is tenishai's maintainer, cited for design and policy
  decisions ("Richard's call, 2026-08-17").
- **Prudence** and similar names refer to the maintainer's automated reviewers
  and paired agent sessions. A citation like "Prudence, #872 r2" means a
  specific finding from one automated review round on that pull request: evidence,
  not a person's opinion.

## How this was built

tenishai is a small team of engineers who build with AI coding agents. Most of
this code was written in pairing sessions with Claude models in Claude Code: a
person set the design, directed the work and reviewed what landed, and the
agent wrote much of the code and docs. Many commits name the agent in a
`Co-Authored-By:` trailer, either a Claude model or the name of the
agent one of us pairs with. A commit without a trailer may still
have had AI help.
