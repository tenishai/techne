# Operator guide

*Habits we learned running techne on our own machines — read this after
[welcome.md](welcome.md), alongside the [reference](https://github.com/tenishai/techne/blob/main/docs/reference.md).*

The [welcome guide](welcome.md) tours what techne does. This guide is narrower:
the recommended hook configuration, and five things that cost us real time
before we wrote them down. None of it is techne-internal — it is how to run an
agent that has techne, without the traps.

---

## Recommended configuration

These hooks ship **on by default**. Each one is a small, best-effort injection
into your agent's context; none of them block a turn, and all of them degrade
to a no-op on error.

| Hook | What it does for you | What it costs |
|---|---|---|
| `hooks.per_turn_recall` | On every prompt, searches memory against what you typed and injects the most relevant durable facts. This is the one that makes memory feel present — without it, the agent has to decide to call `techne_recall` itself, and in practice it mostly doesn't (see [the recall rule](#the-recall-rule-and-its-limit) below). | Up to `per_turn_recall_limit × per_turn_recall_chars` extra context per turn (default 5 × 1000 = 5,000 characters), plus one search inside the hook's 5-second budget. |
| `hooks.capture_bash` | Records Bash calls live, during the turn, so `techne_check_evidence` can verify a claim like "tests passed" in the same turn it is made. The transcript backfill captures the same calls later either way — this setting is about *when* they become visible, not whether they get captured at all. | A bigger observation ledger. `capture_read` stays off by default for the same reason: Read fires far more often than Bash, and capturing it would inflate the ledger without a matching gain. |
| `hooks.codex_grep_assist` | When the agent greps for a symbol, it also gets the matching code-graph symbols (definition, signature, file) injected before the grep result comes back. | Only fires in repos you have indexed with `techne codex index <repo>`. |
| `hooks.codex_edit_rail` | After an edit, shows what depends on the changed symbol — "what breaks if I change this." Fires only when there are at least 3 dependents, so leaf edits stay silent. | An injection per non-leaf edit. Needs an indexed repo. |
| `hooks.codex_reindex_on_edit` | Re-indexes just the file you edited, so the two codex rails above don't answer from a stale graph between sessions. | A reindex after each edit. |
| `hooks.per_turn_recall_chars` | Default is 1000, not the code's historical 450. Longer injected facts mean fewer get cut before the part that matters — a truncated row still ends in `…`, so you can always tell. | Raises the per-prompt ceiling above (1000 vs 450 chars per row, at the same row limit). |
| `hooks.coord_on_prompt` | Shows unread messages from peer sessions at the start of every turn, not only after a tool call, so a turn the agent answers without tools, or a session sitting at the prompt, still sees a peer's claim on a branch. Each message is shown once per session, whichever hook gets there first. | One indexed read per prompt; turn it off only if you run no peer sessions. |
| `hooks.coord_max_age_hours` | Not a switch: a broadcast from a peer session older than this many hours (default 24) is not shown automatically. It stays unread, the session-start banner counts it, and `techne_inbox` still returns it. A message sent to the session itself is shown whatever its age. | Set it higher if your sessions are often away for more than a day; `0` shows everything. |
| `hooks.context_max_chars` | Not a switch: the most text the PostToolUse hook adds in one go (default 9000). Claude Code saves anything over its cap (reported as 10,000 characters) to a file and shows the agent a short preview, so techne puts peer messages first and lets due reminders fill what is left; the rest become one "N more reminders due" line and come back later. | Raise it only if your Claude Code shows hook context whole above 10,000 characters. |

**Three more capabilities exist and are worth knowing, but stay opt-in** — turn
them on if the shape fits your work, not by default (`capture_read`, above, is the
fourth). `techne capabilities` tracks 8 hook capabilities and `inbound_recall` is not
one of them, which is why [welcome.md](./welcome.md) counts 3 opt-in where this page
lists 4:

| Hook | What it does | Why it isn't default |
|---|---|---|
| `hooks.per_turn_seed` | Nudges the agent to write down a durable fact or decision the moment it emerges, instead of waiting for the end-of-session reflect pass to reconstruct it from the transcript. | Narrower payoff than `per_turn_recall`, and easy to get chatty if the agent over-triggers it. |
| `hooks.startup_directive` | On your first prompt of a session, tells the agent how to use techne's tools — once, then silent for the rest of the session. | Most agents pick this up from `AGENTS.md`/`CLAUDE.md` already; the hook is for clients that don't load one. |
| `hooks.inbound_recall` | Runs recall on content that arrives mid-turn: the results of subagent (`Agent`/`Task`), `WebFetch`, `techne_inbox` and `techne_coord_threads` calls, and coord messages. Injects at most `inbound_recall_limit` rows (2), at most once per user prompt. | It stays **dormant until `hooks.inbound_recall_floor_vec_distance` is also set**, and `techne doctor` reports `hook:inbound_recall` as dormant for that reason. Without a floor every search returns rows, which on text nobody asked a question with is noise, and the right floor for inbound text has not been measured yet. |

Run `techne capabilities` to see this list against **your own store** — what's
on, what's off, and (for what's off) the actual numbers from your ledger that
make the case for turning it on. Run `techne capabilities --json` for the same
report as data.

