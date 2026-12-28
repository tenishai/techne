"""`backfill_vectors` must not hold the write lock while it runs the model.

It runs beside a live server: from the SessionStart hook, and at each start of the
container image on an existing store. A lock held across an embed made the server's own store fail.
"""

import sqlite3

import pytest

np = pytest.importorskip("numpy")
sqlite_vec = pytest.importorskip("sqlite_vec")

from techne.core import search
from techne.core.database import connect, init_db
from techne.core.knowledge import store


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "test.db"
    init_db(path).close()
    return path


class _Model:
    """Calls `during(texts)` where the real model would be working."""

    dim = 4
    name = "fake"

    def __init__(self, during):
        self.during = during
        self.seen = []

    def embed(self, texts):
        self.seen.append(list(texts))
        self.during(texts)
        return [np.full(4, float(len(t)), dtype="float32") for t in texts]


def _backfill(monkeypatch, db_path, during, on_load=lambda: None):
    model = _Model(during)

    def load(*args, **kwargs):
        on_load()
        return model

    monkeypatch.setattr(search.embeddings_mod, "backend_available", lambda: True)
    monkeypatch.setattr(search, "_get_embedding_model", load)
    counts = search.backfill_vectors(db_path, batch_size=2)
    if not counts:
        pytest.skip("this interpreter can't load SQLite extensions")
    return model, counts


def _write_now(db_path, sql, args=()):
    """Write from another connection, failing at once if the lock is held."""
    conn = sqlite3.connect(db_path, timeout=0)
    try:
        conn.execute(sql, args)
        conn.commit()
    finally:
        conn.close()


def test_another_process_can_write_while_the_model_loads_and_runs(monkeypatch, db_path):
    ids = [store(db_path, f"fact {i}", type="fact", confidence="high") for i in range(5)]
    touch = "UPDATE knowledge SET confidence = 'medium' WHERE id = ?"

    # The second run has vec tables to sweep, and only an edited row to embed.
    for _ in range(2):
        model, counts = _backfill(
            monkeypatch,
            db_path,
            during=lambda texts: _write_now(db_path, touch, (ids[0],)),
            on_load=lambda: _write_now(db_path, touch, (ids[1],)),
        )
        assert model.seen and counts["knowledge"]
        _write_now(db_path, "UPDATE knowledge SET vec_stale = 1 WHERE id = ?", (ids[2],))


def test_a_row_edited_while_it_is_embedded_is_embedded_again(monkeypatch, db_path):
    row_id = store(db_path, "before", type="fact", confidence="high")

    def edit_once(texts):
        if "before" in texts:
            _write_now(
                db_path,
                "UPDATE knowledge SET content = 'after the edit', vec_stale = 1 WHERE id = ?",
                (row_id,),
            )

    model, _ = _backfill(monkeypatch, db_path, during=edit_once)

    assert [t for batch in model.seen for t in batch] == ["before", "after the edit"]
    conn = connect(db_path)
    try:
        stale = conn.execute("SELECT vec_stale FROM knowledge WHERE id = ?", (row_id,)).fetchone()
    finally:
        conn.close()
    assert stale[0] == 0


def test_an_older_backfill_does_not_replace_a_newer_ones_vector(monkeypatch, db_path):
    """Two backfills overlap: the row is edited while the first one embeds it, and the
    second embeds the new text and finishes before the first writes."""
    row_id = store(db_path, "before", type="fact", confidence="high")
    second = []

    def edit_then_run_a_second_backfill(texts):
        if "before" in texts and not second:
            _write_now(
                db_path,
                "UPDATE knowledge SET content = 'after the edit', vec_stale = 1 WHERE id = ?",
                (row_id,),
            )
            second.append(search.backfill_vectors(db_path, batch_size=2))

    _backfill(monkeypatch, db_path, during=edit_then_run_a_second_backfill)

    assert second and second[0]["knowledge"] == 1
    conn = connect(db_path)
    try:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        blob = conn.execute(
            "SELECT embedding FROM knowledge_vec WHERE rowid = ?", (row_id,)
        ).fetchone()[0]
    finally:
        conn.close()
    assert np.frombuffer(blob, dtype="float32")[0] == len("after the edit")
