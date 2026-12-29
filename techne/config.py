"""Configuration management for techne."""

import copy
import os
import sys
from dataclasses import MISSING as _NO_FACTORY
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, Literal, get_args

import yaml

from techne._lazylog import get_logger
from techne.config_migration import (
    CONFIG_VERSION,
    MISSING,
    RETIRED_KEYS,
    VERSION_KEY,
    ConfigMigration,
    backup_config,
    is_section,
    migrate_raw,
    needs_migration,
    same_value,
)
from techne.security import config_trust
from techne.security.config_trust import TrustVerdict

log = get_logger(__name__, null_handler=True)

# THE LIBRARY NULLHANDLER IDIOM, NARROWED (techne#964).
# Without a handler anywhere on the chain, stdlib logging falls back to
# `logging.lastResort`, a WARNING-level handler that writes to stderr -- so a
# `log.warning` in this module reached the operator's terminal by itself, and any
# code that ALSO printed produced two copies of one message. Attaching a
# NullHandler to THIS MODULE'S logger makes that fallback unreachable for it, so
# the caller that needs operator visibility prints explicitly and gets one copy.
#
# It does not suppress anything an embedding app configures: NullHandler does not
# stop propagation, so records still reach the app's own root handlers.
#
# SCOPED TO THIS MODULE'S LOGGER, NOT THE `techne` TREE, AND A PRE-PASS IS WHY.
# The idiom is normally applied at a library's TOP-LEVEL logger, and that is what
# the first attempt did. It is wrong HERE for a reason specific to this codebase:
# techne uses `lastResort` as a real operator-facing output channel at 52 other
# sites, so attaching at "techne" silenced all of them the moment this module was
# imported -- which is nearly always. Fixing one duplicate by muting 52 warnings
# is a bad trade and was not the intent. Scoping to "techne.config" is therefore
# strictly MORE conservative than the idiom it is drawn from.
#
# THE COST FALLS ON THE NEXT AUTHOR OF THIS FILE, AND NO TEST CAN CATCH IT.
# `techne.config` is now the one logger in the package that cannot reach an
# unconfigured operator. A `log.warning` added anywhere in THIS file will be
# silently invisible in a CLI run, where the identical line in
# `techne/core/checks.py` reaches stderr through lastResort. Any future log call
# here that an operator must see needs its own explicit print alongside it. The
# failure mode is an ABSENCE of output, which nothing is asserting on.
# Attached by get_logger(null_handler=True) above, on first use (issue 1192).

Platform = Literal["claude-code", "codex", "standalone", "cabal", "opencode"]

# Single source of truth for the valid platform strings. The config validator
# and the CLI `--platform` choices both derive from this so they can't drift
# from the Literal (they did — the CLI list was missing entries). Add a new
# client here and it propagates everywhere.
PLATFORMS: tuple[str, ...] = get_args(Platform)

#: The platform whose hook mechanism is settings.json registration. Named rather
#: than spelled inline at each guard so a rename is caught by the type checker
#: (the annotation forces it to stay a member of ``Platform``) instead of by an
#: operator whose drift check silently stopped guarding. (#469 review 8.)
CLAUDE_CODE: Platform = "claude-code"


def techne_home() -> Path:
    """Root dir for techne state. TECHNE_HOME overrides the default ~/.techne so
    multiple agents on one OS user can each own a separate store — an agent's
    root is env/identity-defined, not equal to the user's home (techne#112)."""
    env = os.environ.get("TECHNE_HOME")
    return Path(env).expanduser() if env else Path.home() / ".techne"


# Import-time snapshots, kept for back-compat with external importers. Code that
# must honor a TECHNE_HOME set after import — the MCP server, CLI, and hooks, all
# of which go through Config.load() — resolves via techne_home() at call time.
DEFAULT_DIR = techne_home()
DEFAULT_DB = DEFAULT_DIR / "techne.db"
DEFAULT_CONFIG = DEFAULT_DIR / "config.yaml"


#: (key, path, home) triples already warned about in this process. Hooks are a fresh
#: process per event and load config once, so this does nothing for them; it is for
#: CLI commands that load config twice in one run (the group callback, then `init`
#: or `watch` again), which would otherwise print the same warning twice.
_WARNED_OUTSIDE_HOME: set[tuple[str, str, str]] = set()


def _warn_if_outside_home(key: str, value: Path, home: Path) -> None:
    """Warn on stderr when an explicit TECHNE_HOME is overridden by config.yaml (#947).

    Only when TECHNE_HOME is set in the environment: without it there is no
    relocation for a persisted path to defeat. Warns and does not re-root, because
    the file cannot tell a copied default from a store deliberately kept elsewhere.
    Goes to stderr and the log, never stdout, which hooks and the MCP server use.
    """
    if not os.environ.get("TECHNE_HOME"):
        return
    try:
        value.expanduser().resolve().relative_to(home.expanduser().resolve())
        return
    except ValueError:
        pass
    sig = (key, str(value), str(home))
    if sig in _WARNED_OUTSIDE_HOME:
        return
    _WARNED_OUTSIDE_HOME.add(sig)
    msg = (
        f"techne: config.yaml sets {key}: {value}, which is outside TECHNE_HOME={home}. "
        f"techne is using {value}. If this config was copied from another home, delete "
        f"the {key} line so it follows TECHNE_HOME (techne#947)."
    )
    # ONE COPY PER KEY, NOT TWO (techne#964). Grip saw four long lines before every
    # command from a config setting both db_path and data_dir. Neither hypothesis in
    # that issue was right: the memo above is correct and config is loaded once. The
    # duplicate was that BOTH EMITTERS LANDED ON THE SAME STREAM -- `log` here is
    # STDLIB logging, unconfigured in a CLI run, so `logging.lastResort` (a
    # WARNING-level _StderrHandler) already wrote the record to stderr and the print
    # repeated it.
    #
    # THE FIRST FIX FOR THIS WAS WRONG AND IS WORTH RECORDING. It made the print
    # conditional on `log.hasHandlers() or not log.isEnabledFor(WARNING)` and claimed
    # to over-warn but never under-warn. Measured, three handler-less configurations
    # silenced it completely -- the operator saw NOTHING:
    #
    #   logging.lastResort = None            (a real idiom for muting library output)
    #   logging.lastResort.setLevel(ERROR)
    #   a Filter on this logger rejecting records
    #
    # In each, hasHandlers() is False and WARNING is enabled, so the print arm was
    # skipped while lastResort emitted nothing. Those are regressions against the
    # pre-#964 code, whose print was unconditional. For a message that exists to stop
    # silent writes to the wrong store, under-warning is the one failure that matters.
    #
    # SO THE CONDITION IS GONE. The NullHandler (see above) is attached when the
    # logger is first used, which is the log.warning below, before its record is
    # emitted. So lastResort can never fire for this logger, which is what makes an
    # unconditional print correct rather than duplicative: the logging stack no longer writes to
    # stderr on our behalf in ANY configuration, so the print is the single copy.
    # An embedding app that installs its OWN stderr handler sees two lines -- that is
    # its logging choice, and over-warning there is the right side to err on.
    log.warning(msg)
    print(msg, file=sys.stderr)


def _positive(key: str, value):
    """A config number that must be above zero, or a ValueError naming the key."""
    if value <= 0:
        raise ValueError(f"{key} must be positive; got {value!r}.")
    return value


@dataclass
class SyncConfig:
    adapter: str = "noop"
    url: str = ""
    path: str = ""
    #: Permit a sync adapter that is NOT one of techne's built-ins (techne#389).
    #: Defaults False, i.e. DEFAULT-DENY. See `sync.adapter.load_adapter` for why
    #: this is the boundary that exists rather than the ALLOW_REMOTE flag #389
    #: originally sketched. Governed by the operator layer: `sync` is a whole-block
    #: entry in EGRESS_KEYS, so this sub-key is covered with it.
    allow_unlisted_adapter: bool = False
    #: Outbox sinks from installed packages (`techne.outbox_sinks` entry points,
    #: techne#1172) are refused unless named here, by ENTRY-POINT name, or unless
    #: `allow_unlisted_sinks` is set. A sink receives outbox payloads, so loading
    #: one is the same egress decision as an adapter. Covered by the operator
    #: layer with the rest of the `sync` block.
    allowed_sinks: list[str] = field(default_factory=list)
    allow_unlisted_sinks: bool = False
    #: Seconds the session-end hook may spend delivering outbox rows to sinks (#1298).
    #: Rows not reached stay pending for the next session end. 0 = unbounded, which
    #: suits local sinks; set it when a sink makes a network call per row.
    flush_budget_s: float = 0.0
    # `auth`, `audience` and an `extra` catch-all for other `sync:` keys lived here
    # until techne#1074 and reached nothing: every `load_adapter` call passes only
    # `url`, `path` and `allow_unlisted`. A config.yaml that still carries them
    # keeps them on disk (Config.save writes unrecognised keys back unchanged);
    # techne does not read them.


@dataclass
class RecallOrderEntry:
    """One source in `recall.order` (techne#1170). ``fallback`` sources are consulted
    only when the sources before them returned fewer than `recall.fill` rows."""

    name: str
    fallback: bool = False


@dataclass
class RecallConfig:
    """Which sources recall consults, in what order, and which plugged-in ones may
    load at all (techne#1170).

    An empty `order` with no allowed source loaded keeps today's behaviour exactly.
    An empty `order` with a source loaded consults the built-in ladder (memory, the
    archivists, the librarian) and then the loaded sources, grouped by source.
    """

    order: list[RecallOrderEntry] = field(default_factory=list)
    #: `techne.recall_sources` entry points are refused unless named here, by
    #: ENTRY-POINT name, or unless `allow_unlisted_sources` is set. Recall output
    #: goes straight into the model's context, so admitting a source is an ingress
    #: decision. Same convention as `sync.allowed_sinks` (techne#1172).
    allowed_sources: list[str] = field(default_factory=list)
    allow_unlisted_sources: bool = False
    #: A fallback source runs only when the sources before it gave fewer rows.
    fill: int = 10
    #: Rows asked of each plugged-in source, and the bound on each call.
    source_limit: int = 5
    source_timeout_s: float = 3.0


@dataclass
class StoreSpec:
    """One domain store (db-per-domain, techne#88/#98). `adapter` selects the
    backend (sqlite day one; postgres/etc. later via techne#87). Empty `dsn`
    defaults to <data_dir>/<domain>.db."""

    adapter: str = "sqlite"
    dsn: str = ""


_FEDERATION_ROLES = frozenset({"team", "static"})


@dataclass
class FederationConnectionSpec:
    """One remote techne store to federate recall over (techne#222).

    role: 'team' — shared team store; 'static' — read-only reference store.
    db_path: path to the remote techne.db (opened read-only, never written). A
        relative path is resolved against techne_home() at open time (techne#332),
        so a committed config.yaml stays portable; an absolute path is used as-is.
    label: human-readable label shown in surfaced federation conflicts.
    """

    role: str  # "team" | "static"
    db_path: str  # path to remote techne.db, opened read-only
    label: str = ""


Detector = Literal["heuristic", "llm"]
Summarizer = Literal["heuristic", "llm"]


@dataclass
class ThreadConfig:
    min_observations: int = 15
    # Share of a thread's rarity-weighted words another thread must have, 0 to 1.
    # Measured 2026-12-28 on 7,250 threads: about 30% find a parent at 0.5, and below
    # 0.4 the best match was mostly an unrelated thread (issue #1432).
    link_threshold: float = 0.5
    stale_after_days: int = 30
    complete_after_hours: int = 48
    # Heuristic detector configuration. Default to heuristic + heuristic so
    # techne works out of the box without an LLM API key.
    detector: Detector = "heuristic"
    summarizer: Summarizer = "heuristic"
    # User extensions to the heuristic detector. tool_families overrides /
    # extends DEFAULT_FAMILIES; entity_patterns is a list of regex strings
    # added to DEFAULT_ENTITY_PATTERNS.
    tool_families: dict[str, str] = field(default_factory=dict)
    entity_patterns: list[str] = field(default_factory=list)
    # Thread-summary sync checkpoints (techne#1187). Claude Code's Stop fires every
    # turn; a thread is re-sent on Stop only once it has grown by this many
    # observations since it was last enqueued AND this many minutes have passed.
    # SessionEnd and PreCompact send every thread with new work regardless.
    checkpoint_min_new_observations: int = 10
    checkpoint_min_interval_minutes: int = 5


