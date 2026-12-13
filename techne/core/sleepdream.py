"""Sleep/dream consolidation over already-promoted knowledge (techne#108).

reflect is add-only (observations → candidates → knowledge); over time near-duplicate
facts pile up. The **consolidate (sleep)** pass finds duplicate/overlapping live
knowledge, and the agent — using its own model (the #19 resident-model emit/ingest
pattern, no API key, no sampling) — proposes collapsing each cluster into one row.
Proposals land in `knowledge_candidates` (action='merge', origin='consolidate') for
review; promoting one runs `merge_into` (#108 PR1 dispatch). Nothing auto-mutates live
knowledge — reflect's safety contract.

The **dream (recombine)** pass (techne#108 PR B) surfaces NON-OBVIOUS connections
across already-promoted knowledge: given a group of related-but-distinct facts (shared
tag), the agent proposes a NEW derived insight (action='add', origin='dream',
confidence='low') if one genuinely emerges. Abstention-first: most groups yield nothing.
Proposals land in `knowledge_candidates` for human review — never auto-applied.

Selection is layered + degrade-safe:
  Tier 0 (always): exact `content_fingerprint(content)` dup buckets — copy-paste dups, free.
  Tier 1 (no fastembed needed): FTS self-similarity — each row's top neighbor.
  (Tier 2, vec dup-band over stored knowledge_vec embeddings, and an updated_at
   watermark to bound the scan on a large table, are scaling follow-ups — the table is
   small today and the prompt_hash anti-re-proposal guard below already prevents churn.)

The load-bearing safety against an anti-bloat feature bloating its OWN review queue:
every cluster has a stable `cluster_hash` (hash of its sorted target ids) stored in
`prompt_hash`. A cluster already proposed — pending, promoted, OR discarded — is skipped
(`_already_proposed`). A 'keep' verdict writes a *discarded* marker, so a cluster the
agent judged distinct is remembered and never re-judged. (Tier-1 pairs without a BM25
floor, so some weak pairs reach the agent once; the keep-memory bounds that to a single
judgement per pair — a BM25 floor to cut it at the source is a follow-up.)
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from collections import Counter

from techne.config import Config

log = logging.getLogger(__name__)
from techne.core._resident import extract_json_object
from techne.core.database import connect
from techne.core.knowledge import GENERIC_TYPES as VALID_TYPES  # techne#1195
from techne.core.knowledge import LESSON_TYPES_SQL, VALID_CONFIDENCE, content_fingerprint
from techne.core.redaction import redact_credentials
from techne.core.search import build_or_fts_query

# Sentinel session the session-less passes FK their candidates to (knowledge_candidates
# .source_session_id is NOT NULL). Additive: INSERT OR IGNORE, no migration.
SYSTEM_SLEEP_SESSION = "system:sleep"

#: The longest entry consolidation clusters, and so the longest it renders (techne#1244).
#: The judge used to see each row cut to 300 characters and its merged content then
#: replaced the full rows, so a long decision merged with a short restatement lost its
#: rationale. Rows up to this length are shown whole; longer rows are not clustered.
#: 4000 is measured, not argued: on the operator's store (2026-11-28) 3,885 of 4,299
#: live rows exceed 300 characters, 695 exceed 2,000 and 120 exceed 4,000, so this
#: limit leaves 2.8% of rows out of consolidation, and four whole rows stay ~16 KB.
MAX_ENTRY_CHARS = 4000


#: Default producer label. A candidate written by a RESIDENT agent answering an emitted
#: prompt carries this; one written by a model-bound headless run carries that model's id.
#: THE COLUMN IS THE ONLY RECORD OF WHICH PRODUCER JUDGED THE ROW (techne#555). When the
#: automatic reflect rail failed for two months, `model_used` was the one field that could
#: have distinguished it from the resident route — hardcoding this literal for a second
#: producer would destroy that signal for every rail the custodian now drives.
RESIDENT_PRODUCER = "agent-assisted"


def _ensure_system_session(db_path) -> None:
    conn = connect(db_path)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO sessions (id, project_path, platform) VALUES (?, '', 'system')",
            (SYSTEM_SLEEP_SESSION,),
        )
        conn.commit()
    finally:
        conn.close()


def _cluster_hash(target_ids: list[int]) -> str:
    """Stable id for a cluster — hash of its SORTED member ids. Same members → same
    hash regardless of discovery order, so re-runs dedup against prior proposals."""
    joined = ",".join(str(i) for i in sorted(target_ids))
    return hashlib.sha256(joined.encode()).hexdigest()[:16]


def consolidate_clusters(
    config: Config,
    *,
    max_clusters: int = 20,
    fts_neighbors: int = 3,
    skip_hashes: set[str] | frozenset[str] = frozenset(),
) -> list[dict]:
    """Find candidate duplicate/overlapping clusters of LIVE knowledge.

    Returns ``[{"target_ids": [...], "rows": [row dicts], "via": "hash"|"fts"}]`` —
    each a set of ≥2 live rows the agent should judge for consolidation. Bounded by
    *max_clusters*; deterministic for Tier 0, FTS-order-dependent for Tier 1.

    Excludes `status = 'archived'` (techne#1033 review round 2): a soft-archived row
    is out of the default working set, and consolidating one into a merged `current`
    row (merge_into) would resurrect it under a new id.

    Excludes `document_card` (techne#823): a card's identity is its `doc:` pointer,
    not its gist, so cards with one gist cluster as perfect duplicates while pointing
    at different documents. And a merge cannot even produce a card: the candidate is
    written with empty tags, so `knowledge.card_type_or_fact` demotes the result to a `fact`
    with no pointer. Measured 2026-08-29: a 9-way cluster over nine distinct `doc:`
    ids, judged `keep` by hand, recurring on every drain since.

    *skip_hashes* are cluster hashes already on record (techne#1355). A cluster whose
    hash is in it is still formed, so its rows stay out of later pairs exactly as
    before, but it is not returned and does not count toward *max_clusters*. The cap
    used to apply first and the filter after, so once the first *max_clusters* were
    judged every emit came back empty however many fresh clusters lay further down.
    """
    conn = connect(config.db_path)
    try:
        live = [
            dict(r)
            for r in conn.execute(_LIVE_CLUSTERABLE_SQL)
        ]
    finally:
        conn.close()
    by_id = {r["id"]: r for r in live}

    clusters: list[dict] = []
    seen_keys: set[str] = set()
    clustered_ids: set[int] = set()

    def _add(ids: list[int], via: str) -> None:
        ids = sorted(set(ids))
        if len(ids) < 2:
            return
        key = _cluster_hash(ids)
        if key in seen_keys:
            return
        seen_keys.add(key)
        clustered_ids.update(ids)
        if key in skip_hashes:
            return
        clusters.append({"target_ids": ids, "rows": [by_id[i] for i in ids], "via": via})

    # Tier 0 — exact content_fingerprint dup buckets (copy-paste dups; free, deterministic).
    buckets: dict[str, list[int]] = {}
    for r in live:
        buckets.setdefault(content_fingerprint(r["content"]), []).append(r["id"])
    for ids in buckets.values():
        if len(ids) >= 2:
            _add(ids, "hash")

    # Tier 1 — FTS self-similarity: pair each row with its strongest non-self neighbor.
    # The agent's keep/merge verdict is the precision backstop, so over-proposing a weak
    # pair is cheap; we just cap the count. Rows already in a Tier-0 cluster are skipped.
    #
    # THE QUERY IS A DIGEST OF THE ROW, NOT THE ROW (techne#987). The whole content
    # went through `search_fts`, whose terms are an implicit AND, so the only row
    # holding every term was the row itself: 40 of 40 sampled live rows returned
    # self-only, and the #70 OR fallback never ran because that AND pass was not
    # empty. Tier 1 formed 2 clusters across 3,049 rows. The digest is the row's
    # highest tf-idf terms that some OTHER live row also holds, OR-joined, so BM25
    # ranks neighbours by the distinctive words they share.
    df = Counter(t for r in live for t in set(_terms(r["content"])))
    conn = connect(config.db_path)
    try:
        for r in live:
            if len(clusters) >= max_clusters:
                break
            if r["id"] in clustered_ids:
                continue
            query = build_or_fts_query(" ".join(_digest(r["content"], df, len(live))))
            if not query:
                continue
            hits = conn.execute(_NEIGHBOUR_SQL, (query, fts_neighbors + 1)).fetchall()
            neighbors = [
                h["id"]
                for h in hits
                if h["id"] != r["id"] and h["id"] in by_id and h["id"] not in clustered_ids
            ]
            if neighbors:
                _add([r["id"], neighbors[0]], "fts")
    finally:
        conn.close()

    return clusters[:max_clusters]


#: Live knowledge that consolidation may cluster. The WHERE is shared with the Tier-1
#: neighbour query so a neighbour slot is never spent on a row Tier 1 would discard.
# Lesson types (techne#1195) are excluded: a merge would mint a row without its
# lesson_meta, and lessons are retired by the operator, not by a rail.
_CLUSTERABLE = (
    "k.superseded_by IS NULL AND k.status != 'archived' AND k.type != 'document_card' "
    f"AND k.type NOT IN {LESSON_TYPES_SQL} AND length(k.content) <= {MAX_ENTRY_CHARS}"
)
_LIVE_CLUSTERABLE_SQL = (
    f"SELECT k.id, k.type, k.content, k.tags, k.confidence FROM knowledge k WHERE {_CLUSTERABLE}"
)
_NEIGHBOUR_SQL = (
    "SELECT k.id FROM knowledge_fts f JOIN knowledge k ON k.id = f.rowid "
    f"WHERE knowledge_fts MATCH ? AND {_CLUSTERABLE} "
    "ORDER BY bm25(knowledge_fts) LIMIT ?"
)

#: Terms per Tier-1 digest query (techne#987). Enough that two rows stating one
#: procedure in different words still share several; few enough that one common
#: word cannot outrank them.
_DIGEST_TERMS = 8


def _terms(content: str | None) -> list[str]:
    """Lowercased word tokens, split roughly as FTS5's unicode61 splits them."""
    return [t for t in re.findall(r"[^\W_]+", (content or "").lower()) if len(t) > 2]


def _digest(content: str | None, df: Counter, n_docs: int) -> list[str]:
    """The row's top tf-idf terms, keeping only terms at least one other row holds.

    A term only this row holds scores the HIGHEST idf and can match nothing but the
    row itself, so it would spend a digest slot on the self-hit #987 is about.
    """
    tf = Counter(_terms(content))
    scored = {t: c * math.log(n_docs / df[t]) for t, c in tf.items() if df[t] >= 2}
    return sorted(scored, key=lambda t: (-scored[t], t))[:_DIGEST_TERMS]


def _already_proposed(conn, cluster_hash: str) -> bool:
    """This exact cluster already has a consolidate proposal on record — pending,
    promoted, OR discarded. Discarded counts: a human (or the agent via a 'keep'
    verdict) already judged this cluster, so re-proposing it would re-nag a decision
    that was already made. This is the load-bearing guard against the anti-bloat pass
    bloating its own review queue (techne#108)."""
    return (
        conn.execute(
            """SELECT 1 FROM knowledge_candidates
                WHERE prompt_hash = ? AND origin = 'consolidate'
                  AND status IN ('pending', 'promoted', 'discarded') LIMIT 1""",
            (cluster_hash,),
        ).fetchone()
        is not None
    )


def _proposed_hashes(conn) -> set[str]:
    """Every cluster hash `_already_proposed` would match, in one query."""
    return {
        r[0]
        for r in conn.execute(
            """SELECT DISTINCT prompt_hash FROM knowledge_candidates
                WHERE origin = 'consolidate' AND prompt_hash IS NOT NULL
                  AND status IN ('pending', 'promoted', 'discarded')"""
        )
    }


CONSOLIDATE_PROMPT = """These knowledge entries may be duplicates or overlapping.
Decide whether to collapse them into a single entry.

# Entries
{entries}

# Your task
Return ONLY a JSON object:
  {{
    "verdict": "merge" | "keep",
    "content": "<the merged entry>",                       // required for merge
    "type": "{types}",                                      // required for merge
    "confidence": "low" | "medium" | "high",               // required for merge
    "reason": "<one line>"
  }}
- "merge": the entries say the same thing — collapse them into ONE. Write `content` so it
  keeps every claim, reason and caveat any entry carries: it replaces all of them. Use
  the highest `confidence` any entry has, no higher.
- "keep": they are genuinely distinct — do nothing.
Be conservative: when unsure, "keep". Output the JSON object and nothing else.
"""


#: Dream renders each row cut to this many characters, as before techne#1244. Its rows
#: come from recombine_groups, not _CLUSTERABLE, so they have no length bound, and a
#: dream candidate is a new derived row that replaces nothing.
DREAM_ENTRY_CHARS = 300


def _render_cluster(rows: list[dict], *, limit: int = MAX_ENTRY_CHARS) -> str:
    """One line per row, each cut to *limit* characters. Consolidation passes the
    default, which `_CLUSTERABLE` already bounds its rows to, so they render whole
    (techne#1244); dream passes DREAM_ENTRY_CHARS."""
    lines = []
    for r in rows:
        content = (r["content"] or "").replace("\n", " ")
        if len(content) > limit:
            content = content[:limit] + "…"
        lines.append(f"- (#{r['id']}, {r['type']}, {r['confidence']}) {content}")
    return "\n".join(lines)


def consolidate_emit(config: Config, *, max_clusters: int = 20) -> list[dict]:
    """Render one consolidation prompt per fresh cluster for the agent to answer with
    its own model. Skips clusters already proposed (anti-re-proposal). Returns
    ``[{"cluster_hash", "target_ids", "prompt"}]``; the agent answers each `prompt` and
    feeds it back via consolidate_ingest with the same cluster_hash + target_ids."""
    _ensure_system_session(config.db_path)
    conn = connect(config.db_path)
    try:
        judged = _proposed_hashes(conn)
    finally:
        conn.close()
    # The judged set goes INTO the walk, so the cap counts fresh clusters only
    # (techne#1355). The per-cluster check below stays as the authority.
    clusters = consolidate_clusters(config, max_clusters=max_clusters, skip_hashes=judged)
    log.debug("consolidate_emit: %d judged hash(es) skipped, %d fresh", len(judged), len(clusters))
    conn = connect(config.db_path)
    try:
        batch = []
        for c in clusters:
            ch = _cluster_hash(c["target_ids"])
            if _already_proposed(conn, ch):
                continue
            from techne.core.prompts import render_prompt

            prompt = render_prompt(
                config, "consolidate", CONSOLIDATE_PROMPT,
                entries=_render_cluster(c["rows"]), types=", ".join(VALID_TYPES),
            )
            batch.append({"cluster_hash": ch, "target_ids": c["target_ids"], "prompt": prompt})
    finally:
        conn.close()
    return batch


def _explicit_verdict(raw: str, verdict: str) -> bool:
    """True when *raw* parses to a JSON object whose ``verdict`` is *verdict*.

    The parsers return None for both an explicit abstention and a parse failure;
    this tells the two apart, so only a real answer is recorded as judged.
    """
    obj = extract_json_object(raw or "")
    return isinstance(obj, dict) and obj.get("verdict") == verdict


def parse_consolidation_response(raw: str) -> dict | None:
    """Parse the agent's JSON verdict object. Returns a normalized dict for a valid
    'merge', or None for 'keep'/unparseable/invalid (caller counts it as kept)."""
    obj = extract_json_object(raw or "")
    if not isinstance(obj, dict) or obj.get("verdict") != "merge":
        return None
    content = obj.get("content")
    if not isinstance(content, str) or not content.strip():
        return None
    ktype = obj.get("type") if obj.get("type") in VALID_TYPES else "fact"
    conf = obj.get("confidence") if obj.get("confidence") in VALID_CONFIDENCE else "medium"
    return {"verdict": "merge", "content": content.strip(), "type": ktype, "confidence": conf}


def _insert_consolidation_candidate(
    conn,
    *,
    target_ids: list[int],
    cluster_hash: str,
    content: str,
    ktype: str,
    confidence: str,
    status: str,
    decided_by: str | None,
    decision_reason: str | None,
    raw: str | None,
    # REQUIRED, NO DEFAULT — see the note on conflict._insert_candidate. A defaulted
    # producer label lets a headless row claim a resident agent judged it, silently.
    model_used: str,
) -> None:
    conn.execute(
        """INSERT INTO knowledge_candidates
             (scope, type, content, tags, confidence, source_session_id,
              source_thread_id, model_used, prompt_hash, raw_response,
              action, target_ids, origin, status, decided_by, decision_reason)
           VALUES ('knowledge', ?, ?, '', ?, ?, NULL, ?, ?, ?,
                   'merge', ?, 'consolidate', ?, ?, ?)""",
        (
            ktype,
            redact_credentials(content),
            confidence,
            SYSTEM_SLEEP_SESSION,
            model_used,
            cluster_hash,
            redact_credentials(raw) if raw else None,
            json.dumps(sorted(target_ids)),
            status,
            decided_by,
            redact_credentials(decision_reason) if decision_reason else decision_reason,
        ),
    )


def _has_type(conn, target_ids: list[int], types_sql: str) -> bool:
    """True when any of *target_ids* has a type in the SQL tuple *types_sql*."""
    ids = [int(i) for i in target_ids]
    if not ids:
        return False
    placeholders = ",".join("?" * len(ids))
    return (
        conn.execute(
            f"SELECT 1 FROM knowledge WHERE type IN {types_sql} AND id IN ({placeholders}) "
            "LIMIT 1",
            ids,
        ).fetchone()
        is not None
    )


def _has_document_card(conn, target_ids: list[int]) -> bool:
    """True when any of *target_ids* is a `document_card` row (techne#823)."""
    return _has_type(conn, target_ids, "('document_card')")


def invalid_target_ids(
    conn, ids: list, *, min_count: int = 2, max_chars: int | None = None
) -> str | None:
    """Why *ids* cannot be ingested, or None when they can (techne#1257).

    The ingest tools take their ids from the caller, so nothing upstream proves the
    ids were emitted. Refuse a set that no emit could have produced: fewer than
    *min_count* ids, a non-integer or repeated id, an id with no row, or a row that is
    no longer live (superseded or archived; the emit selectors only offer live rows,
    and a row can go stale between emit and ingest). A refusal writes nothing, not
    even a marker, so a stale group is simply offered again on the next emit.

    *max_chars*, when set, also refuses a row whose content is longer (techne#1418):
    consolidate's emit leaves such rows out (`_CLUSTERABLE`) because the faithfulness
    gate would see them cut. Dream's rows are not length-bounded, so it passes None."""
    if not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        return f"ids must be integers, got {ids!r}"[:200]
    if len(set(ids)) != len(ids):
        return f"duplicate ids in {sorted(ids)}"
    if len(ids) < min_count:
        return f"needs at least {min_count} ids, got {len(ids)}"
    placeholders = ",".join("?" * len(ids))
    rows = {
        r[0]: (r[1], r[2], r[3])
        for r in conn.execute(
            f"SELECT id, superseded_by, status, length(content) FROM knowledge "
            f"WHERE id IN ({placeholders})",
            list(ids),
        )
    }
    missing = sorted(set(ids) - set(rows))
    if missing:
        return f"no knowledge row for ids {missing}"
    stale = sorted(
        i for i, (sup, status, _n) in rows.items() if sup is not None or status == "archived"
    )
    if stale:
        return f"ids {stale} are superseded or archived"
    if max_chars is not None:
        too_long = sorted(i for i, (_s, _st, n) in rows.items() if n > max_chars)
        if too_long:
            return f"ids {too_long} are longer than {max_chars} characters"
    return None


def consolidate_ingest(
    config: Config,
    target_ids: list[int],
    cluster_hash: str,
    response: str,
    *,
    model_used: str = RESIDENT_PRODUCER,
) -> dict:
    """Process one cluster's agent verdict.

    A 'merge' verdict writes a pending action='merge' candidate (origin='consolidate',
    target_ids set) for review. An explicit 'keep' verdict writes a *discarded* marker
    recording that the agent judged the cluster distinct — so the anti-re-proposal
    guard won't re-judge the same cluster on every future sleep run (techne#108 review).
    An unparseable or invalid answer writes nothing and counts as ``unparsed``, so the
    cluster is offered again (techne#1246).

    The cluster_hash is RECOMPUTED from target_ids — never trusted from the caller — so a
    stored prompt_hash always corresponds to its real target ids and can't silently defeat
    `_already_proposed`. Returns counts.
    """
    counts = {
        "proposed": 0, "written": 0, "kept": 0, "errors": 0, "skipped": 0, "refused": 0,
        "unparsed": 0, "invalid": 0,
    }
    verdict = parse_consolidation_response(response)
    _ensure_system_session(config.db_path)
    raw_for_store = response if config.reflect.log_raw_response else None
    conn = connect(config.db_path)
    try:
        # Enforce the anti-re-proposal guard at INGEST too (techne#170). consolidate_emit
        # skips already-proposed clusters, but a direct ingest — or a duplicate ingest of
        # the same cluster — bypasses that and would re-add a candidate the agent/human
        # already judged. Re-check on the recomputed hash; no-op if already on record.
        # Ids first (techne#1257): the hash below sorts them, which a non-integer
        # id would crash.
        if (why := invalid_target_ids(conn, target_ids, max_chars=MAX_ENTRY_CHARS)) is not None:
            log.warning("consolidate_ingest: refused ids %s: %s", target_ids, why)
            counts["invalid"] += 1
            counts["reason"] = why
            return counts
        ch = _cluster_hash(target_ids)  # recompute; the passed cluster_hash is advisory only
        if _already_proposed(conn, ch):
            counts["skipped"] += 1
            return counts
        # THE BACKSTOP TO `consolidate_clusters` LEAVING CARDS OUT (techne#823). A
        # direct ingest names its own target_ids, so the selection policy does not
        # reach it. A merge over a `document_card` supersedes the card and mints a
        # pointerless `fact` in its place, whichever documents the cards named, so it
        # is refused whatever the model judged. Recorded as a discarded marker, like
        # a keep, so the cluster is not offered again.
        if verdict is not None and _has_document_card(conn, target_ids):
            _insert_consolidation_candidate(
                conn,
                target_ids=target_ids,
                cluster_hash=ch,
                content="(refused — a target is a document_card, techne#823)",
                ktype="fact",
                confidence="low",
                status="discarded",
                decided_by="consolidate-guard",
                decision_reason="refused: document_card target",
                raw=raw_for_store,
                model_used=model_used,
            )
            counts["refused"] += 1
        # The same backstop for lesson types (techne#1195): a merge would supersede a
        # principle without rewriting its rule, so the band would render the old one.
        elif verdict is not None and _has_type(conn, target_ids, LESSON_TYPES_SQL):
            _insert_consolidation_candidate(
                conn,
                target_ids=target_ids,
                cluster_hash=ch,
                content="(refused — a target is a lesson, techne#1195)",
                ktype="fact",
                confidence="low",
                status="discarded",
                decided_by="consolidate-guard",
                decision_reason="refused: lesson-type target",
                raw=raw_for_store,
                model_used=model_used,
            )
            counts["refused"] += 1
        elif verdict is None and not _explicit_verdict(response, "keep"):
            # UNPARSEABLE IS NOT A KEEP (techne#1246). A refusal, a truncated reply or
            # an invalid merge used to write the keep marker, and `_already_proposed`
            # then hid the cluster forever. No marker: the next emit offers it again.
            log.debug("consolidate_ingest: unparseable answer for %s, not recorded", ch)
            counts["unparsed"] += 1
        elif verdict is None:
            _insert_consolidation_candidate(
                conn,
                target_ids=target_ids,
                cluster_hash=ch,
                content="(kept — agent judged these entries distinct)",
                ktype="fact",
                confidence="low",
                status="discarded",
                decided_by="agent-triage",
                decision_reason="keep",
                raw=raw_for_store,
                model_used=model_used,
            )
            counts["kept"] += 1
        else:
            _insert_consolidation_candidate(
                conn,
                target_ids=target_ids,
                cluster_hash=ch,
                content=verdict["content"],
                ktype=verdict["type"],
                confidence=verdict["confidence"],
                status="pending",
                decided_by=None,
                decision_reason=None,
                raw=raw_for_store,
                model_used=model_used,
            )
            counts["proposed"] += 1
            counts["written"] += 1
        conn.commit()
    except Exception:
        conn.rollback()
        log.exception(
            "consolidate_ingest: unexpected error (cluster_hash=%s target_ids=%s)",
            cluster_hash,
            target_ids,
        )
        counts["errors"] += 1
    finally:
        conn.close()
    return counts


# ---------------------------------------------------------------------------
# Dream / recombine pass (techne#108 PR B)
# ---------------------------------------------------------------------------
# Surfaces NON-OBVIOUS connections across already-promoted knowledge.
# Selector: shared tag (deterministic, no fastembed). Abstention-first: the
# DREAM_PROMPT makes 'none' the easy default; noise control is paramount.
#
# Noise controls:
#   - Only high-confidence live rows (confidence='high', superseded_by IS NULL).
#   - Skip meta/identity rows (memory-type:user/feedback/project tags).
#   - Skip generic/giant tags (> min(60% of eligible rows, 3*group_size) rows).
#   - group_size cap (default 4) and max_groups cap (default 10).
#   - Anti-churn: group_hash (same _cluster_hash mechanic) stored under
#     origin='dream'; scoped separately from consolidate so the two passes
#     never cross-block each other.
#   - Forced LOW confidence on all dream candidates; never auto-promote.
# ---------------------------------------------------------------------------

_DREAM_SKIP_TAGS = frozenset({"memory-type:user", "memory-type:feedback", "memory-type:project"})


def _tag_has_any(tags: str | None, skip: frozenset) -> bool:
    """Return True if any comma-separated token in *tags* is in *skip*."""
    if not tags:
        return False
    return any(t.strip() in skip for t in tags.split(","))


def _already_proposed_dream(conn, group_hash: str) -> bool:
    """Dream group already has a proposal — pending, promoted, OR discarded.

    Sibling of _already_proposed scoped to origin='dream' so dream and consolidate
    proposals never cross-block each other (a group proposed by dream is NOT skipped
    by consolidate's check, and vice-versa — origin isolates the two passes).
    """
    return (
        conn.execute(
            """SELECT 1 FROM knowledge_candidates
                WHERE prompt_hash = ? AND origin = 'dream'
                  AND status IN ('pending', 'promoted', 'discarded') LIMIT 1""",
            (group_hash,),
        ).fetchone()
        is not None
    )


DREAM_PROMPT = """Here are stored knowledge entries that share a common topic.
ONLY propose a new insight if together they clearly imply something GENUINELY NEW,
NON-OBVIOUS, and USEFUL — something that is NOT already stated by any single entry.

MOST groups will NOT yield a real connection. When in doubt, abstain.

# Entries
{entries}

# Your task
Respond ONLY with a JSON object:
  {{
    "verdict": "connect" | "none",
    "content": "<the new combined insight, one sentence>",  // required for connect
    "type": "{types}",                                       // required for connect
    "basis": "<one line: which facts combine and why>"      // required for connect
  }}
- "connect": only when the entries together — not any single one alone — imply a
  genuinely new insight worth storing. Write the clearest statement as `content`.
- "none": the entries are independently useful but do not imply anything new together.
Use "none" (and nothing else) unless you are confident the connection is real and
non-trivial. Output the JSON object and nothing else.
"""


def recombine_groups(config: Config, *, max_groups: int = 10, group_size: int = 4) -> list[dict]:
    """Select groups of related-but-distinct live knowledge for recombination.

    Selector: shared tag (deterministic, no fastembed). Returns
    ``[{"group_ids": sorted([...]), "rows": [row dicts], "via": "tag:<tag>"}]``.

    Noise controls applied here:
    - Only high-confidence live rows (superseded_by IS NULL, confidence='high',
      status != 'archived' — techne#1033 review round 2: a soft-archived row is out
      of the default working set, and recombining it feeds a retired fact back into
      a dream-derived candidate as though it were still current).
    - Skip meta/identity rows: tags containing memory-type:user, memory-type:feedback,
      or memory-type:project are excluded — recombining identity/feedback/project-state
      with factual knowledge produces noise, not insight.
    - Giant-tag guard: any tag shared by too many rows is too generic to signal a
      meaningful relationship. Threshold = max(group_size, min(60% of eligible rows,
      3*group_size)). The OR of the two conditions fires at the lower (stricter)
      threshold, but a floor of group_size prevents false positives on tiny corpora
      where the 60% rule would otherwise filter every shared tag.
    - group_size cap (up to 4 rows per group, most-recent first by updated_at DESC).
    - max_groups cap (default 10).
    - Dedup by sorted id-set; skip groups whose ids are a subset of a group already
      added (a strict-subset group adds no new cross-fact signal).
    """
    conn = connect(config.db_path)
    try:
        raw = conn.execute(
            "SELECT id, type, content, tags, confidence, updated_at FROM knowledge "
            "WHERE superseded_by IS NULL AND confidence='high' AND status != 'archived' "
            f"AND type NOT IN {LESSON_TYPES_SQL} "
            "ORDER BY updated_at DESC"
        ).fetchall()
        rows_all = [dict(r) for r in raw]
    finally:
        conn.close()

    # Meta-tag exclusion.
    eligible = [r for r in rows_all if not _tag_has_any(r.get("tags"), _DREAM_SKIP_TAGS)]

    if not eligible:
        return []

    n_eligible = len(eligible)
    # Giant-tag guard: OR of two conditions (fire at the lower/stricter threshold),
    # but floored at group_size so tiny corpora (where 60% is < group_size) don't
    # have EVERY shared tag mislabeled as generic. Formula:
    #   max(group_size, min(0.6 * n_eligible, 3 * group_size))
    # On large corpora the 3*group_size absolute cap dominates; on medium corpora
    # the 60% fractional cap dominates; the floor prevents false positives when
    # n_eligible is very small.
    giant_threshold = max(group_size, min(0.6 * n_eligible, 3 * group_size))

    # Build per-tag row-id lists (rows already ordered most-recent first above).
    by_tag: dict[str, list[int]] = {}
    by_id: dict[int, dict] = {r["id"]: r for r in eligible}
    for r in eligible:
        for raw_tag in (r.get("tags") or "").split(","):
            tag = raw_tag.strip()
            if not tag:
                continue
            by_tag.setdefault(tag, []).append(r["id"])

    groups: list[dict] = []
    added_sets: list[frozenset] = []
    seen_hashes: set[str] = set()

    for tag, row_ids in by_tag.items():
        if len(groups) >= max_groups:
            break
        # Dedup ids preserving the most-recent-first order (a row may carry a
        # duplicated tag token, e.g. tags="foo,foo", which would otherwise inflate
        # the counts and yield a degenerate group with the same row twice).
        seen_ids: set[int] = set()
        uniq_ids = [i for i in row_ids if not (i in seen_ids or seen_ids.add(i))]
        if len(uniq_ids) < 2:
            continue
        # Giant-tag guard (on distinct rows).
        if len(uniq_ids) > giant_threshold:
            continue
        ids = sorted(uniq_ids[:group_size])
        id_set = frozenset(ids)
        key = _cluster_hash(ids)
        if key in seen_hashes:
            continue
        # Subset dedup: no new cross-fact signal if ids are a subset of something added.
        if any(id_set.issubset(s) for s in added_sets):
            continue
        seen_hashes.add(key)
        added_sets.append(id_set)
        groups.append(
            {
                "group_ids": ids,
                "rows": [by_id[i] for i in ids],
                "via": f"tag:{tag}",
            }
        )

    return groups


def dream_emit(config: Config, *, max_groups: int = 10) -> list[dict]:
    """Render one recombination prompt per fresh group for the agent to answer with its
    own model. Skips groups already proposed (anti-re-proposal, origin='dream'). Returns
    ``[{"group_hash", "group_ids", "prompt"}]``; the agent answers each `prompt` and
    feeds it back via dream_ingest with the same group_hash + group_ids."""
    _ensure_system_session(config.db_path)
    groups = recombine_groups(config, max_groups=max_groups)
    conn = connect(config.db_path)
    try:
        batch = []
        for g in groups:
            gh = _cluster_hash(g["group_ids"])
            if _already_proposed_dream(conn, gh):
                continue
            from techne.core.prompts import render_prompt

            prompt = render_prompt(
                config, "dream", DREAM_PROMPT,
                entries=_render_cluster(g["rows"], limit=DREAM_ENTRY_CHARS),
                types=", ".join(VALID_TYPES),
            )
            batch.append({"group_hash": gh, "group_ids": g["group_ids"], "prompt": prompt})
    finally:
        conn.close()
    return batch


def parse_dream_response(raw: str) -> dict | None:
    """Parse the agent's JSON dream verdict. Returns a normalized dict for a valid
    'connect' with non-empty content and type in VALID_TYPES, or None for
    'none'/unparseable/invalid (caller treats as abstain)."""
    obj = extract_json_object(raw or "")
    if not isinstance(obj, dict) or obj.get("verdict") != "connect":
        return None
    content = obj.get("content")
    if not isinstance(content, str) or not content.strip():
        return None
    ktype = obj.get("type") if obj.get("type") in VALID_TYPES else "fact"
    return {"verdict": "connect", "content": content.strip(), "type": ktype}


def _insert_dream_candidate(
    conn,
    *,
    group_ids: list[int],
    group_hash: str,
    content: str,
    ktype: str,
    confidence: str,
    status: str,
    decided_by: str | None,
    decision_reason: str | None,
    raw: str | None,
    # REQUIRED, NO DEFAULT — see the note on conflict._insert_candidate. A defaulted
    # producer label lets a headless row claim a resident agent judged it, silently.
    model_used: str,
) -> None:
    """Insert a dream candidate row.

    Sibling of _insert_consolidation_candidate with origin='dream' and action='add'
    (a new derived fact — NOT a merge; the basis facts stay live). Written as a
    separate function rather than generalizing _insert_consolidation_candidate to avoid
    any risk of altering consolidate's hardcoded origin/action values.
    """
    conn.execute(
        """INSERT INTO knowledge_candidates
             (scope, type, content, tags, confidence, source_session_id,
              source_thread_id, model_used, prompt_hash, raw_response,
              action, target_ids, origin, status, decided_by, decision_reason)
           VALUES ('knowledge', ?, ?, '', ?, ?, NULL, ?, ?, ?,
                   'add', ?, 'dream', ?, ?, ?)""",
        (
            ktype,
            redact_credentials(content),
            confidence,
            SYSTEM_SLEEP_SESSION,
            model_used,
            group_hash,
            redact_credentials(raw) if raw else None,
            json.dumps(sorted(group_ids)),
            status,
            decided_by,
            redact_credentials(decision_reason) if decision_reason else decision_reason,
        ),
    )


def dream_ingest(
    config: Config,
    group_ids: list[int],
    group_hash: str,
    response: str,
    *,
    model_used: str = RESIDENT_PRODUCER,
) -> dict:
    """Process one group's agent dream verdict.

    A 'connect' verdict writes a PENDING action='add' candidate (origin='dream',
    confidence='low' forced — speculative by construction, never trust the model's
    confidence, target_ids=group_ids for provenance/audit) for human review.

    An explicit 'none' verdict writes a *discarded* keep-memory marker (origin='dream')
    so the group is never re-judged on future dream runs — same pattern as
    consolidate's 'keep' marker. An unparseable answer writes nothing and counts as
    ``unparsed``, so the group is offered again (techne#1246).

    The group_hash is RECOMPUTED from group_ids — never trusted from the caller — so a
    stored prompt_hash always corresponds to its real group ids and can't silently defeat
    _already_proposed_dream. Returns counts.
    """
    counts = {
        "proposed": 0, "written": 0, "kept": 0, "errors": 0, "skipped": 0, "unparsed": 0,
        "invalid": 0,
    }
    verdict = parse_dream_response(response)
    _ensure_system_session(config.db_path)
    raw_for_store = response if config.reflect.log_raw_response else None
    conn = connect(config.db_path)
    try:
        # Anti-churn: enforce at ingest too (mirrors consolidate_ingest techne#170 fix).
        if (why := invalid_target_ids(conn, group_ids)) is not None:
            log.warning("dream_ingest: refused ids %s: %s", group_ids, why)
            counts["invalid"] += 1
            counts["reason"] = why
            return counts
        gh = _cluster_hash(group_ids)  # recompute; caller-supplied hash is advisory only
        if _already_proposed_dream(conn, gh):
            counts["skipped"] += 1
            return counts
        if verdict is None and not _explicit_verdict(response, "none"):
            # Unparseable is not a 'none' (techne#1246): no marker, offered again.
            log.debug("dream_ingest: unparseable answer for %s, not recorded", gh)
            counts["unparsed"] += 1
        elif verdict is None:
            _insert_dream_candidate(
                conn,
                group_ids=group_ids,
                group_hash=gh,
                content="(no connection — agent found no non-obvious link)",
                ktype="fact",
                confidence="low",
                status="discarded",
                decided_by="agent-triage",
                decision_reason="none",
                raw=raw_for_store,
                model_used=model_used,
            )
            counts["kept"] += 1
        else:
            # Confidence FORCED to 'low' — dream candidates are speculative by
            # construction; the model's stated confidence is ignored.
            _insert_dream_candidate(
                conn,
                group_ids=group_ids,
                group_hash=gh,
                content=verdict["content"],
                ktype=verdict["type"],
                confidence="low",
                status="pending",
                decided_by=None,
                decision_reason=None,
                raw=raw_for_store,
                model_used=model_used,
            )
            counts["proposed"] += 1
            counts["written"] += 1
        conn.commit()
    except Exception:
        conn.rollback()
        log.exception(
            "dream_ingest: unexpected error (group_hash=%s group_ids=%s)",
            group_hash,
            group_ids,
        )
        counts["errors"] += 1
    finally:
        conn.close()
    return counts
