"""Two backfills that start together must not fail on creating the same vec table."""

import sqlite3
import threading
import time

import pytest

sqlite_vec = pytest.importorskip("sqlite_vec")

from techne.core.search import _ensure_vec_table


def _open(path):
    conn = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)
    try:
        conn.enable_load_extension(True)
    except AttributeError:
        pytest.skip("this interpreter can't load SQLite extensions")
    sqlite_vec.load(conn)
    return conn


def test_a_table_created_by_another_process_meanwhile_is_not_an_error(tmp_path):
    path = tmp_path / "t.db"
    first, second = _open(path), _open(path)
    first.execute("PRAGMA journal_mode=WAL")
    first.execute("BEGIN IMMEDIATE")
    _ensure_vec_table(first, "knowledge_vec", 4)  # not committed: `second` can't see it

    errors = []

    def create():
        try:
            _ensure_vec_table(second, "knowledge_vec", 4)
        except Exception as exc:  # noqa: BLE001 - reported by the assert below
            errors.append(exc)

    waiting = threading.Thread(target=create)
    waiting.start()
    time.sleep(0.3)  # `second` is now waiting for the write lock
    assert waiting.is_alive()
    first.execute("COMMIT")
    waiting.join(timeout=10)

    assert not waiting.is_alive()
    assert errors == []