@dataclass
class HookConfig:
    post_tool_use: bool = True
    capture_bash: bool = True
    # Default OFF on VOLUME, not maturity (techne#456): Read is far more frequent
    # than Bash, so capturing it inflates the observation ledger without a
    # matching gain. capture_bash is ON by default (#1020); Read stays off — turn
    # it on if you want the coverage and accept the row count.
    capture_read: bool = False
    # Hard wall-clock budget for any single hook process.  If the hook exceeds
    # this many seconds (SQLite contention, slow LLM call, stalled network) a
    # SIGALRM fires and the hook exits 0 silently.  Overrides the
    # TECHNE_HOOK_TIMEOUT env-var default (5.0 s) when set explicitly.
    timeout_s: float = 5.0
    # Minimum minutes between the Stop hook's maintenance sweeps
    # (close_abandoned_sessions + finalize_quiet_sessions, issue 1218). Both only
    # touch sessions silent for 6 hours; running them every turn cost ~100 ms.
    # While finalize still finds owed sessions, every Stop sweeps until the
    # backlog is drained. SessionEnd always sweeps. 0 sweeps on every Stop.
    sweep_interval_minutes: int = 30
    # Experimental (techne#206): graph-assist on the agent's own Grep/Glob.
    # When ON, a PreToolUse hook runs a Codex symbol search for the search pattern
    # and injects matching symbols into the model's context via additionalContext.
    # Strictly best-effort — never blocks the tool. Default ON since #1020: it
    # no-ops outside an indexed repo (`noop:no-repo-db`), so it costs nothing there.
    codex_grep_assist: bool = True
    # Hard cap on the number of symbols injected per Grep/Glob (config-over-hardcode).
    codex_grep_assist_limit: int = 8
    # Mid-session codex freshness (techne#301): when ON, a PostToolUse on
    # Write/Edit/MultiEdit incrementally reindexes just the edited file into its repo's
    # codex db, so codex queries don't go stale between SessionStart reindexes.
    # Best-effort, only touches already-indexed repos + supported langs. ON by
    # default since #1020 (a small per-edit reindex; a no-op outside indexed repos).
    codex_reindex_on_edit: bool = True
    # Experimental (techne#335): codex "edit rail". When ON, a PostToolUse on
    # Edit/MultiEdit maps the edit to its enclosing symbol and injects that symbol's
    # blast-radius (transitive dependents — "what breaks if I change this") into
    # context, but only when the symbol has >= codex_edit_rail_min_deps dependents
    # (threshold-gated so leaf edits stay silent). Best-effort; never blocks the
    # tool; logs to context_injections (source=codex_edit_rail) so its utilization
    # is measurable against the other injection paths (#329/#684). Default ON
    # since #1020; it returns early when the repo is not indexed.
    codex_edit_rail: bool = True
    # Minimum transitive-dependent count for the edit rail to fire (skip low-risk edits).
    codex_edit_rail_min_deps: int = 3
    # Hard cap on dependents injected per edit (closest-first by depth).
    codex_edit_rail_limit: int = 10
    # Test-file globs the edit rail drops from its payload (issue #406), matched
    # with fnmatch against each dependent's repo-relative path AND its basename.
    # Synthetic `<module>` nodes are always dropped; they are not a path question.
    codex_edit_rail_exclude_globs: list[str] = field(
        default_factory=lambda: [
            "tests/*",
            "*/tests/*",
            "test/*",
            "*/test/*",
            "test_*.py",
            "*_test.*",
            "*.test.*",
            "*.spec.*",
            "conftest.py",
        ]
    )
    # Experimental (techne#109/#277): per-turn recall injection. When ON, a
    # UserPromptSubmit hook runs a knowledge search scoped to the submitted prompt
    # and injects the most relevant durable facts into context via additionalContext
    # — the DYNAMIC per-turn complement to the STABLE SessionStart block. Strictly
    # best-effort — never blocks the turn. Default ON since #1020: without it the
    # agent must decide to call techne_recall, and measured transcripts show it
    # does not (#1018), so an install without this rail has no working recall.
    per_turn_recall: bool = True
    # Hard cap on the number of knowledge rows injected per turn.
    per_turn_recall_limit: int = 5
    #: CHARACTER CAP PER INJECTED ROW (techne#826). Was a bare `[:200]` in
    #: `_build_context` from the day per-turn recall landed (ffcb1a6) — the only
    #: fixed number in this rail's tuning surface, and the one that decides
    #: whether a multi-step SOP arrives as a procedure or as its title.
    #:
    #: THE DEFAULT IS 1000 SINCE #1020 (at 450 a multi-step procedure still
    #: arrived as its first half; up to ~5,000 chars/turn at limit 5).
    #: BEFORE THAT IT WAS 450, RAISED FROM 200 (techne#826). An earlier version of this
    #: paragraph said "THE DEFAULT IS DELIBERATELY UNCHANGED. Five rows at 200 is
    #: ~250 tokens on EVERY prompt … raising this for everyone is a cost decision
    #: an operator should make, not a default" — and it sat twenty-four lines above
    #: a field reading 450, arguing against the change the same commit was making.
    #: Measured over 2,468 live injectable rows (median 476): a 200-cap WOULD sever
    #: 2,442 (98.9%) where 450 severs 1,305 (52.9%) — properties of the STORE, not
    #: counts of rows the rail cut. Costs ~312 tokens/turn typically, ~412
    #: typical-worst. techne#808 measures per-session context cost as already the
    #: dominant one, which is why the number is argued rather than assumed.
    #: What changed alongside it is honesty — see
    #: `_truncate_for_injection`: the cut now lands on a boundary and announces
    #: itself, so a severed row can be recognised and pulled in full rather than
    #: read as the whole rule.
    #: THERE WAS A HARD CEILING OF 500 AND techne#842 REMOVED IT. This knob now
    #: governs at any value. Kept in the past tense on purpose: the ceiling was
    #: documented here at length, and a reader who half-remembers that needs to
    #: see it retracted rather than merely absent.
    #:
    #: What it was: `search()` truncated knowledge rows to 500 at both sites that
    #: build one — `_fts_match_rows` and `search_vec` — before any caller saw them,
    #: so setting this above 500 changed nothing. Worse, a row arriving at exactly
    #: the cap looked un-truncated to `_truncate_for_injection` (whose test is
    #: `len(content) <= limit`), so it shipped severed mid-word with the `…` and
    #: the header notice both suppressed. The hook then CLAMPED to 499 to keep
    #: that arithmetic self-consistent, which encoded the bug as a contract.
    #:
    #: What it is now: `search()` takes `row_chars`, this rail passes
    #: `per_turn_recall_chars + 1`, and the +1 is load-bearing — it leaves the
    #: renderer the one character of overflow it needs to tell a severed row from
    #: a whole one. Measured on a 2,399-char row: caps 200, 500, 600 and 1200 all
    #: come back at exactly the cap, with the marker present at every one.
    #:
    #: The motivating case is the affected one: a multi-step SOP is exactly a row
    #: over 500 characters, so this knob decides whether it arrives as a procedure
    #: or as its title. Raising it now delivers more of it.
    #:
    #: The 500 that remains is the DEFAULT (`_ROW_CHAR_CAP`), which still applies
    #: to observation and thread rows unconditionally — those are the tool ledger,
    #: and this knob deliberately does not move them.
    per_turn_recall_chars: int = 1000
    #: techne#1018 — pasted content is searched on its question lines rather than
    #: whole (see techne/hooks/_recall_query.py for the measurement). A pasted
    #: block always counts; text with lines starting with Claude Code's ❯ and ⏺
    #: transcript markers counts once it is longer than this. Typed prompts are
    #: searched as is.
    per_turn_recall_long_prompt_chars: int = 600
    # techne#329 — log each per-turn recall attempt (trigger, hit ids, scores,
    # token cost) to the context_injections table so this READ path is auditable
    # (it left no trace before). The SessionStart tier-0 block is logged the same
    # way (source="session_start"). Observability of the feature, not a new
    # feature, so it's ON by default whenever per_turn_recall is on.
    per_turn_recall_log: bool = True
    #: RELEVANCE FLOOR (techne#414) — make "inject nothing" a legal outcome.
    #: DEFAULT None = NO FLOOR, and that default is the deliberate part. #414 says
    #: the threshold "should come from the replay harness (#415), not from a
    #: guess", and #415 is unbuilt. So this ships the MECHANISM and leaves the
    #: VALUE unset: behaviour is unchanged until someone sets it from evidence.
    #:
    #: PER-KIND, because the two scales are opposite-signed and #402's review
    #: rejected merging them. Reject a hit when:
    #:   vec_distance > per_turn_recall_floor_vec_distance   (higher = farther)
    #:   bm25         > per_turn_recall_floor_bm25           (more-negative = better)
    #:
    #: MEASURED on 6,457 live delivered hits, 2026-08-18, to anchor whoever sets it:
    #: vec_distance ranges 0.546 (nearest) to 1.351 (farthest), mean 0.99. The worst
    #: decile is 1.168-1.351. A floor of 1.168 would therefore reject roughly the
    #: worst 10% of what is delivered today. That is an ANCHOR, not a recommendation.
    #:
    #: THE BM25 FLOOR IS A WEAKER CLAIM and _injection_log's docstring says why:
    #: for FTS rows `rank` is an INPUT to placement, not placement itself — the
    #: real ordering value (`_combined`) is popped before the row is returned. Raw
    #: BM25 is at least stable across queries, which the normalized blend is not.
    #: Set it knowing that. Live traffic is ~99% vec_distance, so it rarely applies.
    per_turn_recall_floor_vec_distance: float | None = None
    per_turn_recall_floor_bm25: float | None = None
    #: INBOUND RECALL (techne#1018 parts 3-4). Per-turn recall fires only on a
    #: prompt, so content that arrives mid-turn through a tool round — a subagent
    #: hand-back, a fetched page, a peer's coord message — reaches the agent with
    #: no recall at all. When ON, PostToolUse runs the same recall pipeline on
    #: that content and injects at most `inbound_recall_limit` rows, at most once
    #: per user prompt.
    #:
    #: DEFAULT OFF, AND ON IS NOT ENOUGH: the rail stays dormant until
    #: `inbound_recall_floor_vec_distance` is set too. A search with no floor
    #: always returns k rows (#414 measured a 0% zero-hit rate on per-turn
    #: recall), which on text nobody asked a question with is noise on every
    #: qualifying tool call. The floor has not been measured for inbound text,
    #: so it ships unset and the rail ships dormant.
    inbound_recall: bool = False
    #: Tools whose results are searched. Content-bearing tools only: subagent
    #: hand-backs (Agent, and Task on older clients), WebFetch, and techne's
    #: own inbox and coord-thread reads. Bash, Edit, Grep, Read and the other
    #: file tools are refused even if listed here (see post_tool_use); their
    #: output is code and command noise, and they fire on most tool calls.
    inbound_recall_tools: list[str] = field(
        default_factory=lambda: [
            "Agent",
            "Task",
            "WebFetch",
            "mcp__techne__techne_inbox",
            "mcp__techne__techne_coord_threads",
        ]
    )
    #: Rows per inbound delivery. 2, not per-turn's 5: this lands mid-turn, on
    #: top of whatever the tool itself returned.
    inbound_recall_limit: int = 2
    #: THE INBOUND RAIL'S OWN FLOOR, deliberately not `per_turn_recall_floor_*`.
    #: Inbound text is a web page or a report, not a question, so its distance
    #: distribution is not the per-turn one, and sharing a knob would mean
    #: arming this rail changes what per-turn recall injects. Vector distance
    #: only: a row with no vector distance (an FTS-only hit) cannot be judged by
    #: it and is dropped on this rail rather than kept. Unset = rail dormant.
    inbound_recall_floor_vec_distance: float | None = None
    #: DEFER THE SESSION-START CONTEXT TO THE FIRST PROMPT (techne#562).
    #: MEASURED 2026-08-18: 132,177 of 177,302 session_start tokens — 74.5% — went
    #: to sessions that produced ZERO observations. 278 blind sessions vs 82 seeing.
    #: They are programmatic short-lived launches (review agents in temp worktrees,
    #: permission checks, headless one-shots) that fire SessionStart and exit.
    #:
    #: NO CLASSIFIER EXISTS TO SKIP THEM. Measured and rejected: project_path (the
    #: top blind path is the MAIN repo, 163 of 278), agent_identity (Prudence is 15
    #: of 278), and session lifetime — which looks decisive and is a DERIVED
    #: ARTIFACT, since ended_at falls back to started_at when there are no
    #: observations (the trap techne#580 already recorded).
    #:
    #: What IS true: 94% of blind sessions never submit a prompt. So the fix is
    #: PLACEMENT, not detection — a session that never asks a question never
    #: arrives to be charged. The operator's banner is unaffected either way: it
    #: rides `systemMessage`, a separate carrier from the `additionalContext` this
    #: defers (verified in the journal — hook_system_message vs
    #: hook_additional_context are distinct attachment types).
    #:
    #: Cost of being wrong is one turn of latency on the context, not its loss.
    defer_session_start_context: bool = True
    # Per-turn SEED nudge (techne#277): on each turn, remind the in-session
    # agent to techne_store a durable fact/decision/correction if one emerged —
    # the interactive complement to end-of-session reflect. Best-effort, rides
    # the already-warm context; the session-end batch reconciles/dedups. The
    # model self-gates (stores only when something durable emerged). Default OFF.
    per_turn_seed: bool = False
    # FIRST-PROMPT STARTUP DIRECTIVE (techne#643). Rides UserPromptSubmit rather
    # than SessionStart for a platform reason, not a preference: `prompt` and
    # `agent` hooks are barred from SessionStart ("subagents aren't available at
    # session initialization" — code.claude.com/docs/en/hooks, verified
    # 2026-08-18), and SessionStart also fires before MCP servers finish
    # connecting. So the earliest point where a model AND techne's MCP tools
    # both exist is the first prompt. Gated once per session via
    # extension_state; see `_startup_block`. Default OFF.
    startup_directive: bool = False
    #: Surface unread coord messages at the start of every turn too (techne#1328),
    #: not only after a tool call: a turn with no tool calls, or a session idle at
    #: the prompt, never saw a peer's message. Shares PostToolUse's surfaced-set,
    #: so a message is injected once per session whichever hook gets there first.
    coord_on_prompt: bool = True
    #: Broadcasts older than this many hours are not injected by either hook
    #: (techne#1461); they stay unread and techne_inbox still returns them. Messages
    #: addressed to the session have no age limit. 0 turns the limit off.
    coord_max_age_hours: float = 24
    #: Total characters PostToolUse puts in one additionalContext (techne#1239).
    #: Claude Code saves a larger value to a file and shows the model about a 2 KB
    #: preview; the cap is reported at 10,000 characters (claude-code issue
    #: reports; issue #1239 saw a 17.5 KB context collapse to a ~2 KB preview, and a
    #: 22.3 KB one did the same in a 2026-11-28 session). Coord messages,
    #: inbound recall and the edit rail are placed first and never cut; reminders
    #: fill what is left, and the rest collapse to one line. Not a hard ceiling: the
    #: uncut parts alone can exceed it (coord is bounded by coord.INJECT_MAX_CHARS).
    context_max_chars: int = 9000


