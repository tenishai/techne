"""Which older facts might a new fact have overtaken? The first step of the `revise` rail.

No model and no writes. For each new row it returns a short list of older live rows, best
first, from three signals:

  * the new row names the older one's id;
  * the two share rare words (an IDF-weighted overlap);
  * their stored vectors are close.

WHY NOT `conflict.select_conflict_candidates`. That one compares rows of the same `type`
sharing a tag, and tags are optional and free-form. A decision often overtakes a fact.

The vector signal is optional. Without sqlite-vec, or before a backfill, the other two
still run, and `pairs_for` reports that through its second return value so a caller can
say so instead of quietly finding less.
"""

from __future__ import annotations

import logging
import math
import re
import sqlite3
from collections import Counter, defaultdict

from techne.core.cards import CARD_TYPE
from techne.core.knowledge import LESSON_TYPES_SQL

log = logging.getLogger(__name__)

#: Older rows offered per new row.
DEFAULT_SHORTLIST = 20
#: How deep each ranking is read before the two are fused.
_DEPTH = 200
#: Reciprocal-rank constant: how much the very top of a ranking outweighs the rest.
_RRF_K = 30
#: Damps the length normalisation, so a two-word row can't outrank a real match.
_LENGTH_DAMPING = 20
#: A word in more than this share of rows says nothing about the subject.
_COMMON_SHARE = 0.05
#: In a small store that share rounds to nothing, so a word this rare always counts.
_COMMON_MIN = 25

_TOKEN = re.compile(r"[a-z0-9][a-z0-9_.\-]{2,}")
_NUMBER = re.compile(r"(?<![\w.])\d{1,9}(?![\w.]*\d)")
#: A number written as a knowledge id: "knowledge 12", "knowledge #12", "🧠12".
_MARKED_ID = re.compile(r"(?:knowledge\s+#?|🧠\s*)(\d{1,9})", re.IGNORECASE)


def _tokens(text: str) -> set[str]:
    return {t.rstrip(".-_") for t in _TOKEN.findall(text.lower())}


def _live_rows(conn: sqlite3.Connection) -> dict[int, dict]:
    return {
        r["id"]: dict(r)
        for r in conn.execute(
            "SELECT id, type, content, tags, confidence, event_at, created_at FROM knowledge "
            "WHERE superseded_by IS NULL AND status != 'archived' "
            # Cards point at librarian documents. They state nothing that can go out of date.
            f"AND type NOT IN {LESSON_TYPES_SQL} AND type != ?",
            (CARD_TYPE,),
        )
    }


def _vector_ranking(conn: sqlite3.Connection, new_id: int, older: set[int]) -> list[int]:
    """Older ids by vector distance. Empty when the new row has no stored vector."""
    row = conn.execute("SELECT embedding FROM knowledge_vec WHERE rowid = ?", (new_id,)).fetchone()
    if row is None:
        return []
    near = conn.execute(
        "SELECT rowid FROM knowledge_vec WHERE embedding MATCH ? AND k = ? ORDER BY distance",
        (row[0], _DEPTH),
    )
    return [r[0] for r in near if r[0] in older]


def _vectors_ready(conn: sqlite3.Connection) -> bool:
    from techne.core.search import _ensure_sqlite_vec

    try:
        ready = _ensure_sqlite_vec(conn)
        if ready:
            conn.execute("SELECT rowid FROM knowledge_vec LIMIT 1").fetchone()
    except sqlite3.Error as e:  # no such table: nothing has been embedded yet
        log.debug("revise: knowledge_vec unreadable: %s", e)
        ready = False
    if not ready:
        log.warning("revise: no vector search here, using shared words and named ids only")
    return ready


def pairs_for(
    conn: sqlite3.Connection, new_ids: list[int], *, shortlist: int = DEFAULT_SHORTLIST
) -> tuple[dict[int, list[dict]], bool]:
    """``({new_id: [older rows, best first]}, vectors_used)``.

    "Older" means a lower id: ids follow the order rows were written, while `event_at`
    can be back-dated. New ids that are no longer live are left out. Rows the new row
    names by id always make the list, even past ``shortlist``.
    """
    if shortlist < 1:
        raise ValueError(f"shortlist must be >= 1, got {shortlist}")
    rows = _live_rows(conn)
    tokens = {i: _tokens(r["content"] or "") for i, r in rows.items()}
    seen_in = Counter(t for ts in tokens.values() for t in ts)
    common = max(_COMMON_MIN, len(rows) * _COMMON_SHARE)
    holders: dict[str, list[int]] = defaultdict(list)
    for i, ts in tokens.items():
        for t in ts:
            if seen_in[t] <= common:
                holders[t].append(i)

    vectors = _vectors_ready(conn)
    out: dict[int, list[dict]] = {}
    for new_id in new_ids:
        if new_id not in rows:
            continue
        older = {i for i in rows if i < new_id}

        overlap: dict[int, float] = defaultdict(float)
        for t in tokens[new_id]:
            for i in holders.get(t, ()):
                if i in older:
                    overlap[i] += math.log(1 + len(rows) / seen_in[t])
        words = sorted(
            overlap,
            key=lambda i: (-overlap[i] / math.sqrt(len(tokens[i]) + _LENGTH_DAMPING), -i),
        )[:_DEPTH]
        near = _vector_ranking(conn, new_id, older) if vectors else []

        fused: dict[int, float] = defaultdict(float)
        for ranking in (words, near):
            for place, i in enumerate(ranking):
                fused[i] += 1 / (_RRF_K + place)
        best = sorted(fused, key=lambda i: (-fused[i], -i))

        # A number is an id only if the row it points at also looks related. "30 days"
        # would otherwise spend a slot on row 30.
        text = rows[new_id]["content"] or ""
        marked = {int(n) for n in _MARKED_ID.findall(text)}
        numbers = {int(n) for n in _NUMBER.findall(text)}
        mentioned = (marked | (numbers & fused.keys())) & older
        named = sorted(mentioned, key=lambda i: (-fused.get(i, 0.0), -i))
        picked = named + [i for i in best if i not in named][: max(0, shortlist - len(named))]
        out[new_id] = [rows[i] for i in picked]
        log.debug("revise: row %s: %d named, %d offered", new_id, len(named), len(picked))
    return out, vectors
