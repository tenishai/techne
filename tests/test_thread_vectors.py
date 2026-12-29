"""A thread's vector must follow its summary (issue 1486).

`save_threads` updates a thread in place, so the row keeps its rowid and the old
summary's vector until `backfill_vectors` is told the row changed.
"""

import sqlite3

import pytest

np = pytest.importorskip("numpy")
sqlite_vec = pytest.importorskip("sqlite_vec")

from techne.core import search
from techne.core.database import _migrate, connect, init_db
from techne.core.thread_orchestrator import Thread, save_threads
from techne.core.vector_status import _unembedded_count


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    class Model:
        dim = 4
        name = "fake"

        def embed(self, texts):
            return [np.full(4, float(len(t)), dtype="float32") for t in texts]

    monkeypatch.setattr(search.embeddings_mod, "backend_available", lambda: True)
    monkeypatch.setattr(search, "_get_embedding_model", lambda *a, **k: Model())
    path = tmp_path / "test.db"
    conn = init_db(path)
    conn.execute("INSERT INTO sessions (id) VALUES ('s')")
    conn.commit()
    conn.close()
    return path


def _save(db_path, summary, num=1):
    save_threads([Thread(thread_num=num, label="a thread", summary=summary)], "s", db_path)


def _backfill(db_path):
    counts = search.backfill_vectors(db_path)
    if not counts:
        pytest.skip("this interpreter can't load SQLite extensions")
    return counts["threads"]


def _query(db_path, sql):
    conn = connect(db_path)
    try:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        return conn.execute(sql).fetchone()[0]
    finally:
        conn.close()


def _embedded_length(db_path):
    """Length of the text the only thread's vector was made from."""
    blob = _query(
        db_path,
        "SELECT v.embedding FROM threads_vec v JOIN threads t ON t.rowid = v.rowid",
    )
    return np.frombuffer(blob, dtype="float32")[0]


def test_an_edited_summary_is_embedded_again(db_path):
    _save(db_path, "before")
    assert _backfill(db_path) == 1
    _save(db_path, "after the edit")
    conn = connect(db_path)
    try:
        assert _unembedded_count(conn, "threads_vec") == 1, "`vectors status` must report it"
    finally:
        conn.close()

    assert _backfill(db_path) == 1
    assert _embedded_length(db_path) == len("after the edit")


def test_an_edit_during_the_embed_is_not_lost(db_path, monkeypatch):
    """The vector being written is the old text's, so the row must stay flagged."""
    _save(db_path, "before")
    model = search._get_embedding_model()

    class EditsMidEmbed(type(model)):
        edited = False

        def embed(self, texts):
            if not self.edited:
                self.edited = True
                _save(db_path, "edited meanwhile")
            return super().embed(texts)

    editing = EditsMidEmbed()
    monkeypatch.setattr(search, "_get_embedding_model", lambda *a, **k: editing)
    _backfill(db_path)
    _backfill(db_path)
    assert _embedded_length(db_path) == len("edited meanwhile")
    assert _query(db_path, "SELECT vec_stale FROM threads") == 0


def test_saving_the_same_summary_embeds_nothing(db_path):
    _save(db_path, "the same")
    assert _backfill(db_path) == 1
    _save(db_path, "the same")
    assert _backfill(db_path) == 0


def test_a_second_save_does_not_hide_an_edit(db_path):
    _save(db_path, "before")
    _backfill(db_path)
    _save(db_path, "after the edit")
    _save(db_path, "after the edit")
    assert _backfill(db_path) == 1


def test_a_new_thread_does_not_inherit_a_deleted_ones_vector(db_path):
    """SQLite gives the new row the deleted row's rowid, which has a vector already."""
    _save(db_path, "the first one", num=1)
    _backfill(db_path)
    rowid = _query(db_path, "SELECT rowid FROM threads")
    conn = connect(db_path)
    conn.execute("DELETE FROM threads")
    conn.commit()
    conn.close()
    _save(db_path, "another", num=2)
    assert _query(db_path, "SELECT rowid FROM threads") == rowid

    assert _backfill(db_path) == 1
    assert _embedded_length(db_path) == len("another")


def test_doctor_counts_a_changed_summary_as_unembedded(db_path):
    from techne.config import Config
    from techne.core.checks import check_vector_coverage

    _save(db_path, "before")
    _backfill(db_path)
    _save(db_path, "after the edit")
    conn = connect(db_path)
    conn.execute("UPDATE threads SET updated_at = '2026-01-01 00:00:00'")  # past the grace window
    conn.commit()
    conn.close()

    config = Config()
    config.db_path = db_path
    result = check_vector_coverage(config)
    assert "threads 0/1 embedded" in result.detail
    assert result.remedy


def test_migration_31_marks_existing_threads_and_replays(tmp_path):
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.execute("CREATE TABLE schema_version (version INTEGER)")
    conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, summary TEXT)")
    conn.execute("INSERT INTO threads VALUES ('t', 'saved before v31')")
    for _ in range(2):  # a replayed step must not die on "duplicate column"
        _migrate(conn, 30, 31)
    assert conn.execute("SELECT vec_stale FROM threads").fetchone()[0] == 1
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 31
    conn.close()


def test_migration_31_without_a_threads_table(tmp_path):
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.execute("CREATE TABLE schema_version (version INTEGER)")
    _migrate(conn, 30, 31)
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 31
    conn.close()