ReflectWriteTo = Literal["candidates", "live"]


@dataclass
class HeuristicConfig:
    # Score threshold for calling a pair-boundary a real thread boundary.
    # Default matches BOUNDARY_THRESHOLD in heuristic_threads.py.
    boundary_threshold: float = 0.7
    # Additive score applied when the next observation is a UserPrompt.
    # Default matches USER_PROMPT_SCORE in heuristic_threads.py.
    user_prompt_score: float = 0.3


def _pattern_targets(raw: object) -> list[str]:
    """Normalise `architect.pattern_targets` from YAML.

    THREE SHAPES BREAK THIS IF TAKEN LITERALLY, and all three fail silently
    because an empty or wrong roster makes `_apply_targets` drop every token
    rather than raise (techne#1008 review):

      pattern_targets: cabal      -> a STRING. Iterating it yields characters,
                                     so the roster became {'c','a','b','l'} and
                                     even `techne` stopped resolving.
      pattern_targets: [Cabal]    -> case. `_apply_targets` lowercases the token
                                     it parses, so `Cabal` never matched.
      pattern_targets: [" cabal"] -> whitespace, same outcome.

    A single name is the natural one-project spelling, so it is accepted.
    """
    if raw is None or raw == "":
        return ["techne"]
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set)):
        return ["techne"]
    out = [str(t).strip().lower() for t in raw]
    out = [t for t in out if t]
    return out or ["techne"]


def _target_aliases(raw: object) -> dict[str, str]:
    """Normalise `architect.target_aliases` from YAML (issue #1293).

    A mapping of a name that pattern bodies use to the configured target it means,
    e.g. `{prudence: agents}` for a persona that lives in another project's repo.
    Keys and values are stripped and lowercased for the same reason as
    `_pattern_targets`. Anything that is not a mapping, and any entry with an empty
    side, is dropped: an alias is a convenience, so a malformed one should cost the
    alias, not the config.
    """
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        key, val = str(k).strip().lower(), str(v or "").strip().lower()
        if key and val:
            out[key] = val
    return out


@dataclass
class ArchitectConfig:
    """Who the architect records as having surveyed a pattern (techne#754).

    THIS DEFAULTED TO A PERSONA NAME. `techne architect add` shipped with
    `--surveyed-by raven` hardcoded at the CLI — one of this project's own agent
    names — so a stranger who installed techne and fed the architect got every
    pattern attributed to someone they had never heard of. `core/architect.py`
    calls the field "persona-agnostic: a plain string id", which was true of the
    schema and false of the default.

    IT IS NOT COSMETIC, because `investigations` is UNIQUE(url, surveyed_by,
    lens): the value participates in row identity, so changing the default
    outright would mint a SECOND investigation for every URL an existing corpus
    already held under the old value. That is why this is a config key with a
    neutral default rather than a changed literal — an operator with history sets
    it once to what their store already uses and nothing splits.
    """

    #: Recorded as `investigations.surveyed_by`. Neutral by default; set it to
    #: your existing value (`raven`, an agent name, a handle) if the store has
    #: history under one, or the new rows will not join the old ones.
    surveyed_by: str = "operator"
    #: Recorded as `investigations.lens` — the angle the survey was done from.
    lens: str = "infra"
    #: The project names `pattern_applies.target` accepts, and the ONLY thing the
    #: `pattern_search` MCP description advertises (techne#1008).
    #:
    #: SAME DEFECT AS `surveyed_by` ABOVE, one layer out. The set was a literal in
    #: `core/patterns.py` holding ten of THIS PROJECT'S repo names — agora, argus,
    #: kaminos, ladon, prudence, agent-infra among them — and `mcp_server.py`
    #: interpolates it into the tool description, so every agent connecting to a
    #: public techne received a list of private projects it can never see.
    #:
    #: It is validation as well as a hint: `_apply_targets` DROPS a target that is
    #: not in this list, silently, because an unknown token is usually a typo and a
    #: typo should not mint a target. So an operator with history sets this to what
    #: their store already uses, exactly like `surveyed_by` — `techne architect
    #: targets` prints what the store holds.
    pattern_targets: list[str] = field(default_factory=lambda: ["techne"])
    #: Spellings a pattern body may use for a configured target (issue #1293), e.g.
    #: `{prudence: agents}`. Applied by `_apply_targets` when it reads a "where to
    #: apply in" phrase, on top of the built-in pre-rename aliases. An alias whose
    #: value is not in `pattern_targets` resolves to nothing, like any unknown token.
    target_aliases: dict[str, str] = field(default_factory=dict)
    #: Old spelling -> current name, for `architect search` (issue #1345), e.g. a
    #: renamed project. A query naming either side matches bodies that use the other,
    #: on top of the built-in `{limenal: liminal}`. Kept apart from `target_aliases`
    #: because that one maps persona names onto repos (`prudence: agents`), and
    #: widening every search for a common word like "agents" would bury its results.
    search_aliases: dict[str, str] = field(default_factory=dict)
    #: Rerank architect search with a cross-encoder (core/rerank.py). "" is off, the
    #: default; "minilm" turns it on. Costs ~5.6 s per search on one CPU core and a
    #: one-time 91 MB model download; needs the `rerank` extra.
    rerank: str = ""
    #: How many BM25 hits the reranker reorders. The gain was measured at 20.
    rerank_top_k: int = 20
    #: How many tokens of query plus pattern the model reads. 512 is the model's
    #: maximum; 256 is ~2.5x faster but cut the measured gain from +0.063 to +0.046.
    rerank_max_tokens: int = 512


@dataclass
class SearchConfig:
    recency_weight: float = 0.3
    bm25_weight: float = 0.7
    # `expansion_ratio` was here until techne#1074. It was parsed and saved but
    # passed to no search function (search_fts has its own default of 2, and
    # search() hard-codes limit * 2), so setting it changed nothing. A config.yaml
    # carrying it still loads; the key is dropped (config_migration.RETIRED_KEYS).
    # Embedding backend override (techne#601/#602). "" = auto-select (model2vec
    # on py3.14+/fastembed-absent, else fastembed) — see core/embeddings.py.
    # TECHNE_DEFAULT_EMBEDDING_BACKEND, if set, replaces auto-select.
    # Explicit values: "model2vec" or "fastembed".
    embedding_backend: str = ""
    # Embedding model name override. "" = backend-specific default (see
    # embeddings.py: potion-base-8M for model2vec, MiniLM for fastembed).
    embedding_model: str = ""
    # Max librarian documents folded into a recall result (techne#340). Recall
    # returns memory + this many top library docs, each labelled origin=library.
    # 0 disables the doc fold-in.
    recall_documents_limit: int = 3
    # Head slots a table="all" page holds for curated (knowledge) rows the vector
    # channel ranked below the head budget (techne#946). 0 disables the reservation
    # and restores the pre-#946 page. 3 is the measured knee of an external
    # evaluator's sweep on a 35k-observation store (2 bought nothing, 5 no more than
    # 3); the effective value is also capped at a third of the head, so a small page
    # is not swamped. See core/search.py:_curated_head_reservation.
    curated_head_slots: int = 3
    # Head slots for rows matching a RARE identifier-shaped query token (techne#1078):
    # `emit_max_chars`, `b2dcdd2`, `reflect-drain`. 0 disables it and restores the
    # pre-#1078 page. 2 seats both exact rows of the worst measured query. A query
    # with no RARE identifier-shaped token is unaffected; ordinary hyphenated words,
    # dates and decimals are identifier-shaped, so rarity is what keeps them out.
    identifier_head_slots: int = 2
    # A token is rare when fewer rows than this fraction of the searched tables match
    # it (floor 5 rows). 0.002 is 127 rows at table="all" and 7 at table="knowledge"
    # on the 2026-09-28 live snapshot; word-like terms (no digit or underscore) need half
    # that. See core/search.py:IDENTIFIER_RARE_FRACTION_DEFAULT. The per-turn hook reads
    # both identifier settings too.
    identifier_rare_fraction: float = 0.002


@dataclass
class InjectionConfig:
    """Config for Tier-0 knowledge injection at SessionStart (techne#93).

    enabled: when False the ## Key Knowledge block is omitted entirely.
    char_budget: hard ceiling on characters contributed by the knowledge
        block (includes the prefix/formatting overhead per line).
        Default 2000 keeps the injection well within a typical context
        preamble without crowding thread context or the health banner.
    max_active_threads: cap on active threads injected at session start.
    max_recent_threads: cap on recent-48h threads injected at session start.
    thread_char_budget: overall char ceiling for the threads block
        (active + recent combined). Mirrors the knowledge char_budget pattern.
    thread_per_item_chars: per-thread content truncation limit.
    recent_reserve_frac: fraction of char_budget reserved for the freshest
        decisions/evaluations/facts ("what changed since last session"), filled
        before the static feedback band so it can never be starved (techne#93
        egress-starvation fix). 0.0 disables the reservation (legacy ordering).
    correction_reserve_frac: fraction of char_budget reserved for belief-
        overturning facts (tagged memory-type:correction), filled right after
        identity so a correction is never evicted by merely-newer routine facts
        (the confident-wrong fix). 0.0 disables the reservation.
    principle_char_budget: char ceiling for the agent's principles, operator
        grants and charter (techne#1195). A SEPARATE budget, not a share of
        char_budget: one operator's 32 principles at ~100 chars already exceed the
        whole knowledge budget. Injected at startup AND after compact or /clear,
        the one block that survives a compaction. 0 disables the band.
    principle_clauses: how many of each principle's newest family entries are
        injected under it as recognition aids. A general rule did not recognise
        new variants of its own failure in the one history we have.
    """

    enabled: bool = True
    char_budget: int = 2000
    max_active_threads: int = 3
    max_recent_threads: int = 5
    thread_char_budget: int = 1500
    thread_per_item_chars: int = 200
    recent_reserve_frac: float = 0.4
    correction_reserve_frac: float = 0.3
    principle_char_budget: int = 4000
    principle_clauses: int = 2


