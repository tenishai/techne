"""The revise rail's pair finder: which older rows are offered against a new one."""

from __future__ import annotations

import pytest

from techne.core import revise_pairs
from techne.core.database import connect, init_db
from techne.core.knowledge import store


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "revise.db"
    init_db(path).close()
    return path


@pytest.fixture
def no_vectors(monkeypatch):
    monkeypatch.setattr(revise_pairs, "_vectors_ready", lambda conn: False)


def _offered(db, new_id, **kw):
    conn = connect(db)
    try:
        pairs, _ = revise_pairs.pairs_for(conn, [new_id], **kw)
    finally:
        conn.close()
    return [r["id"] for r in pairs[new_id]] if new_id in pairs else None


def test_a_decision_is_offered_the_fact_it_overtook(db, no_vectors):
    """Different type, no shared tag: the conflict rail never compares these two."""
    old = store(db, "The widgetd gateway listens on port 9410", type="fact", tags="net")
    for n in range(8):
        store(db, f"Unrelated note number {n} about gardening", type="fact")
    new = store(db, "Decided to move widgetd to port 9500", type="decision", tags="plan")
    assert _offered(db, new)[0] == old


def test_a_row_named_by_id_is_kept_past_the_limit(db, no_vectors):
    named = store(db, "Completely different vocabulary here", type="fact")
    for n in range(6):
        store(db, f"frobnicator setting {n} for the turbine", type="fact")
    new = store(db, f"The frobnicator turbine changed; see knowledge {named}.", type="fact")
    offered = _offered(db, new, shortlist=1)
    assert offered == [named]


def test_numbers_inside_versions_and_addresses_are_not_ids(db, no_vectors):
    first = store(db, "alpha topic entirely alone", type="fact")
    assert first == 1
    new = store(db, "beta moved to 10.0.0.1 and v0.1.2", type="fact")
    assert _offered(db, new) == []


def test_a_plain_number_does_not_spend_a_slot(db, no_vectors):
    unrelated = store(db, "alpha topic entirely alone", type="fact")
    related = store(db, "marmot census is taken yearly", type="fact")
    new = store(db, f"marmot census now runs every {unrelated} days", type="fact")
    assert _offered(db, new) == [related]


def test_only_older_live_rows_are_offered(db, no_vectors):
    old = store(db, "zephyr relay runs on host kestrel", type="fact")
    retired = store(db, "zephyr relay runs on host osprey", type="fact")
    new = store(db, "zephyr relay runs on host merlin", type="fact")
    later = store(db, "zephyr relay runs on host harrier", type="fact")
    conn = connect(db)
    conn.execute("UPDATE knowledge SET superseded_by = ? WHERE id = ?", (old, retired))
    conn.commit()
    conn.close()
    assert _offered(db, new) == [old]
    assert _offered(db, retired) is None
    assert later not in _offered(db, new)


def test_generated_document_cards_are_neither_new_nor_old(db, no_vectors):
    store(db, "widgetd gateway port transcript", type="document_card", tags="doc:1")
    old = store(db, "The widgetd gateway listens on port 9410", type="fact")
    card = store(db, "widgetd gateway port question", type="document_card", tags="doc:2")
    new = store(db, "widgetd gateway moved to port 9500", type="fact")
    assert _offered(db, new) == [old]
    assert _offered(db, card) is None


def test_the_shortlist_is_capped(db, no_vectors):
    for n in range(5):
        store(db, f"quasar pump calibration {n}", type="fact")
    new = store(db, "quasar pump calibration redone", type="fact")
    assert len(_offered(db, new, shortlist=2)) == 2
    with pytest.raises(ValueError):
        _offered(db, new, shortlist=0)


def test_missing_vectors_are_reported_not_hidden(db):
    """A store with no knowledge_vec table still gets pairs, and the caller is told."""
    old = store(db, "heliograph mast height is 40 metres", type="fact")
    new = store(db, "heliograph mast height is 55 metres", type="fact")
    conn = connect(db)
    try:
        conn.execute("DROP TABLE IF EXISTS knowledge_vec")
        pairs, vectors_used = revise_pairs.pairs_for(conn, [new])
    finally:
        conn.close()
    assert vectors_used is False
    assert [r["id"] for r in pairs[new]] == [old]


def test_vectors_find_a_row_that_shares_no_words(db):
    """On a connection from `connect`, the way the rail opens it: the extension loads."""
    sqlite_vec = pytest.importorskip("sqlite_vec")
    from techne.core.search import _ensure_sqlite_vec

    old = store(db, "aardvark", type="fact")
    far = store(db, "bassoon", type="fact")
    new = store(db, "cormorant", type="fact")
    conn = connect(db)
    try:
        if not _ensure_sqlite_vec(conn):
            pytest.skip("this Python cannot load SQLite extensions")
        conn.execute("DROP TABLE IF EXISTS knowledge_vec")
        conn.execute("CREATE VIRTUAL TABLE knowledge_vec USING vec0(embedding float[2])")
        for i, v in ((old, [1.0, 0.0]), (far, [-1.0, 0.0]), (new, [0.9, 0.1])):
            conn.execute(
                "INSERT INTO knowledge_vec(rowid, embedding) VALUES (?, ?)",
                (i, sqlite_vec.serialize_float32(v)),
            )
        conn.commit()
    finally:
        conn.close()
    conn = connect(db)
    try:
        pairs, vectors_used = revise_pairs.pairs_for(conn, [new])
    finally:
        conn.close()
    assert vectors_used is True
    assert [r["id"] for r in pairs[new]] == [old, far]