The report also checks three things that are not hook flags, by looking at the
machine: `vectors_backend` (is an embedding backend installed, or is search
keyword-only), `vectors_model` (is its model downloaded), and
`single_memory_layer` (is Claude Code's auto-memory running beside techne; not
checked under `spool-primary`). Each comes with the command or setting that
fixes it.

**Leaving something off on purpose** is a legitimate choice, so you can say so:
`techne capabilities ack per_turn_seed --reason "too chatty"`. The item stays in
the report, marked as your choice, and stops counting toward the session-start
"N capabilities are off" line. Acknowledgements don't expire; `techne
capabilities unack <flag>` takes one back. An agent can record the same thing
through the `techne_capabilities` tool, but only after you've said so.

**Turning any of this off** is one line in `~/.techne/config.yaml`. On an install
upgraded from 0.17.0 or earlier, run `techne init` first: until it rewrites the old
full config.yaml, each load un-pins a value that was once a default, so a `false` typed
there does not take effect (`techne doctor` names any such key). After init it stays
pinned (#1070).

```yaml
hooks:
  per_turn_recall: false
  capture_bash: false
  codex_grep_assist: false
  codex_edit_rail: false
  codex_reindex_on_edit: false
```

> **Two of these need `techne init` and a new session; the rest apply on the
> next tool call.** `per_turn_recall` and `codex_grep_assist` decide which hooks
> are registered in Claude Code's `settings.json`, and Claude Code loads that
> hook chain at session start, so run `techne init` and restart after changing
> either. `techne status` warns if config and the registered hooks have drifted
> apart. `capture_bash`, `codex_edit_rail` and `codex_reindex_on_edit` are read
> by the always-registered PostToolUse hook each time it runs, so they apply
> immediately, mid-session, with no init.

`techne init` also handles two related setup steps for you: it downloads the
embedding model once so vector search works without a separate step (pass
`--no-vectors` to skip the download on a slow or offline connection), and it
asks before turning off Claude Code's own auto-memory rather than doing it
silently — see [why that matters](#turn-off-claude-codes-own-auto-memory)
below.

### Turn off Claude Code's own auto-memory

Running Claude Code's own auto-memory (`autoMemoryEnabled` in
`settings.json`) alongside techne is two parallel memory layers writing and
reading independently, which causes drift between them and can double-inject
the same fact from both sources. Turn `autoMemoryEnabled` off if techne is
your memory layer. `techne init` offers to turn it off for you, and never
flips it silently. It only asks when both ends are a terminal; otherwise it
prints the recommendation. Under `spool-primary` (below) it does not offer,
because techne is then deliberately working alongside that memory.

Moving from `spool-primary` to techne alone does not bring Claude Code's
memory with you. Your `MEMORY.md` files stay where they are. `techne memory
sync` mirrors one project's files for the claim-gate only, and nothing serves
them back into context. techne writes memory of its own only with
`reflect.enabled: true` in `~/.techne/config.yaml`. To switch: turn reflect on,
set `autoMemoryEnabled: false` in `~/.claude/settings.json`, then run
`techne init --platform claude-code --posture observe`. Passing the posture
matters: a bare `techne init` re-detects the memory files and resolves back to
`spool-primary`.

This is not the same question as whether techne *detects* existing CC memory
files: `techne init` always checks the project directory for them
(`find_curated_memory_files`), and if it finds any, sets techne's own posture
to `spool-primary` — which silences techne's unattended auto-promote so it
never drifts against CC's authored memory, regardless of whether
`autoMemoryEnabled` is on. That is a safety net for coexistence, not a
substitute for turning auto-memory off. `techne status` prints the resolved
posture (`Posture: observe` or `Posture: spool-primary`) so you can see which
one is active.

### Checking it works

```bash
techne doctor          # per-subsystem liveness: each active hook reports live /
                        # dormant / stale / unobservable, with a remedy if it isn't live
