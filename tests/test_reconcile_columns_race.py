"""Two connections adding the same missing column at once both succeed (techne#1415).

reconcile_columns read PRAGMA table_info and then ran ALTER TABLE ADD COLUMN outside
any write lock, and the reconcile passes run outside the migration flock on the first
connect after an upgrade. Two processes could both see the column missing and the
second ALTER failed with "duplicate column name".

The race is made deterministic by pausing each connection right after its first
table_info read until the other has made its own (or a timeout passes, which is what
happens once the second connection is blocked on the write lock).
"""

from __future__ import annotations

import sqlite3
import threading

import pytest

from techne.core import migrator

_SCHEMA = """
CREATE TABLE IF NOT EXISTS widgets (
    id INTEGER PRIMARY KEY,
    name TEXT,
    color TEXT DEFAULT 'red'
);
"""


class _PauseAfterFirstTableInfo:
    """A connection whose first `PRAGMA table_info` waits on a shared barrier."""

    def __init__(self, conn: sqlite3.Connection, barrier: threading.Barrier) -> None:
        self._conn = conn
        self._barrier = barrier
        self._paused = False

    def execute(self, sql, *args):
        result = self._conn.execute(sql, *args)
        if "table_info" in sql and not self._paused:
            self._paused = True
            try:
                self._barrier.wait()
            except threading.BrokenBarrierError:
                pass
        return result

    def __getattr__(self, name):
        return getattr(self._conn, name)


@pytest.mark.parametrize("racers", [1, 2])
def test_racing_reconcile_adds_column_once(tmp_path, racers):
    db = tmp_path / "race.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE widgets (id INTEGER PRIMARY KEY, name TEXT)")
    conn.commit()
    conn.close()

    barrier = threading.Barrier(racers, timeout=1.5)
    errors: list[BaseException] = []

    def run() -> None:
        c = sqlite3.connect(db, timeout=10)
        try:
            migrator.reconcile_columns(_PauseAfterFirstTableInfo(c, barrier), _SCHEMA)
        except BaseException as exc:  # noqa: BLE001 -- reported below
            errors.append(exc)
        finally:
            c.close()

    threads = [threading.Thread(target=run) for _ in range(racers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    conn = sqlite3.connect(db)
    try:
        cols = [row[1] for row in conn.execute("PRAGMA table_info(widgets)")]
    finally:
        conn.close()
    assert cols == ["id", "name", "color"]


def test_no_missing_column_leaves_no_transaction_open(tmp_path):
    db = tmp_path / "ok.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE widgets (id INTEGER PRIMARY KEY, name TEXT, color TEXT)")
    conn.commit()
    try:
        migrator.reconcile_columns(conn, _SCHEMA)
        assert not conn.in_transaction
    finally:
        conn.close()
