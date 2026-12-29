# Configuring techne

The common settings, which model techne uses, and what credential redaction misses.

## Configuration

Lives at `~/.techne/config.yaml`. It holds only the keys you set: `techne init` writes a
key only when you changed it or the file already set it, so every other key follows the
defaults of the version you run, including defaults a later release changes. `techne
doctor` lists the keys your file pins. A file from 0.17.0 or earlier, which pinned every
key, is migrated on upgrade: run `techne init` once to rewrite it before you change any
key, or a value that was once a default is un-pinned again on every load. See the
CHANGELOG's Upgrading note (#1070).

A typical file is a few lines — only what you changed:

```yaml
hooks:
  capture_bash: false         # everything else follows the defaults
reflect:
  enabled: true
```

The [operator guide](operator-guide.md#recommended-configuration) says why each
default-on hook is on, what it costs, and how to turn it off.

> **Operators: there is a second, higher-authority layer for the keys that decide where
> memory can GO.** See [Operator-owned config](#operator-owned-config-egress-selecting-keys)
> below before deploying techne somewhere the agent should not be able to redirect its own
> egress. Installs that do not deploy one are unaffected — `config.yaml` keeps full
> authority.

**Reference, not a template.** The block below lists the common keys with their defaults,
plus example `tool_families` and `entity_patterns` entries. Don't copy it into your config:
a copied default is pinned, so it stops following the defaults of later releases, which is
the problem the sparse file exists to fix. Set only the keys you change.

```yaml
# db_path / data_dir: omit to follow TECHNE_HOME (the default, ~/.techne).
# Set them only to keep the store somewhere else; an absolute path here wins
# over TECHNE_HOME. When TECHNE_HOME is exported and this path is outside it,
# techne warns on stderr (techne#947).
# db_path: /Volumes/data/techne.db
platform: claude-code
model: claude-haiku-4-5-20251001   # model for techne's own LLM calls (LLM thread detection and
                                   #   summaries, headless reflect/custodian)
model_engine: litellm              # or 'claude-code': run your own `claude -p` (no API key)

threads:
  detector: heuristic         # 'heuristic' (default, no LLM) or 'llm'
  summarizer: heuristic       # 'heuristic' (default, no LLM) or 'llm' (one call per thread)
  min_observations: 15        # below this the LLM detector collapses to single-thread; heuristic always runs
  link_threshold: 0.5         # share of a thread's distinctive words another session's thread needs to be its parent
  complete_after_hours: 48    # active → completed if no resume_points and stale
  stale_after_days: 30        # completed → stale
  # Thread-summary sync on Stop, which fires every turn (#1187): re-send a thread
  # only after this much growth and time. SessionEnd and PreCompact ignore both.
  checkpoint_min_new_observations: 10
  checkpoint_min_interval_minutes: 5
  # Extend the heuristic detector with your own MCP server families.
  # Keys are tool names; values are family strings.
  tool_families:
    mcp__claude_ai_Datadog__search_logs: "mcp:datadog"
    mcp__slack__send_message: "mcp:slack"
  # Extra regex patterns added to entity extraction (URL hostnames + file
  # basenames are extracted by default).
  entity_patterns:
    - "service:([a-z0-9-]+)"   # Datadog services
    - "C[A-Z0-9]{8,12}"        # Slack channel IDs

search:
  recency_weight: 0.3         # how much a recent row is favoured in the fused rank
  bm25_weight: 0.7            # ...against lexical relevance
  embedding_backend: ""       # "" means AUTO-SELECT, not disabled — read the live backend
                              #   from `techne vectors status`, not from this being empty.
                              #   TECHNE_DEFAULT_EMBEDDING_BACKEND, if set, replaces auto-select.
  embedding_model: ""         # "" = the backend's default
  recall_documents_limit: 3   # librarian document cards allowed into a recall
  curated_head_slots: 3       # head positions a table="all" page reserves for the best
                              #   CURATED rows (#946). Without it a knowledge row competed
                              #   with the whole observation ledger for a slot, and an
                              #   evaluator measured gold answers ranking 1/2/7 in
                              #   table="knowledge" and dropping off the page entirely at
                              #   table="all". The page does not grow — reserved rows
                              #   displace the weakest non-curated head rows one for one,
                              #   and the tail floor is untouched. 0 restores the previous
                              #   page exactly; capped at a third of the head.
  identifier_head_slots: 2    # head positions for rows matching a RARE identifier-shaped
                              #   query token (#1078): `emit_max_chars`, `b2dcdd2`,
                              #   `reflect-drain`. Vec-first used to order those exact rows
                              #   by cosine distance, anywhere from rank 2 to off the page.
                              #   Displaces head rows like curated_head_slots; 0 restores
                              #   the previous page. A query with no RARE identifier-shaped
                              #   token is unaffected (hyphenated words and dates can be
                              #   identifier-shaped; rarity keeps most of them out).
  identifier_rare_fraction: 0.002  # a token is "rare" when fewer than this fraction of the
                              #   searched tables' rows match it (floor 5): e.g. on a
                              #   63k-row store the cutoff is ~127 rows at table="all",
                              #   so a common word like `techne` never qualifies.
                              #   Word-like terms (no digit or underscore: `well-known`,
                              #   `reflect-drain`) need half that

hooks:
  post_tool_use: true         # capture tool use as observations
  capture_bash: true          # include Bash tool calls (default on since #1020). It's what lets
                              #   techne_check_evidence confirm a claim like "tests passed" in the
                              #   same turn it's made. Checked per call; applies immediately.
  capture_read: false         # include Read tool calls. Stays opt-in — Read fires far more
                              #   often than Bash, so capturing it inflates the observation
                              #   ledger without a matching gain.
  sweep_interval_minutes: 30  # min gap between the Stop hook's sweeps for abandoned and quiet
                              #   sessions (#1218); SessionEnd always sweeps. 0 = every Stop.
  codex_grep_assist: true     # default on (#206, #1020): a PreToolUse hook that augments the
                              #   agent's own Grep with matching Codex symbols. No-op outside an
                              #   indexed repo. Re-run 'techne init' after changing it.
  codex_grep_assist_limit: 8  # max symbols injected per Grep
  codex_edit_rail: true       # default on (#335, #1020): a PostToolUse hook that, after an Edit,
                              #   injects the edited symbol's blast-radius (its dependents — "what
                              #   breaks if I change this"), only when enough depend on it and only
                              #   in an indexed repo. Checked inside PostToolUse, so a change
                              #   applies on the next edit; no 'techne init' needed.
  codex_edit_rail_min_deps: 3 # min transitive dependents before the edit rail fires (skip leaf edits)
  codex_edit_rail_limit: 10   # max dependents injected per edit (closest-first by depth)
  codex_edit_rail_exclude_globs: ["tests/*", "*/tests/*", "test_*.py"]  # test files the rail never injects (#406); the default has more
  codex_reindex_on_edit: true # default on (#301, #1020): reindexes just the edited file, so the
                              #   two codex rails above don't answer from a graph gone stale
                              #   mid-session. Checked inside PostToolUse; applies on the next edit.
  per_turn_recall: true       # default on (#109/#277, #1020): a UserPromptSubmit hook injects the
                              #   durable facts most relevant to each prompt — the DYNAMIC per-turn
                              #   complement to the STABLE SessionStart block. Searches typed
                              #   prompts, pasted content (on its question lines) and subagent
                              #   hand-backs (on the report, harness frame stripped). Tool results
                              #   are covered only by inbound_recall below; see
                              #   docs/operator-guide.md for the recall rule.
                              #   Re-run 'techne init' after changing it; loads from the next session.
  per_turn_recall_limit: 5    # max knowledge rows injected per turn
  per_turn_recall_chars: 1000 # max characters per injected row (#826, #1020). The cut lands on a
                              #   sentence or word boundary and a shortened row ends in '…',
                              #   so a truncated fact is distinguishable from a whole one.
                              #   Raising this raises per-prompt token cost on EVERY turn.
                              #   Governs at any value since #842. It used to be capped:
                              #   search() pre-truncated knowledge rows to 500, so a higher
                              #   setting changed nothing and a row landing exactly on the
                              #   cap reported itself as whole. Both are fixed; 500 is now
                              #   only the default when nothing is asked for.
  per_turn_recall_long_prompt_chars: 600 # pasted content is searched on its question lines
                              #   (#1018); a paste block always counts, text with lines
                              #   starting ❯ and ⏺ once it is longer than this. Typed
                              #   prompts are searched as is.
  per_turn_recall_floor_vec_distance: null  # relevance floor (#414): drop a hit farther than
                              #   this. null = no floor, so every search injects up to the
                              #   limit. Unset on purpose until a replay measurement sets it.
  inbound_recall: false       # opt-in (#1018): PostToolUse runs the same recall on the results
                              #   of inbound_recall_tools and on coord messages it injects —
                              #   content that arrives mid-turn, with no prompt to trigger
                              #   per-turn recall. At most once per user prompt. DORMANT until
                              #   inbound_recall_floor_vec_distance is also set; `techne doctor`
                              #   says so.
  inbound_recall_tools: [Agent, Task, WebFetch, mcp__techne__techne_inbox, mcp__techne__techne_coord_threads]
                              #   Bash, Read, Edit, Grep and other file tools are refused even
                              #   if listed.
  inbound_recall_limit: 2     # rows per inbound delivery (lands mid-turn, on top of the tool result)
  inbound_recall_floor_vec_distance: null  # the inbound rail's own floor; unset = rail dormant.
                              #   Not measured for inbound text yet, so there is no default.
  per_turn_seed: false        # opt-in (#277): nudge the agent each turn to techne_store a durable
                              #   fact the moment it emerges
  startup_directive: false    # opt-in (#643): on the first prompt of a session, tell the agent
                              #   how to use techne's tools, once
  timeout_s: 5.0              # wall-clock budget for a hook (grep-assist / per-turn recall degrade to no-op if slow)

conflict:                     # the contradiction rail — which candidate rows reach your model
  model: ""                   # no effect: no conflict check reads it. It is still an
                              #   egress-selecting key; see Operator-owned config below.
  max_comparison_candidates: 20  # how many matched rows are compared per check
  min_shared_keywords: 1      # floor on shared content tokens for the no-tags fallback path
                              #   (#933). 1 is the implicit floor it replaces, so leaving it
                              #   alone changes nothing. Below 1 is REFUSED rather than coerced:
                              #   it does not loosen the filter, it removes it. Raising it makes
                              #   the fallback stricter — fewer, more topical candidates.
  max_items_per_emit: 20      # cap on items in one emit payload
  log_raw_response: true      # keep the model's unparsed reply for debugging

sync:
  adapter: noop               # or 'filesystem'; custom adapters via entry points
  allow_unlisted_adapter: false  # true permits a non-built-in adapter (default deny)
  allowed_sinks: []           # `techne.outbox_sinks` entry-point names allowed to load
  allow_unlisted_sinks: false # true loads every installed sink
  flush_budget_s: 0           # seconds the session-end hook may spend delivering to sinks;
                              #   0 = unbounded. Set it (e.g. 2) when a sink makes a network
                              #   call per row; undelivered rows wait for the next session end
                              #   (or techne.api.publish()).

archivist_publish_tags: []    # publish lane (#1298): live knowledge with any of these tags is
                              #   enqueued to `sink:archivist_publish` for a network archivist.
                              #   [] = off. Needs a package that registers that sink.
archivist_query_heap_bytes: 67108864  # SQLite heap cap for the techne_archivist_query worker (#1313)
archivist_query_timeout_s: 10         # the worker is killed after this many seconds

recall:                       # which sources recall consults, in what order (#1170)
  order: []                   # [] = the built-in ladder, then any allowed plugged-in source
  allowed_sources: []         # `techne.recall_sources` entry-point names allowed to load
  allow_unlisted_sources: false
  fill: 10                    # a `fallback: true` source runs only below this many rows
  source_limit: 5             # rows asked of each plugged-in source
  source_timeout_s: 3.0       # bound on each plugged-in source call
```

Candidates are **ranked before truncation** as of 0.17.0 (#933) — by shared-token count, with an
overlap-coefficient tiebreak and an id tiebreak for determinism. Previously the SQL carried no
`ORDER BY`, so `max_comparison_candidates` kept whichever rows SQLite happened to return. This
changes the order reaching the model on every conflict check, not only when truncation bites.

---

### Operator-owned config (egress-selecting keys)

The keys that choose **where memory can go**, or what reaches the model's context — `sync`
(the whole block, so `sync.allow_unlisted_adapter`, `sync.allowed_sinks` and
`sync.allow_unlisted_sinks` ride with it), `connections`, `llm_api_base`, `llm_api_key`,
`model`, `model_engine`, `reflect.model`, `conflict.model`, `custodian.model`,
`custodian.rail_models`, `revise`, `archivist_db_path`, `standalone`, `archivist`, `archivist_publish_tags`, `recall.allowed_sources`,
`recall.allow_unlisted_sources`, `stores` — can be pinned in a `config.operator.yaml` that techne honors **only
while the file is provably not writable by the process reading it**. Resolved in order:

```
/etc/techne/config.operator.yaml     # the only real lock
$TECHNE_OPERATOR_CONFIG              # convenience; an agent can bypass with `env -u`
<techne_home>/config.operator.yaml   # convenience; bypassable via TECHNE_HOME
```

A layer that exists but **is writable by us fails CLOSED** to the built-in defaults rather
than deferring to `config.yaml`. `config.yaml` keeps its own values on disk either way — an
enforcing layer never destroys the file it overrules. `techne doctor`'s `config:trust` check
names the tier in force and the lever that actually applies to it.

> **Pin the WHOLE set or not at all.** An omitted key reverts to its **built-in** value; it
> does not fall back to `config.yaml`. Watch `stores` especially: an omitted store DSN does
> not error — it opens a new empty database at `<data_dir>/<domain>.db`, so domain memory
> *looks* intact and is not.

`recall.order`, `recall.fill`, `recall.source_limit` and `recall.source_timeout_s` are
deliberately not governed: they only rank and bound sources that are already admitted.

**Removed (#1074):** `search.expansion_ratio`, and the `sync.auth` / `sync.audience` fields.
None of them reached any code. Configs carrying them still load.

**Removed (#1262):** `sources` (`sources.claude_code_transcripts`). Nothing read it. Configs
carrying it still load, and the block is written back unchanged.

**Removed in 0.13.0:** `search.mmr_lambda`. It round-tripped through `config.yaml` and was
never passed to any search function, so setting it was a silent no-op. Existing configs
carrying the key still load; it is ignored, as it was in effect before.

### What credential redaction does not catch

`redact_credentials()` (`techne/core/redaction.py`) finds secrets by their shape: a known
token prefix (`sk-ant-`, `ghp_`, `AKIA`), a PEM block, an `Authorization:` header, a
password in a URL, or a value assigned to a name like `*_TOKEN`, `*_PASSWORD` or
`api_key`. A secret with no shape it recognises is stored as captured. For example:

- a value under a name the patterns don't list, such as `DB_PASS=…`;
- a bare value with no name next to it, such as the output of `cat` on a token file;
- `password=` followed by fewer than 8 characters;
- a webhook URL whose secret is a path segment.

Such a value lands in the `observations` table of `techne.db`. From there it can reach
anything built from observations, such as thread summaries and knowledge reflected from a
session, and through those it can leave the machine: the outbox sync, and the archivist
publish lane when the row carries a tag in `archivist_publish_tags`. Redaction is a best-effort
filter, not a confidentiality guarantee. Keep secrets out of tool output where you can (read
them into environment variables instead of printing them). `techne scrub-credentials`
re-applies the current patterns to stored rows, so it catches a shape only once a pattern
for it exists.

Matching known secret values by hash, so that a shapeless secret is caught too, is
proposed in issue #1364 and not built yet.

## Model use — the agent's own model by default

techne's "thinking" features — reflecting a session into durable memory, deduping/merging knowledge ("sleep"), evidence-checking claims — **default to the model already running the agent.** techne renders a prompt, the agent answers it with its own model, and feeds the result back (the `*_emit` / `*_ingest` MCP tools). **No API key, no second model, no extra inference bill.** This is the recommended path and needs no extra dependency.

### Optional operator-model path (`[llm]`)

For **autonomous or headless runs** — a scheduled consolidation, a batch backfill, a background service — there's no live agent to answer the prompt, so techne can drive a model *itself* via [LiteLLM](https://github.com/BerriAI/litellm). Install the extra and set `model`:

```bash
pip install -e ".[llm]"
```

```yaml
model: claude-haiku-4-5-20251001      # any LiteLLM model id (Anthropic / OpenAI / Ollama / Bedrock / Vertex …)
llm_api_base: http://litellm:4000     # optional: route through a LiteLLM proxy for budget/observability
llm_api_key: sk-your-virtual-key      # optional; omit to use the provider's env var (e.g. ANTHROPIC_API_KEY)
```

Without the `[llm]` extra, the operator path degrades gracefully — the resident (agent's-own-model) path covers everything an interactive session needs. Switch providers by changing the one `model` line.

### The nightly memory check

`techne custodian revise` finds stored facts that newer ones have overtaken. Run it from cron,
launchd or a systemd timer; it needs no agent session. It is off until both models are set.
The first run reads only what was stored in the last day. Older facts are compared with those,
but aren't checked themselves:

```yaml
revise:
  screen_model: openai/small-model    # reads every new fact against 20 older ones
  judge_model: openai/better-model    # gives the verdict on what the screen flags
  max_new_facts: 60                   # new facts read per run; the rest wait
  max_judged: 18                      # new facts judged per run; this bounds the cost
  timeout_seconds: 180                # limit for each model call
  repos:                              # what the source checks may look at
    acme/app: ~/src/app               #   name -> local clone; "owner/repo" allows GitHub too
  hosts:
    box: me@box.example               #   name -> ssh destination, for container state
  folders:
    - ~/notes                         #   files that may be read
```

**What it changes.** Nothing by itself. Corrections wait as candidates (`techne reflect review`),
with the old text kept. The note in `reports/` under your data directory (`~/.techne` by default) starts with what needs you.

**What it can look at.** Only the repos, hosts and folders you list. The model picks lookups from
a fixed list and techne runs them, read-only; it never gets a shell. Paths that look like they
hold secrets are refused, and evidence is redacted before a model sees it. Fact text and the
lines it looks up do go to the models you name. Repos are read at `origin/main`, which it
fetches first. GitHub lookups use your `gh` login, and container lookups use your ssh keys and
need `docker` on that host.

**When it fails.** It stops after three failed calls in a row and picks up there next time.
`techne doctor` shows the last run, and reads stale after two days without one.

### Claude Code engine (`model_engine: claude-code`)

If you use Claude Code, techne can run its own model calls through your `claude` CLI
instead of LiteLLM, with no API key and no `[llm]` extra:

```yaml
model_engine: claude-code
model: haiku                    # a Claude alias or id, passed to `claude -p --model`
custodian:
  model: haiku                  # the per-rail model keys work the same way
```

This covers every call techne makes itself: LLM thread detection and summaries,
session-end reflection, the headless custodian rails and the nightly memory check. The
resident path is unchanged.
Each call runs `claude -p`, normally on your Claude Code login, so it counts against
your plan's usage limits. `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` are not passed
to it even when they're set, because `claude -p` would otherwise bill that key instead
of the plan. Only those two are withheld: if your Claude Code is set up another way,
for example Bedrock, Vertex or Foundry (`CLAUDE_CODE_USE_*`), a
`CLAUDE_CODE_OAUTH_TOKEN`, a named `ANTHROPIC_PROFILE` or the federation variables,
these calls use that too.
Settings files are ignored, so an `apiKeyHelper` or a settings `env` key does not apply
either. techne never stores or logs your credentials. `llm_api_base` and
`llm_api_key` are LiteLLM settings and aren't used by this engine. The call is isolated so it
can't feed techne: user, project and local settings are ignored (so techne's hooks
don't fire), no MCP servers or tools load, no session transcript is written, and it
runs from a temporary directory.

`techne doctor` reports `model:engine`. It reads broken if `claude` is not on PATH,
and when `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN` is set in its environment, it
names the variable and says it is withheld from these calls.
`model_engine` is egress-selecting, so it can be pinned in `config.operator.yaml`
(see [Operator-owned config](#operator-owned-config-egress-selecting-keys)).