techne capabilities     # what's on, what's off, and what turning on the rest would buy you
```

`techne doctor`'s liveness checks are the ground truth for "is this actually
running," not just "is it configured" — a hook can be enabled in
`config.yaml` and still be missing from Claude Code's `settings.json` (a
stray edit, an interrupted `init`), and liveness catches that the way a
config read cannot.

**Exit code.** `techne doctor` exits 0 when every subsystem is live or
dormant, and 1 when any is stale, unobservable,
broken or could not be checked, or when storage has duplicate-row debt. On
Claude Code with techne's hooks installed, hook registration drifting from
config also exits 1; elsewhere drift is reported but not counted. Dormant means
off by config, or not run yet: a hook that has never fired before any session has
finished, on a store under 7 days old, and a rail that has never produced while the
store is younger than that rail's interval (#1318). So doctor exits 0 straight after
install. A hook or rail that ran before and then went quiet still fails, and so does a hook
other than the compaction hooks that has no record once a session has finished;
`session_start` fails as soon as its session moves on without it. Dormant is
healthy; unobservable is a failure by decision (techne#468: a rail that cannot
report is unfinished). So a non-zero exit on a working install names a real
finding, and `techne doctor` can gate CI as-is (techne#877). Its advisory
sections, such as supersessions declared only in prose, never change the exit
code.

**`hook:pre_compact` and `hook:post_compact` often read DORMANT**, with `idle: no
compaction since <date>` or `idle — no compaction recorded yet`. Those hooks run only
when a session compacts, and a session with a 1M-token context can run a long time
without one, so no recent run is not a fault (#1075). A compaction hook that ran and failed
still reads BROKEN. LIVE only means the hook ran recently. Its last outcome tells you more:
`ok` means a checkpoint was there to restore from, `noop:no-checkpoint` means there was
none. The restore itself reaches the model through SessionStart, which Claude Code fires
with `source=compact` after every compaction (#1242).

`techne doctor` also lists the keys your `config.yaml` pins. On an install upgraded from
0.17.0 or earlier it names any key whose value in the file is not the value in effect,
until `techne init` rewrites the file.

---

## The recall rule, and its limit

Tell your agent, in its own instructions file: **call `techne_recall` before
answering from belief.**

`per_turn_recall` (above) does part of this automatically. It hooks
`UserPromptSubmit`, so it searches whatever arrives as a prompt:

- **Typed prompts** are searched as typed.
- **Pasted content** (a `<pasted_content>` block, or a long paste of a Claude
  Code transcript) is searched on its question lines, with techne's own
  injected rows stripped out first, so a pasted recall block does not re-select
  the rows it already names (#1018).
- **A subagent hand-back** that arrives as a prompt is searched on the report,
  with the harness frame around it stripped; so is a peer session's message
  (#1080).

What never arrives as a prompt gets nothing from this hook: tool results, a file
the agent just read, a page it fetched. `hooks.inbound_recall` (opt-in, above)
covers subagent, `WebFetch` and inbox results once you set its floor; nothing
covers `Read` or `Bash` output.

The rule still matters with all of that on. An agent that relies on the hook
calls `techne_recall` close to never, because the hook already answers every turn
that looks like a question. Measured before the paste and hand-back fixes: one
full session with the hook on made zero explicit `techne_recall` calls across
roughly 3,500 transcript lines. When the source of truth is something the hook
did not see — a file you just read, a tool's output, a question buried in a long
report — say so and call `techne_recall` yourself.

---

## Knowledge-row vs. issue references

`techne#N` renders knowledge rows as `⟦techne#N⟧` in the context it injects.
That means a bare `#N` is ambiguous between *a GitHub issue* and *a knowledge
row* the moment both numbering spaces exist in the same conversation.