@dataclass
class ReflectConfig:
    """End-of-session reflection: each detected thread is distilled into durable
    knowledge / identity entries worth keeping. While `write_to="candidates"` the live
    knowledge / identity tables are never touched — proposals land in
    `knowledge_candidates` for human review via `techne reflect review`.

    TWO SWITCHES, AND THEY ARE NOT THE SAME SWITCH.

    `enabled` turns the FEATURE on: chiefly the SessionStart nudge, which drives the
    resident emit→ingest route where a live agent answers the prompts with its own
    model. It does NOT gate the reflection-debt queue (techne#794) — the session_end
    enqueue sits outside this flag on purpose, so switching the feature off stops the
    nudge without losing the ledger. That route needs no binding and no key, and on most
    instances it is the only one that ever runs.

    `model` binds the AUTOMATIC pass — the unattended run at session teardown. Empty
    means unbound, which means that pass does not run at all. Enabled-with-no-model is
    a normal, fully-working posture, not a half-configured one.
    """

    enabled: bool = False
    min_observations_per_thread: int = 8
    min_confidence: str = "medium"
    max_candidates_per_thread: int = 5
    #: Any LiteLLM identifier. Empty means the automatic pass is UNBOUND and skipped.
    #: THERE IS DELIBERATELY NO FALLBACK TO `Config.model` — inheriting the
    #: session-wide model is what bound this rail to a credential plane the operator
    #: did not hold and left it failing silently for two months (techne#555). Same
    #: rule, and the same reason, as `CustodianConfig.model` below.
    model: str = ""
    include_existing_knowledge: bool = True
    existing_knowledge_k: int = 10
    write_to: ReflectWriteTo = "candidates"
    log_raw_response: bool = True
    # Max threads a single techne_reflect_emit returns when the caller passes no
    # explicit limit. Bounds the payload so a large session can't produce a batch
    # that exceeds the MCP transport's token cap (see _techne_reflect_emit).
    emit_max_threads: int = 25
    # Serialized-size ceiling (chars) for a reflect emit result, measured on the
    # indent=2 JSON the MCP server sends. The batch is trimmed to fit; a lone
    # thread exceeding this can't be delivered whole (see _techne_reflect_emit).
    # 45,000, not the old 100,000 (techne#993): Claude Code refuses MCP results over
    # 25,000 tokens, and the smallest refusal on record was a 56,974-char emit
    # result (docs/reflect-guide.md), so 100K sat above the cap, not under it. 45K
    # sits about 20% under that refusal.
    emit_max_chars: int = 45_000


@dataclass
class CustodianConfig:
    """Headless custodian — bind a model to the emit→ingest rails (techne#555).

    UNBOUND BY DEFAULT, and `model: ""` is load-bearing rather than a placeholder.
    An unbound custodian runs nothing and reads as dormant, which is correct: the
    rails are answered by a resident agent, as they always have been. Setting a model
    here is the operator deciding to spend tokens (or GPU) unattended.

    THERE IS DELIBERATELY NO FALLBACK TO `Config.model`. Inheriting the session-wide
    model is precisely how the automatic reflect rail came to be bound to a credential
    plane this operator does not hold, and it then failed silently on every session
    from 2026-06-20 onward — 444 candidates in the store, not one of them from that
    rail. An absent binding must read as ABSENT, never as a binding to something
    unreachable.

    `rail_models` overrides the model per rail, because the passes are not alike: dedup
    and contradiction classification are classification work a small local model does
    adequately, while a merge-faithfulness judgement is not.
    """

    #: Any LiteLLM identifier — "ollama/llama3", "vertex_ai/claude-...", an OpenAI id.
    #: Empty means unbound.
    model: str = ""
    #: Which rails the headless runner drives. Empty = every registered rail.
    rails: list[str] = field(default_factory=list)
    #: Per-rail model override, e.g. {"faithfulness": "vertex_ai/claude-..."}.
    rail_models: dict[str, str] = field(default_factory=dict)
    #: Max prompts answered per rail per run. Bounds an unattended run's spend — the
    #: whole point of a cap here is that nobody is watching it.
    max_items_per_rail: int = 20
    #: Per-call timeout, seconds. NOT optional in spirit: an unattended run has no
    #: operator to notice a model that never answers. Measured on the author's box, a
    #: 1,748-char conflict prompt against a local llama3.2 had not returned after 240s
    #: while a trivial prompt answered in 1.3s — so "it works interactively" is not
    #: evidence that it terminates headlessly.
    timeout_seconds: int = 120


@dataclass
class ReviseConfig:
    """The nightly check for facts that newer ones have overtaken (`custodian revise`).

    Off until both models are set, and it never falls back to `Config.model`, for the reason
    `CustodianConfig` gives. `repos`, `hosts` and `folders` are the only places its source
    checks may look. Empty means none.
    """

    #: Reads every new fact against older ones. A cheap model is enough.
    screen_model: str = ""
    #: Gives the verdict on what the screen flags.
    judge_model: str = ""
    #: New facts read per run. The rest wait for the next one.
    max_new_facts: int = 60
    #: New facts whose flagged pairs are judged per run: what bounds the judge's cost.
    max_judged: int = 18
    #: Per-call timeout, seconds.
    timeout_seconds: int = 180
    #: Name -> local clone. Name it "owner/repo" to allow GitHub lookups too.
    repos: dict[str, str] = field(default_factory=dict)
    #: Name -> ssh destination, for asking what a container is running.
    hosts: dict[str, str] = field(default_factory=dict)
    #: Folders on this machine whose files may be read.
    folders: list[str] = field(default_factory=list)


def _revise_config(raw: dict) -> ReviseConfig:
    """Parse and validate the `revise` block. A key that isn't one is an error: a typo here
    would quietly switch off a limit or a source."""
    unknown = sorted(set(raw) - {f.name for f in fields(ReviseConfig)})
    if unknown:
        raise ValueError(f"Unknown revise setting(s): {', '.join(unknown)}.")
    default = ReviseConfig()
    out: dict = {k: str(raw.get(k) or "") for k in ("screen_model", "judge_model")}
    for key in ("max_new_facts", "max_judged", "timeout_seconds"):
        out[key] = int(raw.get(key, getattr(default, key)))
        if out[key] < 1:
            raise ValueError(f"revise.{key} must be >= 1, got {out[key]}.")
    for key in ("repos", "hosts"):
        value = raw.get(key) or {}
        if not isinstance(value, dict):
            raise ValueError(f"revise.{key} must be a mapping of name -> location.")
        out[key] = {str(k): str(v) for k, v in value.items()}
    folders = raw.get("folders") or []
    if not isinstance(folders, list):
        raise ValueError("revise.folders must be a list of folders.")
    out["folders"] = [str(f) for f in folders]
    return ReviseConfig(**out)


def _positive_floor(value: object) -> int:
    """Validate ``conflict.min_shared_keywords``: >= 1, or raise.

    BOUNDS VALIDATED, NOT MERELY COERCED -- the rule this module already states
    for techne#709, and which the sibling `custodian` block enforces. The
    predicate is `len(shared) >= min_shared_keywords`, so 0 or a negative does not
    LOWER the floor, it removes the topical filter entirely and every live row of
    the same type becomes a conflict candidate. Measured: at 1 a focus got 0
    candidates; at 0 and at -1 it got 6, none sharing a single token with it.

    That is a different MODE, not a laxer setting, and it fails the way this
    project's failures overwhelmingly do -- the rail keeps running, burns model
    calls and stages junk. `0` is also the natural thing an operator writes for
    "no floor", and nothing in the docs said 1 was the minimum.
    """
    try:
        floor = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"conflict.min_shared_keywords must be an integer >= 1, got {value!r}."
        ) from exc
    if floor < 1:
        raise ValueError(
            f"conflict.min_shared_keywords must be >= 1, got {floor}. Values below 1 "
            "remove the topical filter entirely rather than loosening it: every live "
            "row of the same type would become a conflict candidate. There is no "
            "'no floor' setting."
        )
    return floor


@dataclass
class ConflictConfig:
    """Configuration for contradiction detection → supersession (techne#213, D1).

    model: LLM model for the conflict prompt. Falls back to Config.model when empty.
    max_comparison_candidates: how many entity-overlapping rows to compare per entry.
    min_shared_keywords: floor on shared content tokens for the no-tags fallback path
        (techne#933). Applies to the CONTENT path only -- tags are curated, so one
        shared tag is evidence in a way one shared word is not.

        DEFAULT 1, WHICH IS TODAY'S BEHAVIOUR, AND THAT IS DELIBERATE. techne#933
        proposes 2 (ECC's TRIGGER_MIN_SHARED_KEYWORDS, reached independently on the
        same problem) as "the change that matters". Measured against this repo's own
        suite, 2 is a recall regression: test_select_candidates_keyword_fallback_no_tags
        pairs "we use postgres for storage" with "switched from postgres to sqlite",
        which is a REAL contradiction sharing exactly one token --

            row A  {postgres, storage, use}
            focus  {postgres, sqlite, switched}
            shared {postgres}                     overlap coefficient 0.333

        -- and a floor of 2 drops it. The distinction the issue actually wants is
        token SPECIFICITY ("postgres" vs "session"), and a count is a crude proxy for
        it; an IDF-weighted guard would separate them, and is more machinery than this
        warrants without a measurement. The slot-stealing harm the issue documents is
        closed by ORDERING instead (see select_conflict_candidates), which ranks on
        the number of shared tokens and uses the overlap coefficient only as a
        tiebreak -- ranking on the coefficient alone scored a one-token row 1.0 and
        put it ABOVE a four-token match, the opposite of the intent. Raise this to
        2 if a corpus shows incidental single-token matches surviving the sort.

        THE MINIMUM IS 1, ENFORCED. 0 or a negative does not loosen the floor, it
        removes the topical filter entirely; the loader raises rather than coerce.
    max_items_per_emit: cap on groups returned by conflict_check_emit per run.
    log_raw_response: whether to persist the agent's raw response in the candidate row.
    """

    model: str = ""  # falls back to Config.model
    max_comparison_candidates: int = 20
    min_shared_keywords: int = 1
    max_items_per_emit: int = 20
    log_raw_response: bool = True


@dataclass
class ArchiveConfig:
    """Configuration for the soft-archive scan lifecycle (techne#216, D2).

    confidence_floor: entries whose effective_confidence() drops below this threshold
        qualify for archiving (along with status='uncertain' AND no recent reaffirmation).
        Default 0.1 is deliberately conservative — only deeply-decayed entries are
        archived, avoiding false positives. Bias conservative: aggressive archiving
        costs recall precision.
    reaffirmation_window_days: if last_confirmed_at is OLDER than this many days,
        the entry counts as "not recently reaffirmed" and qualifies (all other criteria
        also met). Default 180 days (6 months) is conservative.
    """

    confidence_floor: float = 0.1
    reaffirmation_window_days: int = 180


@dataclass
class PostureConfig:
    """Coexistence posture with Claude Code's curated memory (techne#107 PR4).

    mode='spool-primary': CC authors curated memory; techne silences its own
        UNATTENDED authoring — reflect's auto-promote (write_to='live') is forced to
        candidates, so no background pass can drift from CC's authoritative store.
        Scope is deliberately narrow: this gates the one unattended live writer.
        techne_store and human promote_candidate are INTENTIONAL acts and remain
        ungated (the operator chose to write them).
    mode='observe' (default): techne operates independently; reflect.write_to
        is honored as-is.
    cc_memory_detected: recorded at init time — True iff CC memory files were
        found in the project directory during `techne init`.
    """

    mode: Literal["observe", "spool-primary"] = "observe"
    cc_memory_detected: bool = False