The rule that matters for anything a **machine** parses — PR bodies, commit
messages, issue bodies, review comments — is narrower than a style
preference: GitHub's closing keywords (`Closes #N`, `Closes owner/repo#N`)
match only that exact shape. A PR body once decorated the reference
after `Closes` with an emoji marker and bound no issue at all — it merged with issue #831 still open, past several
review passes, because the text reads correctly to a person and fails
silently for the parser. Use plain `issue #N` and `knowledge #N` (or
`owner/repo#N` for a closing keyword) in anything machine-read. A decorated
or prefixed reference is fine in a chat reply or a message to another agent,
never in text GitHub or a script has to match exactly.

---

## The model-pin trap

Two independent ways a "pinned" model quietly isn't:

1. **A floating alias resolves at session start.** `"model": "opus"` in
   `~/.claude/settings.json` (Claude-Code-specific) picks whatever `opus`
   currently means the moment a session starts — not what it meant when you
   set it. A long-lived session, or a fleet you don't restart often, drifts
   onto a newer model with nobody choosing it.
2. **A `--model` launch flag beats the settings pin.** Even with a full model
   ID pinned in settings, a launcher or script that passes `--model opus` on
   every start overrides it — the alias wins at launch time regardless of
   what settings.json says. One fleet pinned a full model ID in settings but
   launched every session with `--model opus` on top of it; the pin never
   actually took effect, and every session moved to the next model the day
   it shipped, with nobody choosing it.

Pin **and** launch with a full model ID, never an alias, on both sides. To
check what a session actually ran — not what you intended — read the `model`
field in its session JSONL rather than trusting the launch command or the
settings file in isolation.

---

## Read prompting guidance, don't recall it

Per-model prompting behavior changes between model releases, and it is easy
to get wrong from memory: what worked as a steering instruction for one model
can be a no-op, or actively counterproductive, for the next. If your
toolchain ships versioned prompting guidance (Claude Code's bundled
`claude-api` skill carries `shared/prompt-audit.md` and
`shared/model-migration.md` for this reason), read it fresh rather than
relying on what you remember about a model's quirks — the guidance updates
with the tool; your memory of last quarter's advice does not. Re-check any
instruction block you wrote for steering a specific model after a model
change, rather than assuming it still applies.

A related trap: never write a model's identity or knowledge cutoff into a
long-lived instructions file (`CLAUDE.md`, `AGENTS.md`). Those files are
injected into every session, so a cutoff or model-name claim that was true
when you wrote it becomes a standing source of confusion the moment the
underlying model changes and the file doesn't. Read the model's own
self-report for that information instead.

---

## Imports can fail silently

**Claude-Code-specific.** A `CLAUDE.md` line like `@AGENTS.md` imports another
file's contents into context — and if the path doesn't resolve, the failure
is invisible: no error, no warning, just an import that silently did
nothing. That reads identically to one that worked, until an agent visibly
doesn't know something the imported file was supposed to teach it. Put a
one-line fallback after every import:

```
@AGENTS.md
(If this import did not resolve, read AGENTS.md directly.)
```

---

## Where to go next

- **[welcome.md](welcome.md)** — the first-timer tour: the memory loop, the
  four functions, the features you'd never find on your own.
- **[Reference](https://github.com/tenishai/techne/blob/main/docs/reference.md)** and **[configuration](https://github.com/tenishai/techne/blob/main/docs/configuration.md)** — the full reference: every CLI command and
  config key, including the complete `hooks:` block this guide summarizes.
- **[AGENTS.md](../AGENTS.md)** (`techne guide AGENTS`) — the agent-facing
  version of everything in this guide, short and imperative, plus the doc's own
  silent-failure triggers.
- **`techne capabilities`** — what's on, what's off, and what turning on the
  rest would buy you, measured against your own store.