@dataclass
class Config:
    # RESOLVED AT CONSTRUCTION, not at import. These used to bind the
    # import-time DEFAULT_DB/DEFAULT_DIR snapshot, with a comment saying that was
    # fine because "Config.load() and _from_dict() both overwrite db_path/data_dir
    # from techne_home() at call time; only direct Config() construction sees the
    # snapshot". Direct construction turned out to be common — and in tests it
    # meant a bare Config() pointed data_dir at the OPERATOR'S REAL store, so
    # anything deriving a domain db from it (``<data_dir>/librarian.db``) was
    # created in the live directory. Note the attr-pin trick used elsewhere in
    # the suite cannot fix this from outside: a dataclass default binds at CLASS
    # CREATION, so patching DEFAULT_DIR afterwards does nothing. A default_factory
    # is the only thing that makes TECHNE_HOME apply at the point of use.
    # (techne#477, found by Prudence on PR #478.)
    db_path: Path = field(default_factory=lambda: techne_home() / "techne.db")
    data_dir: Path = field(default_factory=techne_home)
    identity_dir: Path | None = None
    sync: SyncConfig = field(default_factory=SyncConfig)
    # Domain stores (db-per-domain, techne#88/#98): domain name → StoreSpec.
    # techne.db (db_path) is the implicit personal-memory store; these are the
    # separate domain dbs (librarian, architect, codex). Empty = no domains.
    stores: dict[str, StoreSpec] = field(default_factory=dict)
    # Federation connections (techne#222): connection name → FederationConnectionSpec.
    # Empty dict = local-only (unchanged behavior). opt-in: no migration needed.
    connections: dict[str, FederationConnectionSpec] = field(default_factory=dict)
    threads: ThreadConfig = field(default_factory=ThreadConfig)
    hooks: HookConfig = field(default_factory=HookConfig)
    heuristic: HeuristicConfig = field(default_factory=HeuristicConfig)
    reflect: ReflectConfig = field(default_factory=ReflectConfig)
    custodian: CustodianConfig = field(default_factory=CustodianConfig)
    revise: ReviseConfig = field(default_factory=ReviseConfig)
    architect: ArchitectConfig = field(default_factory=ArchitectConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    recall: RecallConfig = field(default_factory=RecallConfig)
    injection: InjectionConfig = field(default_factory=InjectionConfig)
    posture: PostureConfig = field(default_factory=PostureConfig)
    conflict: ConflictConfig = field(default_factory=ConflictConfig)
    archive: ArchiveConfig = field(default_factory=ArchiveConfig)
    platform: Platform = "claude-code"
    # DEPRECATED by techne#552 — read, honoured, never a lane selector again.
    # It asked "do I use an archivist", and the answer forked BOTH halves of the loop
    # (write at lifecycle._thread_summary_target, read at archivist_connection), so a
    # default install neither read nor wrote one — the opposite of the intent. It is
    # now one input to `core.archivist.archivist_binding`, where `standalone: true` is
    # read as a statement about TOPOLOGY ("I am a lone agent"), not as "no archivist":
    # a lone agent still makes the archivist call, it simply resolves locally.
    # Kept so existing config files keep working and keep meaning what they meant.
    standalone: bool = True
    #: WHAT THE ARCHIVIST IS BOUND TO (techne#552) — "" (resolve), "local", "store",
    #: "none". This is the forward key; `standalone` above is its deprecated
    #: predecessor and is still read. The distinction that matters: `standalone` asked
    #: "do I use an archivist", which forked the call path; this asks "what is the
    #: archivist bound to", which selects a BINDING behind one call. Resolution lives
    #: in `core.archivist.archivist_binding` — do NOT re-derive it here or anywhere
    #: else; six call sites each deciding for themselves is the defect #552 removes.
    archivist: str = ""
    # Base Archivist store (techne#346): the techne-schema SQLite db a non-standalone
    # instance's sink:archivist writes team memory into. "" → <data_dir>/archivist.db.
    archivist_db_path: str = ""
    #: The publish lane (#1298): live knowledge carrying any of these tags is
    #: enqueued to `sink:archivist_publish` for a network archivist. Empty turns the
    #: lane off; it never means "everything".
    archivist_publish_tags: list[str] = field(default_factory=list)
    #: The worker that runs a guarded `techne_archivist_query` (techne#1313): SQLite's
    #: heap cap in that process, and the wall-clock deadline after which it is killed.
    #: The heap cap is what bounds the sorter; a real query against ~1,100 rows needs
    #: well under 1 MB of it.
    archivist_query_heap_bytes: int = 64 * 1024 * 1024
    archivist_query_timeout_s: float = 10.0
    #: WHO this instance is, when it writes into a shared store (techne#553). Stamped
    #: on federated knowledge as `written_by`. Empty means NULL rather than a guess —
    #: an unattributed row is honest, a wrongly-attributed one is worse than none in
    #: the very table whose job is to say who said what. Not derived from hostname
    #: for that reason: a machine name is not an author.
    #:
    #: QUALIFY IT: `<agent>@<cabal>`, e.g. `archivist@alice`. A bare persona name
    #: is GUARANTEED to collide, not merely likely to — cabal's
    #: `identity.toml.example`, which every new cabal starts from, ships `archivist`,
    #: `architect`, `librarian`, `mason` and `wright`. Three operators sharing one
    #: archivist store therefore contribute three different agents all called
    #: `archivist`, in the one table whose purpose is telling contributors apart.
    #: The machine is the wrong scope: two cabals can share a host and one cabal can
    #: span several. `check_instance_identity` reports an unqualified name rather
    #: than leaving this as advice — prose does not enforce a namespace.
    instance_name: str = ""
    # Staleness alarm: if the prior last_session is older than this many hours,
    # the banner and collect_health emit a visible warning. Default 12h.
    staleness_hours: int = 12
    # Minimum cosine similarity for infer() to attach a tag (techne#352). The
    # ceiling is backend-dependent: model2vec (potion-base-8M) tops out ~0.59, so
    # the old hardcoded 0.6 tagged 0% of rows. 0.42 gives ~65-70% coverage on
    # model2vec; raise it for a higher-cosine backend (e.g. fastembed/bge).
    tag_threshold: float = 0.42
    model: str = "claude-haiku-4-5-20251001"
    # How techne's own model calls go out (techne#1189): "litellm" (the default) or
    # "claude-code", which runs the user's own `claude -p`. The model keys still pick
    # the model. Egress-selecting, so it is governed by the operator layer.
    model_engine: str = "litellm"
    # Optional LiteLLM proxy targeting. When unset, litellm.completion() uses
    # its standard env-var-based provider routing (ANTHROPIC_API_KEY, etc.).
    # Set llm_api_base when you're running a LiteLLM proxy server (e.g., for
    # centralized budget enforcement, observability, or model routing) and
    # want techne's summarization calls to go through it.
    llm_api_base: str = ""
    llm_api_key: str = ""
    # Decay half-life for effective_confidence() (techne#214).  Entries
    # confirmed this many days ago are at half their stored confidence_numeric.
    # Generous default (≥30d per proposal D2) because decay is operational-only
    # — ZenBrain NoDecay ΔP@5=0.002; aggressive decay costs 4.4pp precision.
    # Set to 0 to disable decay entirely (returns raw confidence_numeric).
    knowledge_confidence_half_life_days: float = 30.0
    #: How the egress-selecting keys above were resolved (techne#393). Set by
    #: :meth:`load`, which is the only production path that reads a file; a
    #: directly-constructed Config has no file to evaluate and leaves it None.
    #: Never serialized by :meth:`save` — it describes a resolution, not a
    #: setting, and writing it back down into the agent-writable file would let
    #: the agent forge the appearance of a lock.
    egress_trust: TrustVerdict | None = None
    #: config.yaml's OWN egress values as read from disk, captured before the
    #: gate stripped them. Replayed verbatim by :meth:`save` so an enforcing
    #: verdict never destroys the file it overrules. Empty when nothing is
    #: enforcing (the file is already authoritative) — never serialized itself.
    preserved_egress: dict[str, Any] = field(default_factory=dict)
    #: The config.yaml this instance was READ FROM, or None when there was no
    #: file and every value is a built-in default. Set only by :meth:`load`;
    #: a directly-constructed Config has no file and leaves it None. Never
    #: serialized by :meth:`save` — like :attr:`egress_trust` it describes a
    #: resolution, not a setting.
    #:
    #: The distinction it exists for: WITHOUT a file, an attribute like
    #: ``posture.mode`` is a dataclass default rather than a choice anyone
    #: made, so advice that pins it is preserving nothing. Ask this rather
    #: than re-statting the filesystem — ``load(path=...)`` can read a config
    #: that is not ``techne_home()/config.yaml``, and a second, independent
    #: filesystem question is free to disagree with the one that actually
    #: produced these values.
    loaded_from: Path | None = None
    #: config.yaml AS THE FILE SAYS IT, after the #1070 migration and before the
    #: egress gate. `save` reads it for two things: which keys the operator pinned
    #: (written back even when they equal today's default) and which keys this
    #: version does not recognise (written back unchanged). Never serialized.
    file_raw: dict[str, Any] = field(default_factory=dict, repr=False)
    #: What the #1070 migration un-pinned when this Config was loaded from a legacy
    #: full config.yaml; None when the file was already sparse or absent.
    config_migration: ConfigMigration | None = None
    #: Where `save` copied a legacy config.yaml before overwriting it, if it did.
    config_backup: Path | None = None

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        home = techne_home()
        path = path or (home / "config.yaml")
        if not path.exists():
            # No config.yaml, but an operator layer may still exist — and it is
            # authoritative for a default install exactly as for a customized
            # one. Going through the same gate keeps that from being a special
            # case someone has to remember.
            raw: dict[str, Any] = {}
            trust, preserved = cls._gate_egress(raw, home)
            cfg = cls._from_dict(raw, home=home)
            cfg.egress_trust = trust
            cfg.preserved_egress = preserved
            return cfg
        # STAMP BEFORE THE READ, not after. The stamp is the cache's claim about
        # WHICH revision of config.yaml produced its values; taken after the
        # parse, an edit landing in between gets v1's values labelled v2 —
        # permanently fresh-looking and permanently wrong. Taken here, the same
        # edit makes the cache look stale, which costs one slow load and
        # self-corrects (#471 review, finding 1).
        try:
            from techne.fastconfig import stamp_source

            pre_stamp: str | None = stamp_source(path)
        except (OSError, ImportError):
            pre_stamp = None
        with open(path) as f:
            raw = yaml.safe_load(f) or {}
        # IN MEMORY ON EVERY LOAD, NOT A FILE WRITE (techne#1070). Hooks load config
        # on every event; making one of them rewrite config.yaml would put a writer
        # in every hook process. The file is rewritten, with a backup, by the next
        # save (`techne init`); until then each load applies the same pure rewrite.
        migration = None
        if needs_migration(raw):
            raw, migration = migrate_raw(raw, cls().to_yaml_dict(), home)
        file_raw = copy.deepcopy(raw) if isinstance(raw, dict) else {}
        trust, preserved = cls._gate_egress(raw, home)
        cfg = cls._from_dict(raw, home=home)
        cfg.egress_trust = trust
        cfg.preserved_egress = preserved
        cfg.loaded_from = path
        cfg.file_raw = file_raw
        cfg.config_migration = migration
        cfg._refresh_fast_cache(home=home, source=path, stamp=pre_stamp)
        return cfg

    @staticmethod
    def _gate_egress(raw: dict[str, Any], home: Path) -> tuple[TrustVerdict, dict[str, Any]]:
        """Resolve the operator layer and rewrite ``raw``'s egress keys in place.

        THE SINGLE CHOKEPOINT for techne#393. It sits in ``load()`` rather than
        at the five places that consume an egress key (``cli.py`` sync push,
        both session hooks, the MCP federation fan-out, the LLM call in
        thread_orchestrator) because a gate a caller can forget is not a gate.
        Everything in production reads its config through ``load()``; only tests
        construct via ``_from_dict``.

        The three states are deliberately not symmetric:

        * ``locked``   — operator values win, config.yaml's egress keys are
          dropped rather than merged.
        * ``unlocked`` — a layer exists but this process could rewrite it, so
          NEITHER file is trusted and the BUILT-IN DEFAULT destinations stand
          (not silence — `model` is a live default). Failing closed here is the
          whole point: the alternative silently restores the
          authority of the file the layer was deployed to overrule.
        * ``absent``   — unchanged behavior. config.yaml keeps full authority,
          and ``check_config_trust`` reports the install as having an
          agent-writable egress selector instead of implying a boundary that
          was never deployed.
        """
        verdict = config_trust.evaluate_lock(config_trust.resolve_operator_config(home))
        if not verdict.enforcing:
            return verdict, {}
        # Snapshot BEFORE the strip. The gate must ignore these values, not
        # destroy them — see capture_egress for the data-loss this prevents.
        preserved = config_trust.capture_egress(raw)
        target = verdict.read_target
        if verdict.state == config_trust.LOCKED and target is not None:
            config_trust.apply_operator_layer(raw, config_trust.read_operator_layer(target))
        else:
            config_trust.strip_egress(raw)
        return verdict, preserved

    def _refresh_fast_cache(self, home: Path, source: Path, stamp: str | None = None) -> None:
        """Write the stdlib-readable hook cache (techne#470). Best-effort.

        Populated HERE, from the fully-resolved config, so the cache cannot
        disagree with the parse that produced it — the only way to keep a
        derived file honest is to derive it at the same moment.

        Only the default config path seeds the cache: `Config.load(path=...)`
        with an explicit non-default file (tests, one-off tooling) must not
        overwrite the cache the hooks read.
        """
        if source != home / "config.yaml":
            return
        if stamp is None:
            # Could not stamp before the read, so the only stamp available now
            # would be taken AFTER the parse — the exact TOCTOU this signature
            # exists to prevent. Skip the write; the next load regenerates it.
            # Unreachable today (a failed stat here means the open() failed and
            # propagated), but "unreachable" describes today's control flow, not
            # the invariant (#471 review round 2, nit).
            return
        try:
            from techne.fastconfig import write_cache

            write_cache(
                {
                    "db_path": self.db_path,
                    "hooks.timeout_s": self.hooks.timeout_s,
                    "hooks.codex_grep_assist": int(self.hooks.codex_grep_assist),
                    "hooks.codex_grep_assist_limit": self.hooks.codex_grep_assist_limit,
                    "hooks.per_turn_recall": int(self.hooks.per_turn_recall),
                    "hooks.per_turn_seed": int(self.hooks.per_turn_seed),
                    "hooks.post_tool_use": int(self.hooks.post_tool_use),
                    "hooks.capture_bash": int(self.hooks.capture_bash),
                    "hooks.capture_read": int(self.hooks.capture_read),
                },
                home=home,
                stamp=stamp,
            )
        except Exception:  # noqa: BLE001 — a cache write must never break a load
            pass

    @classmethod
    def _from_dict(cls, raw: dict, home: Path | None = None) -> "Config":
        home = home or techne_home()
        cfg = cls()
        # Absent db_path/data_dir default to the (possibly TECHNE_HOME-relocated)
        # root rather than the import-time snapshot, so the env knob takes effect.
        cfg.db_path = Path(raw["db_path"]).expanduser() if "db_path" in raw else home / "techne.db"
        cfg.data_dir = Path(raw["data_dir"]).expanduser() if "data_dir" in raw else home
        # A persisted path wins over TECHNE_HOME, and must — an operator may keep the
        # store on another volume. What must not happen is that it wins SILENTLY
        # (techne#947): copy a home, export TECHNE_HOME at the copy, and every write
        # lands in the original because the copied config.yaml names it absolutely.
        for key in ("db_path", "data_dir"):
            if key in raw:
                _warn_if_outside_home(key, getattr(cfg, key), home)
        if "identity_dir" in raw:
            cfg.identity_dir = Path(raw["identity_dir"]).expanduser()
        if "platform" in raw:
            if raw["platform"] not in PLATFORMS:
                raise ValueError(
                    f"Invalid platform '{raw['platform']}'. Must be one of: {', '.join(PLATFORMS)}"
                )
            cfg.platform = raw["platform"]
        if "standalone" in raw:
            cfg.standalone = bool(raw["standalone"])
        if "archivist" in raw:
            value = str(raw["archivist"] or "").strip().lower()
            if value not in ("", "local", "store", "none"):
                raise ValueError(
                    f"Invalid archivist binding '{raw['archivist']}'. "
                    "Must be 'local' (resolves to this instance's own knowledge), "
                    "'store' (a separate archivist db), or 'none' (no archivist). "
                    "Omit it to resolve automatically."
                )
            # A `store` binding with nowhere to point is a config that cannot do what
            # it says. Caught here rather than at first use, because the failure would
            # otherwise surface as an empty team tier — an absent result that looks
            # exactly like a working one, which is the failure mode techne#555 exists
            # to stop reproducing.
            has_target = bool(
                raw.get("archivist_db_path") or "archivist" in (raw.get("connections") or {})
            )
            if value == "store" and not has_target:
                raise ValueError(
                    "archivist: store requires somewhere to bind — set archivist_db_path "
                    "or add an 'archivist' entry under connections."
                )
            # THE MIRROR CASE, AND IT IS THE ONE THAT LOSES DATA. A leftover
            # `archivist_db_path` outranks the explicit key in the resolver, so
            # `archivist: none` alongside a stale path still egressed knowledge to that
            # store — an operator opting OUT kept writing to somewhere else. tiers.py
            # states the requirement plainly: "opting out must remain sayable", and with
            # a stale path present it was not sayable at all. Rejected rather than
            # silently resolved, for the same reason `store` with no target is: a config
            # that cannot do what it says should say so at load. (Prudence, #714.)
            if value in ("none", "local") and has_target:
                raise ValueError(
                    f"archivist: {value} contradicts the store you named. Remove "
                    "archivist_db_path (and any 'archivist' entry under connections), "
                    f"or drop `archivist: {value}` — as written, the opt-out is silently "
                    "overridden and knowledge still egresses to that store."
                )
            cfg.archivist = value
        if "archivist_db_path" in raw:
            cfg.archivist_db_path = str(raw["archivist_db_path"])
        if "archivist_publish_tags" in raw:
            tags = raw["archivist_publish_tags"] or []
            if isinstance(tags, str):
                tags = tags.split(",")
            if not isinstance(tags, list):
                raise ValueError("archivist_publish_tags must be a list of tags.")
            cfg.archivist_publish_tags = [str(t).strip() for t in tags if str(t).strip()]
        # Spelled out per key, not looped, so test_config_roundtrip's `"<key>" in raw`
        # scan sees them.
        if "archivist_query_heap_bytes" in raw:
            cfg.archivist_query_heap_bytes = _positive(
                "archivist_query_heap_bytes", int(raw["archivist_query_heap_bytes"])
            )
        if "archivist_query_timeout_s" in raw:
            cfg.archivist_query_timeout_s = _positive(
                "archivist_query_timeout_s", float(raw["archivist_query_timeout_s"])
            )
        if "instance_name" in raw:
            cfg.instance_name = str(raw["instance_name"])
        if "model" in raw:
            cfg.model = raw["model"]
        if "model_engine" in raw:
            from techne.core.model_engine import MODEL_ENGINES

            engine = str(raw["model_engine"])
            if engine not in MODEL_ENGINES:
                raise ValueError(
                    f"model_engine must be one of {', '.join(MODEL_ENGINES)}; got {engine!r}."
                )
            cfg.model_engine = engine
        if "llm_api_base" in raw:
            cfg.llm_api_base = str(raw["llm_api_base"])
        if "llm_api_key" in raw:
            cfg.llm_api_key = str(raw["llm_api_key"])

        if "stores" in raw and isinstance(raw["stores"], dict):
            for domain, spec in raw["stores"].items():
                if isinstance(spec, dict):
                    cfg.stores[str(domain)] = StoreSpec(
                        adapter=str(spec.get("adapter", "sqlite")),
                        dsn=str(spec.get("dsn", "")),
                    )

        if "connections" in raw and isinstance(raw["connections"], dict):
            for conn_name, spec in raw["connections"].items():
                if isinstance(spec, dict):
                    role = str(spec.get("role", "team"))
                    if role not in _FEDERATION_ROLES:
                        raise ValueError(
                            f"Invalid connections['{conn_name}'].role '{role}'. "
                            f"Must be one of: {', '.join(sorted(_FEDERATION_ROLES))}"
                        )
                    cfg.connections[str(conn_name)] = FederationConnectionSpec(
                        role=role,
                        db_path=str(spec.get("db_path", "")),
                        label=str(spec.get("label", "")),
                    )

        if "sync" in raw and isinstance(raw["sync"], dict):
            s = raw["sync"]
            cfg.sync = SyncConfig(
                adapter=s.get("adapter", "noop"),
                url=s.get("url", ""),
                path=s.get("path", ""),
                allow_unlisted_adapter=bool(s.get("allow_unlisted_adapter", False)),
                allowed_sinks=[str(n) for n in (s.get("allowed_sinks") or [])],
                # Only a real `true` opens an egress gate: bool("false") is True.
                allow_unlisted_sinks=s.get("allow_unlisted_sinks") is True,
                flush_budget_s=float(s.get("flush_budget_s") or 0),
            )
            if cfg.sync.flush_budget_s < 0:
                raise ValueError("sync.flush_budget_s must be 0 (unbounded) or positive.")

        if "threads" in raw and isinstance(raw["threads"], dict):
            t = raw["threads"]
            detector = t.get("detector", "heuristic")
            if detector not in ("heuristic", "llm"):
                raise ValueError(
                    f"Invalid threads.detector '{detector}'. Must be 'heuristic' or 'llm'."
                )
            summarizer = t.get("summarizer", "heuristic")
            if summarizer not in ("heuristic", "llm"):
                raise ValueError(
                    f"Invalid threads.summarizer '{summarizer}'. Must be 'heuristic' or 'llm'."
                )
            tool_families = t.get("tool_families") or {}
            if not isinstance(tool_families, dict):
                raise ValueError("threads.tool_families must be a mapping")
            entity_patterns = t.get("entity_patterns") or []
            if not isinstance(entity_patterns, list):
                raise ValueError("threads.entity_patterns must be a list")
            # Fallbacks read from the dataclass defaults so a YAML block that
            # omits a field can never drift from the in-code default (#82 — the
            # old literal 0.85 fallback silently overrode the default).
            _td = ThreadConfig()
            cfg.threads = ThreadConfig(
                min_observations=t.get("min_observations", _td.min_observations),
                link_threshold=t.get("link_threshold", _td.link_threshold),
                stale_after_days=t.get("stale_after_days", _td.stale_after_days),
                complete_after_hours=t.get("complete_after_hours", _td.complete_after_hours),
                detector=detector,
                summarizer=summarizer,
                tool_families={str(k): str(v) for k, v in tool_families.items()},
                entity_patterns=[str(p) for p in entity_patterns],
                checkpoint_min_new_observations=int(
                    t.get(
                        "checkpoint_min_new_observations",
                        _td.checkpoint_min_new_observations,
                    )
                ),
                checkpoint_min_interval_minutes=int(
                    t.get(
                        "checkpoint_min_interval_minutes",
                        _td.checkpoint_min_interval_minutes,
                    )
                ),
            )

        if "hooks" in raw and isinstance(raw["hooks"], dict):
            h = raw["hooks"]
            _hd = HookConfig()

            def _g(key):  # the config value, else the HookConfig default (#1028 r1)
                return h.get(key, getattr(_hd, key))

            def _str_list(v, key="inbound_recall_tools", what="tool names"):
                if not isinstance(v, list) or not all(isinstance(t, str) for t in v):
                    raise ValueError(f"hooks.{key} must be a list of {what}.")
                return list(v)

            cfg.hooks = HookConfig(
                post_tool_use=_g("post_tool_use"),
                capture_bash=_g("capture_bash"),
                capture_read=_g("capture_read"),
                timeout_s=float(_g("timeout_s")),
                sweep_interval_minutes=int(_g("sweep_interval_minutes")),
                codex_grep_assist=_g("codex_grep_assist"),
                codex_grep_assist_limit=int(_g("codex_grep_assist_limit")),
                codex_reindex_on_edit=_g("codex_reindex_on_edit"),
                codex_edit_rail=_g("codex_edit_rail"),
                codex_edit_rail_min_deps=int(_g("codex_edit_rail_min_deps")),
                codex_edit_rail_limit=int(_g("codex_edit_rail_limit")),
                codex_edit_rail_exclude_globs=_str_list(
                    _g("codex_edit_rail_exclude_globs"),
                    "codex_edit_rail_exclude_globs",
                    "glob strings",
                ),
                per_turn_recall=_g("per_turn_recall"),
                per_turn_recall_limit=int(_g("per_turn_recall_limit")),
                per_turn_recall_chars=int(_g("per_turn_recall_chars")),
                per_turn_recall_long_prompt_chars=int(_g("per_turn_recall_long_prompt_chars")),
                per_turn_recall_log=_g("per_turn_recall_log"),
                per_turn_recall_floor_vec_distance=(
                    float(h["per_turn_recall_floor_vec_distance"])
                    if h.get("per_turn_recall_floor_vec_distance") is not None
                    else None
                ),
                per_turn_recall_floor_bm25=(
                    float(h["per_turn_recall_floor_bm25"])
                    if h.get("per_turn_recall_floor_bm25") is not None
                    else None
                ),
                inbound_recall=_g("inbound_recall"),
                inbound_recall_tools=_str_list(_g("inbound_recall_tools")),
                inbound_recall_limit=int(_g("inbound_recall_limit")),
                inbound_recall_floor_vec_distance=(
                    float(h["inbound_recall_floor_vec_distance"])
                    if h.get("inbound_recall_floor_vec_distance") is not None
                    else None
                ),
                defer_session_start_context=_g("defer_session_start_context"),
                per_turn_seed=_g("per_turn_seed"),
                startup_directive=_g("startup_directive"),
                coord_on_prompt=_g("coord_on_prompt"),
                coord_max_age_hours=float(_g("coord_max_age_hours")),
                context_max_chars=int(_g("context_max_chars")),
            )

        if "heuristic" in raw and isinstance(raw["heuristic"], dict):
            h = raw["heuristic"]
            _hed = HeuristicConfig()  # fallbacks follow the dataclass, not a copy of it (#1070)
            cfg.heuristic = HeuristicConfig(
                boundary_threshold=float(h.get("boundary_threshold", _hed.boundary_threshold)),
                user_prompt_score=float(h.get("user_prompt_score", _hed.user_prompt_score)),
            )

        if "custodian" in raw and isinstance(raw["custodian"], dict):
            cu = raw["custodian"]
            _cud = CustodianConfig()  # fallbacks follow the dataclass, not a copy of it (#1070)
            rails = cu.get("rails", _cud.rails) or []
            if not isinstance(rails, list) or not all(isinstance(r, str) for r in rails):
                raise ValueError("custodian.rails must be a list of rail names.")
            rail_models = cu.get("rail_models", _cud.rail_models) or {}
            if not isinstance(rail_models, dict):
                raise ValueError("custodian.rail_models must be a mapping of rail -> model.")
            # VALIDATED AGAINST THE REGISTRY, not just for type. A typo'd rail name in
            # config is otherwise a rail that silently never runs — which is the exact
            # class of failure techne#555 is about, reproduced in its own config.
            from techne.core.custodian import RAILS

            unknown = sorted({*rails, *rail_models} - set(RAILS))
            if unknown:
                raise ValueError(
                    f"Unknown custodian rail(s): {', '.join(unknown)}. "
                    f"Known rails: {', '.join(sorted(RAILS))}."
                )
            # BOUNDS VALIDATED, NOT MERELY COERCED (Prudence, #709). Both of these
            # silently disable a guard their own docstrings call load-bearing:
            # `max_items_per_rail: 0` makes every rail a permanent no-op — which now
            # reads LIVE — and a negative value becomes `batch[:-1]`, quietly dropping
            # the last item of every batch. `timeout_seconds: 0` is FALSY, so
            # `_make_generate_fn`'s `if getattr(config, "llm_timeout", 0)` skips the
            # timeout kwarg entirely and an unattended run can hang forever. A config
            # that turns off a protection must say so, not imply it.
            max_items = int(cu.get("max_items_per_rail", _cud.max_items_per_rail))
            timeout = int(cu.get("timeout_seconds", _cud.timeout_seconds))
            if max_items < 1:
                raise ValueError(
                    f"custodian.max_items_per_rail must be >= 1, got {max_items}. "
                    "0 makes every rail a permanent no-op; a negative value silently "
                    "drops the last item of each batch."
                )
            if timeout < 1:
                raise ValueError(
                    f"custodian.timeout_seconds must be >= 1, got {timeout}. "
                    "0 disables the per-call timeout entirely, so an unattended run "
                    "can hang forever with nobody watching."
                )
            cfg.custodian = CustodianConfig(
                model=cu.get("model", _cud.model),
                rails=rails,
                rail_models={str(k): str(v) for k, v in rail_models.items()},
                max_items_per_rail=max_items,
                timeout_seconds=timeout,
            )

        if "revise" in raw and isinstance(raw["revise"], dict):
            cfg.revise = _revise_config(raw["revise"])

        if "reflect" in raw and isinstance(raw["reflect"], dict):
            r = raw["reflect"]
            _rd = ReflectConfig()  # fallbacks follow the dataclass, not a copy of it (#1070)
            write_to = r.get("write_to", _rd.write_to)
            if write_to not in ("candidates", "live"):
                raise ValueError(
                    f"Invalid reflect.write_to '{write_to}'. Must be 'candidates' or 'live'."
                )
            min_conf = r.get("min_confidence", _rd.min_confidence)
            if min_conf not in ("low", "medium", "high"):
                raise ValueError(
                    f"Invalid reflect.min_confidence '{min_conf}'. "
                    "Must be 'low', 'medium', or 'high'."
                )
            cfg.reflect = ReflectConfig(
                enabled=bool(r.get("enabled", _rd.enabled)),
                min_observations_per_thread=int(
                    r.get("min_observations_per_thread", _rd.min_observations_per_thread)
                ),
                min_confidence=min_conf,
                max_candidates_per_thread=int(
                    r.get("max_candidates_per_thread", _rd.max_candidates_per_thread)
                ),
                model=str(r.get("model", _rd.model)),
                include_existing_knowledge=bool(
                    r.get("include_existing_knowledge", _rd.include_existing_knowledge)
                ),
                existing_knowledge_k=int(r.get("existing_knowledge_k", _rd.existing_knowledge_k)),
                write_to=write_to,
                log_raw_response=bool(r.get("log_raw_response", _rd.log_raw_response)),
                emit_max_threads=int(r.get("emit_max_threads", _rd.emit_max_threads)),
                emit_max_chars=int(r.get("emit_max_chars", _rd.emit_max_chars)),
            )

        if "architect" in raw and isinstance(raw["architect"], dict):
            a = raw["architect"]
            cfg.architect = ArchitectConfig(
                # `or` rather than a default arg: `surveyed_by:` with no value loads
                # as None and `str(None)` is the literal 'None' — which then becomes a
                # third of UNIQUE(url, surveyed_by, lens). An empty string is the same
                # class. For a field whose whole point is row identity, a floor is
                # cheaper than the corpus split (Prudence, #807 r1).
                surveyed_by=str(a.get("surveyed_by") or "operator"),
                lens=str(a.get("lens") or "infra"),
                # Same floor as surveyed_by: `pattern_targets:` with no value, or an
                # empty list, would make EVERY target unknown and silently drop every
                # one on the write side. A bad config should not look like a corpus
                # with no targets.
                pattern_targets=_pattern_targets(a.get("pattern_targets")),
                target_aliases=_target_aliases(a.get("target_aliases")),
                search_aliases=_target_aliases(a.get("search_aliases")),
                rerank=str(a.get("rerank") or "").strip().lower(),
                rerank_top_k=max(2, int(a.get("rerank_top_k") or 20)),
                rerank_max_tokens=min(512, max(32, int(a.get("rerank_max_tokens") or 512))),
            )
        if "recall" in raw and isinstance(raw["recall"], dict):
            r = raw["recall"]
            _rd = RecallConfig()
            order: list[RecallOrderEntry] = []
            for item in r.get("order") or []:
                if isinstance(item, dict) and item.get("name"):
                    order.append(
                        RecallOrderEntry(str(item["name"]), bool(item.get("fallback", False)))
                    )
                elif isinstance(item, str) and item:
                    order.append(RecallOrderEntry(item))
            cfg.recall = RecallConfig(
                order=order,
                allowed_sources=[str(n) for n in (r.get("allowed_sources") or [])],
                # Only a real `true` opens an ingress gate: bool("false") is True.
                allow_unlisted_sources=r.get("allow_unlisted_sources") is True,
                fill=int(r.get("fill", _rd.fill)),
                source_limit=int(r.get("source_limit", _rd.source_limit)),
                source_timeout_s=float(r.get("source_timeout_s", _rd.source_timeout_s)),
            )

        if "search" in raw and isinstance(raw["search"], dict):
            s = raw["search"]
            _sd = SearchConfig()  # fallbacks follow the dataclass, not a copy of it (#1070)
            cfg.search = SearchConfig(
                recency_weight=float(s.get("recency_weight", _sd.recency_weight)),
                bm25_weight=float(s.get("bm25_weight", _sd.bm25_weight)),
                embedding_backend=str(s.get("embedding_backend", _sd.embedding_backend)),
                embedding_model=str(s.get("embedding_model", _sd.embedding_model)),
                recall_documents_limit=int(
                    s.get("recall_documents_limit", _sd.recall_documents_limit)
                ),
                curated_head_slots=int(s.get("curated_head_slots", _sd.curated_head_slots)),
                identifier_head_slots=int(
                    s.get("identifier_head_slots", _sd.identifier_head_slots)
                ),
                identifier_rare_fraction=float(
                    s.get("identifier_rare_fraction", _sd.identifier_rare_fraction)
                ),
            )

        if "injection" in raw and isinstance(raw["injection"], dict):
            i = raw["injection"]
            _ind = InjectionConfig()  # fallbacks follow the dataclass, not a copy of it (#1070)
            cfg.injection = InjectionConfig(
                enabled=bool(i.get("enabled", _ind.enabled)),
                char_budget=int(i.get("char_budget", _ind.char_budget)),
                max_active_threads=int(i.get("max_active_threads", _ind.max_active_threads)),
                max_recent_threads=int(i.get("max_recent_threads", _ind.max_recent_threads)),
                thread_char_budget=int(i.get("thread_char_budget", _ind.thread_char_budget)),
                thread_per_item_chars=int(
                    i.get("thread_per_item_chars", _ind.thread_per_item_chars)
                ),
                recent_reserve_frac=float(i.get("recent_reserve_frac", _ind.recent_reserve_frac)),
                correction_reserve_frac=float(
                    i.get("correction_reserve_frac", _ind.correction_reserve_frac)
                ),
                principle_char_budget=int(
                    i.get("principle_char_budget", _ind.principle_char_budget)
                ),
                principle_clauses=int(i.get("principle_clauses", _ind.principle_clauses)),
            )

        if "staleness_hours" in raw:
            cfg.staleness_hours = int(raw["staleness_hours"])

        if "tag_threshold" in raw:
            cfg.tag_threshold = float(raw["tag_threshold"])

        if "knowledge_confidence_half_life_days" in raw:
            cfg.knowledge_confidence_half_life_days = float(
                raw["knowledge_confidence_half_life_days"]
            )

        if "posture" in raw and isinstance(raw["posture"], dict):
            p = raw["posture"]
            _pd = PostureConfig()  # fallbacks follow the dataclass, not a copy of it (#1070)
            mode = p.get("mode", _pd.mode)
            # Raise on an invalid mode rather than silently clamping to 'observe'
            # — a typo'd posture would otherwise un-gate the unattended writer
            # without telling anyone. Consistent with every other enum validator
            # here (platform, detector, write_to). (techne#167)
            if mode not in ("observe", "spool-primary"):
                raise ValueError(
                    f"Invalid posture.mode '{mode}'. Must be one of: observe, spool-primary"
                )
            cfg.posture = PostureConfig(
                mode=mode,
                cc_memory_detected=bool(p.get("cc_memory_detected", _pd.cc_memory_detected)),
            )

        if "conflict" in raw and isinstance(raw["conflict"], dict):
            c = raw["conflict"]
            _cd = ConflictConfig()
            cfg.conflict = ConflictConfig(
                model=str(c.get("model", _cd.model)),
                max_comparison_candidates=int(
                    c.get("max_comparison_candidates", _cd.max_comparison_candidates)
                ),
                min_shared_keywords=_positive_floor(
                    c.get("min_shared_keywords", _cd.min_shared_keywords)
                ),
                max_items_per_emit=int(c.get("max_items_per_emit", _cd.max_items_per_emit)),
                log_raw_response=bool(c.get("log_raw_response", _cd.log_raw_response)),
            )

        if "archive" in raw and isinstance(raw["archive"], dict):
            a = raw["archive"]
            _ad = ArchiveConfig()
            cfg.archive = ArchiveConfig(
                confidence_floor=float(a.get("confidence_floor", _ad.confidence_floor)),
                reaffirmation_window_days=int(
                    a.get("reaffirmation_window_days", _ad.reaffirmation_window_days)
                ),
            )

        return cfg

    def to_yaml_dict(self) -> dict[str, Any]:
        """The YAML surface — what `save` writes, before the egress gate touches it.

        EXTRACTED SO THE TRUST GATE'S GUARD CAN CHECK THE RIGHT SURFACE (techne#586).
        `EGRESS_KEYS` entries address THIS mapping: `config_trust._pop`/`_get`/`_set`
        walk the raw dict loaded from config.yaml. The orphan guard used to resolve
        them against the DATACLASS surface instead, and the two coincide only by
        convention, because `load` bridges them with hardcoded string literals
        (`c.get("model", ...)`). A rename could therefore leave the guard green
        while the gate pinned nothing — measured in #582's review. Returning the
        dict makes the real surface testable without writing a file.

        MANY KEYS ARE CONDITIONAL — `llm_api_base`, `llm_api_key`, `identity_dir`,
        `stores`, `connections`, `sources` and the optional `sync.*` keys are emitted only
        when set, and `db_path`/`data_dir` only when they differ from the TECHNE_HOME
        default (techne#947) — so a DEFAULT Config does not contain every governed key. A caller
        checking coverage has to populate them first, or it will read "absent
        because unset" as "absent because renamed".
        """
        data: dict[str, Any] = {
            "db_path": str(self.db_path),
            "data_dir": str(self.data_dir),
            "platform": self.platform,
            "standalone": self.standalone,
            "archivist": self.archivist,
            "archivist_db_path": self.archivist_db_path,
            "archivist_publish_tags": list(self.archivist_publish_tags),
            "archivist_query_heap_bytes": self.archivist_query_heap_bytes,
            "archivist_query_timeout_s": self.archivist_query_timeout_s,
            "instance_name": self.instance_name,
            "model": self.model,
            "model_engine": self.model_engine,
            "sync": {
                "adapter": self.sync.adapter,
            },
            "threads": {
                "min_observations": self.threads.min_observations,
                "link_threshold": self.threads.link_threshold,
                "stale_after_days": self.threads.stale_after_days,
                "complete_after_hours": self.threads.complete_after_hours,
                "detector": self.threads.detector,
                "summarizer": self.threads.summarizer,
                "checkpoint_min_new_observations": self.threads.checkpoint_min_new_observations,
                "checkpoint_min_interval_minutes": self.threads.checkpoint_min_interval_minutes,
            },
            "hooks": {
                "post_tool_use": self.hooks.post_tool_use,
                "capture_bash": self.hooks.capture_bash,
                "capture_read": self.hooks.capture_read,
                "timeout_s": self.hooks.timeout_s,
                "sweep_interval_minutes": self.hooks.sweep_interval_minutes,
                "codex_grep_assist": self.hooks.codex_grep_assist,
                "codex_grep_assist_limit": self.hooks.codex_grep_assist_limit,
                "codex_reindex_on_edit": self.hooks.codex_reindex_on_edit,
                "codex_edit_rail": self.hooks.codex_edit_rail,
                "codex_edit_rail_min_deps": self.hooks.codex_edit_rail_min_deps,
                "codex_edit_rail_limit": self.hooks.codex_edit_rail_limit,
                "codex_edit_rail_exclude_globs": list(self.hooks.codex_edit_rail_exclude_globs),
                "per_turn_recall": self.hooks.per_turn_recall,
                "per_turn_recall_limit": self.hooks.per_turn_recall_limit,
                "per_turn_recall_chars": self.hooks.per_turn_recall_chars,
                "per_turn_recall_long_prompt_chars": self.hooks.per_turn_recall_long_prompt_chars,
                "per_turn_recall_log": self.hooks.per_turn_recall_log,
                "per_turn_recall_floor_vec_distance": (
                    self.hooks.per_turn_recall_floor_vec_distance
                ),
                "per_turn_recall_floor_bm25": self.hooks.per_turn_recall_floor_bm25,
                "inbound_recall": self.hooks.inbound_recall,
                "inbound_recall_tools": list(self.hooks.inbound_recall_tools),
                "inbound_recall_limit": self.hooks.inbound_recall_limit,
                "inbound_recall_floor_vec_distance": self.hooks.inbound_recall_floor_vec_distance,
                "defer_session_start_context": self.hooks.defer_session_start_context,
                "per_turn_seed": self.hooks.per_turn_seed,
                "startup_directive": self.hooks.startup_directive,
                "coord_on_prompt": self.hooks.coord_on_prompt,
                "coord_max_age_hours": self.hooks.coord_max_age_hours,
                "context_max_chars": self.hooks.context_max_chars,
            },
            "heuristic": {
                "boundary_threshold": self.heuristic.boundary_threshold,
                "user_prompt_score": self.heuristic.user_prompt_score,
            },
            "custodian": {
                "model": self.custodian.model,
                "rails": list(self.custodian.rails),
                "rail_models": dict(self.custodian.rail_models),
                "max_items_per_rail": self.custodian.max_items_per_rail,
                "timeout_seconds": self.custodian.timeout_seconds,
            },
            "revise": asdict(self.revise),
            "reflect": {
                "enabled": self.reflect.enabled,
                "min_observations_per_thread": self.reflect.min_observations_per_thread,
                "min_confidence": self.reflect.min_confidence,
                "max_candidates_per_thread": self.reflect.max_candidates_per_thread,
                "model": self.reflect.model,
                "include_existing_knowledge": self.reflect.include_existing_knowledge,
                "existing_knowledge_k": self.reflect.existing_knowledge_k,
                "write_to": self.reflect.write_to,
                "log_raw_response": self.reflect.log_raw_response,
                "emit_max_threads": self.reflect.emit_max_threads,
                "emit_max_chars": self.reflect.emit_max_chars,
            },
            # Serialized for the same reason embedding_backend is: init's
            # load->save round-trip drops anything parsed but not written back.
            "architect": {
                "surveyed_by": self.architect.surveyed_by,
                "lens": self.architect.lens,
                "pattern_targets": list(self.architect.pattern_targets),
                "target_aliases": dict(self.architect.target_aliases),
                "search_aliases": dict(self.architect.search_aliases),
                "rerank": self.architect.rerank,
                "rerank_top_k": self.architect.rerank_top_k,
                "rerank_max_tokens": self.architect.rerank_max_tokens,
            },
            "search": {
                "recency_weight": self.search.recency_weight,
                "bm25_weight": self.search.bm25_weight,
                # embedding_backend/embedding_model are parsed by _from_dict but
                # must also be serialized here, else `techne init`'s load→save
                # round-trip silently drops an operator's backend override — the
                # same staleness bug the injection note below records (techne#601).
                "embedding_backend": self.search.embedding_backend,
                "embedding_model": self.search.embedding_model,
                "recall_documents_limit": self.search.recall_documents_limit,
            },
            "posture": {
                "mode": self.posture.mode,
                "cc_memory_detected": self.posture.cc_memory_detected,
            },
            # injection + staleness_hours are parsed by _from_dict but were
            # previously NOT serialized here, so re-running `techne init` (the only
            # save() caller) silently reset any customization. (techne#167)
            "injection": {
                "enabled": self.injection.enabled,
                "char_budget": self.injection.char_budget,
                "max_active_threads": self.injection.max_active_threads,
                "max_recent_threads": self.injection.max_recent_threads,
                "thread_char_budget": self.injection.thread_char_budget,
                "thread_per_item_chars": self.injection.thread_per_item_chars,
                "recent_reserve_frac": self.injection.recent_reserve_frac,
                "correction_reserve_frac": self.injection.correction_reserve_frac,
                "principle_char_budget": self.injection.principle_char_budget,
                "principle_clauses": self.injection.principle_clauses,
            },
            "staleness_hours": self.staleness_hours,
            "tag_threshold": self.tag_threshold,
            "knowledge_confidence_half_life_days": self.knowledge_confidence_half_life_days,
            "archive": {
                "confidence_floor": self.archive.confidence_floor,
                "reaffirmation_window_days": self.archive.reaffirmation_window_days,
            },
            # `conflict` was READ by _from_dict and written by nothing (techne#620),
            # so a hand-written block was silently dropped by any load->save cycle —
            # and `techne init` IS such a cycle. No error, no diff to notice. Emitted
            # unconditionally here, mirroring `reflect`, its same-shaped sibling.
            #
            # Not a gate defect and worth not conflating: `strip_egress` operates on
            # the RAW dict from config.yaml, so `conflict.model` was governed and
            # stripped correctly the whole time.
            "conflict": {
                "model": self.conflict.model,
                "max_comparison_candidates": self.conflict.max_comparison_candidates,
                "min_shared_keywords": self.conflict.min_shared_keywords,
                "max_items_per_emit": self.conflict.max_items_per_emit,
                "log_raw_response": self.conflict.log_raw_response,
            },
        }
        if self.identity_dir:
            data["identity_dir"] = str(self.identity_dir)
        if self.llm_api_base:
            data["llm_api_base"] = self.llm_api_base
        if self.llm_api_key:
            data["llm_api_key"] = self.llm_api_key
        if self.threads.tool_families:
            data["threads"]["tool_families"] = dict(self.threads.tool_families)
        if self.threads.entity_patterns:
            data["threads"]["entity_patterns"] = list(self.threads.entity_patterns)
        if self.stores:
            data["stores"] = {
                domain: {"adapter": spec.adapter, "dsn": spec.dsn}
                for domain, spec in self.stores.items()
            }
        # connections: only emit when non-empty, mirrors the stores block (techne#222).
        if self.connections:
            data["connections"] = {
                conn_name: {
                    "role": spec.role,
                    "db_path": spec.db_path,
                    **({"label": spec.label} if spec.label else {}),
                }
                for conn_name, spec in self.connections.items()
            }
        if self.sync.url:
            data["sync"]["url"] = self.sync.url
        if self.sync.path:
            data["sync"]["path"] = self.sync.path
        # Emitted only when True: the default is deny, and writing `false` into
        # every config.yaml would read as a knob someone chose rather than the
        # built-in posture (techne#389).
        if self.sync.allow_unlisted_adapter:
            data["sync"]["allow_unlisted_adapter"] = True
        # Written only when it differs from the default, so an install that never
        # set it keeps a config.yaml without the block (techne#1170).
        if self.recall != RecallConfig():
            rd = RecallConfig()
            block: dict = {}
            if self.recall.order:
                block["order"] = [
                    {"name": e.name, "fallback": True} if e.fallback else e.name
                    for e in self.recall.order
                ]
            if self.recall.allowed_sources:
                block["allowed_sources"] = list(self.recall.allowed_sources)
            if self.recall.allow_unlisted_sources:
                block["allow_unlisted_sources"] = True
            for key in ("fill", "source_limit", "source_timeout_s"):
                if getattr(self.recall, key) != getattr(rd, key):
                    block[key] = getattr(self.recall, key)
            data["recall"] = block
        if self.sync.allowed_sinks:
            data["sync"]["allowed_sinks"] = list(self.sync.allowed_sinks)
        if self.sync.allow_unlisted_sinks:
            data["sync"]["allow_unlisted_sinks"] = True
        if self.sync.flush_budget_s:
            data["sync"]["flush_budget_s"] = self.sync.flush_budget_s
        # DEFAULT PATHS ARE NOT WRITTEN (techne#947). `techne init` is a load->save
        # round-trip, and writing the resolved default pinned this home's absolute
        # path into the file: a copied home kept pointing at the original store.
        # Omitted, both keys re-derive from TECHNE_HOME at load, which is what the
        # default always meant. A path the operator set elsewhere is still written.
        home = techne_home()
        if Path(self.db_path).expanduser() == home / "techne.db":
            data.pop("db_path", None)
        if Path(self.data_dir).expanduser() == home:
            data.pop("data_dir", None)
        return data

    def pinned_keys(self) -> list[str]:
        """Dotted keys config.yaml sets, i.e. what does NOT follow the shipped default.

        Read from :attr:`file_raw`, so it describes the file this Config was loaded
        from (after the #1070 migration), not values changed in memory since.
        """
        defaults = type(self)().to_yaml_dict()
        out: list[str] = []
        for key, value in self.file_raw.items():
            if key == VERSION_KEY:
                continue
            if is_section(defaults, key) and isinstance(value, dict):
                out.extend(f"{key}.{sub}" for sub in value)
            else:
                out.append(str(key))
        return out

    def _unrecognised(self) -> list[tuple[tuple[str, ...], Any]]:
        """Keys in :attr:`file_raw` this version has no field for, minus retired ones.

        Written back by :meth:`save` unchanged: a key from a newer techne, an
        adapter-specific `sync:` key, or a typo the operator has yet to notice is
        theirs, and a load->save round-trip (`techne init`) must not delete it.
        """
        sections: dict[str, set[str]] = {}
        top: set[str] = {VERSION_KEY}
        for f in fields(type(self)):
            top.add(f.name)
            fac = f.default_factory
            if fac is not _NO_FACTORY and isinstance(fac, type) and is_dataclass(fac):
                sections[f.name] = {g.name for g in fields(fac)}
        out: list[tuple[tuple[str, ...], Any]] = []
        for key, value in self.file_raw.items():
            if key in RETIRED_KEYS:
                continue
            if key in sections:
                if isinstance(value, dict):
                    for sub, sval in value.items():
                        if sub not in sections[key] and f"{key}.{sub}" not in RETIRED_KEYS:
                            out.append(((key, sub), sval))
                continue
            if key not in top:
                out.append(((key,), value))
        return out

    def to_sparse_yaml_dict(self) -> dict[str, Any]:
        """What `save` writes: only keys the operator set (techne#1070).

        A key is written when the loaded file set it, or when its value differs
        from the shipped default. The first rule is why this is not a plain diff
        against defaults: a value somebody pinned on purpose that happens to equal
        today's default stays pinned, so a later default change does not move it.
        A Config built in code (no file) falls back to the diff alone. Keys the file
        carried that this version does not recognise are written back unchanged.
        """
        defaults = type(self)().to_yaml_dict()
        pinned = set(self.pinned_keys())
        data: dict[str, Any] = {VERSION_KEY: CONFIG_VERSION}
        for key, value in self.to_yaml_dict().items():
            if is_section(defaults, key) and isinstance(value, dict):
                dsec = defaults[key]
                sub = {
                    k: v
                    for k, v in value.items()
                    if f"{key}.{k}" in pinned or not same_value(v, dsec.get(k, MISSING))
                }
                if sub:
                    data[key] = sub
            elif key in pinned or not same_value(value, defaults.get(key, MISSING)):
                data[key] = value
        for path, value in self._unrecognised():
            if len(path) == 1:
                data[path[0]] = value
            else:
                section = data.setdefault(path[0], {})
                if isinstance(section, dict):
                    section.setdefault(path[1], value)
        return data

    def save(self, path: Path | None = None):
        path = path or (techne_home() / "config.yaml")
        path.parent.mkdir(parents=True, exist_ok=True)
        data = self.to_sparse_yaml_dict()
        # BACK UP A LEGACY FULL FILE BEFORE THE FIRST SPARSE WRITE (techne#1070).
        # Decided from what is ON DISK, not from how this Config was loaded, so
        # any save over a legacy file keeps the original, and a second save (the
        # file is sparse by then) makes no second copy.
        if path.exists():
            try:
                with open(path) as f:
                    on_disk = yaml.safe_load(f)
            except (OSError, yaml.YAMLError):
                on_disk = None
            if needs_migration(on_disk):
                self.config_backup = backup_config(path)
        # Never write the egress set back down into the agent-writable file while
        # an operator layer is in force (techne#393). `techne init` is a
        # load→save round-trip, so without this the operator's pinned values
        # would be copied into config.yaml — where they read as authoritative,
        # and where they would keep applying if the operator layer were later
        # removed. A privilege that outlives the thing that granted it is not a
        # boundary. Applies to `unlocked` too: those values are the built-in
        # defaults, and persisting them would still be config.yaml claiming
        # authorship of a decision it did not make.
        if self.egress_trust is not None and self.egress_trust.enforcing:
            config_trust.strip_egress(data)
            config_trust.restore_egress(data, self.preserved_egress)
        # Write atomically with owner-only perms FROM CREATION. The config can hold
        # secrets (llm_api_key, sync.auth); the old open()+chmod() created the file
        # world-readable (≈0644) and only narrowed it afterward — a TOCTOU window in
        # which another local user could read the key. tempfile.mkstemp creates the
        # temp 0600, and os.replace preserves that mode on the final file, so the key
        # is never world-readable for any instant. Always 0600 (not just when a key
        # is present) so sync.auth and future secrets are covered too. (techne#167)
        import tempfile

        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                yaml.dump(data, f, default_flow_style=False, sort_keys=False)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
