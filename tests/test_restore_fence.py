"""The restore fence (techne#1258).

Reproduced on main before this change: a connection open across `restore_all_dbs`
committed into the unlinked file without an error, and the row was gone from the
restored store. These tests pin the fence that stops that: a restore refuses while
a writer is open, proceeds once it closes, and new writers wait for its commit.
"""

from __future__ import annotations

import gc
import os
import sqlite3
import threading
import time

import pytest

from techne.config import Config
from techne.core import restore_fence
from techne.core.database import connect, init_db
from techne.core.maintenance import RestoreError, backup_all_dbs, restore_all_dbs
from techne.core.stores import plain_connect, store_path

pytestmark = pytest.mark.skipif(restore_fence.fcntl is None, reason="flock is POSIX-only")


@pytest.fixture
def config(tmp_path):
    cfg = Config()
    cfg.db_path = tmp_path / "techne.db"
    cfg.data_dir = tmp_path
    init_db(cfg.db_path).close()
    return cfg


def _add(conn: sqlite3.Connection, text: str) -> None:
    conn.execute(
        "INSERT INTO knowledge (type, content, confidence) VALUES ('fact', ?, 'high')", (text,)
    )
    conn.commit()


def _contents(config) -> list[str]:
    conn = connect(config.db_path)
    try:
        return [r[0] for r in conn.execute("SELECT content FROM knowledge ORDER BY id")]
    finally:
        conn.close()


def _backup_with(config, text: str):
    conn = connect(config.db_path)
    _add(conn, text)
    conn.close()
    return backup_all_dbs(config).dest


def _leftover_temps(config) -> list[str]:
    return [p.name for p in config.data_dir.iterdir() if ".restore-tmp" in p.name]


def test_a_writer_open_across_the_restore_makes_it_refuse_and_keeps_its_write(config):
    """The repro: before the fence this restore went ahead and the write below
    vanished. Now the restore refuses, live is untouched, and the write lands."""
    backup = _backup_with(config, "kept")
    inode = os.stat(config.db_path).st_ino
    writer = connect(config.db_path)
    try:
        with pytest.raises(RestoreError, match=r"refused.*techne\.db.*live DBs untouched"):
            restore_all_dbs(config, backup, pre_restore_backup=False, fence_wait_s=0.2)
        assert os.stat(config.db_path).st_ino == inode
        assert _leftover_temps(config) == []
        _add(writer, "written while the restore waited")
    finally:
        writer.close()
    assert _contents(config) == ["kept", "written while the restore waited"]


def test_the_restore_goes_ahead_once_the_open_writer_closes(config):
    backup = _backup_with(config, "kept")
    writer = connect(config.db_path, check_same_thread=False)  # closed from the timer thread
    _add(writer, "replaced by the restore")
    closer = threading.Timer(0.3, writer.close)
    closer.start()
    try:
        res = restore_all_dbs(config, backup, pre_restore_backup=False, fence_wait_s=5)
    finally:
        closer.join()
    assert res.restored == ["techne"]
    assert _contents(config) == ["kept"]
    conn = connect(config.db_path)  # a write after the restore lands in the new file
    _add(conn, "after")
    conn.close()
    assert _contents(config) == ["kept", "after"]


def test_a_new_connection_waits_for_the_restore_and_then_gives_up(config, monkeypatch):
    monkeypatch.setattr(restore_fence, "CONNECT_WAIT_S", 0.2)
    with restore_fence.exclusive([config.db_path], wait_s=1):
        started = time.monotonic()
        with pytest.raises(restore_fence.RestoreInProgress, match="being restored") as exc:
            connect(config.db_path)
        assert time.monotonic() - started >= 0.2
    # An OperationalError, so "database is locked" handling covers it too.
    assert isinstance(exc.value, sqlite3.OperationalError)
    connect(config.db_path).close()  # released on exit


def test_a_connection_opened_during_the_commit_waits_for_it(config):
    held = threading.Event()
    release = threading.Event()

    def restorer() -> None:
        with restore_fence.exclusive([config.db_path], wait_s=1):
            held.set()
            release.wait(2)

    t = threading.Thread(target=restorer)
    t.start()
    held.wait(2)
    threading.Timer(0.2, release.set).start()
    started = time.monotonic()
    conn = connect(config.db_path)  # blocks until the restorer lets go
    waited = time.monotonic() - started  # measured before join, which waits anyway
    conn.close()
    t.join()
    assert waited >= 0.15


def test_a_domain_db_writer_is_fenced_too(config):
    path = store_path(config, "librarian")
    plain_connect(path).close()
    backup = backup_all_dbs(config).dest
    writer = plain_connect(path)
    try:
        with pytest.raises(RestoreError, match="librarian"):
            restore_all_dbs(config, backup, pre_restore_backup=False, fence_wait_s=0.2)
    finally:
        writer.close()
    restore_all_dbs(config, backup, pre_restore_backup=False, fence_wait_s=1)


def test_a_close_that_fails_keeps_the_fence(config):
    """A connection SQLite refuses to close is still open and can still write."""
    backup = _backup_with(config, "kept")
    conn = connect(config.db_path)
    errors: list[BaseException] = []

    def close_from_another_thread() -> None:
        try:
            conn.close()
        except sqlite3.ProgrammingError as e:
            errors.append(e)

    t = threading.Thread(target=close_from_another_thread)
    t.start()
    t.join()
    assert errors, "expected SQLite to refuse a cross-thread close"
    try:
        with pytest.raises(RestoreError, match="refused"):
            restore_all_dbs(config, backup, pre_restore_backup=False, fence_wait_s=0.2)
    finally:
        conn.close()


def test_a_connection_that_is_never_closed_releases_the_fence_when_collected(config):
    backup = _backup_with(config, "kept")
    conn = connect(config.db_path)
    del conn
    gc.collect()
    restore_all_dbs(config, backup, pre_restore_backup=False, fence_wait_s=0.5)


def test_the_long_lived_read_connection_does_not_block_a_restore(config):
    """It is opened with fence=False; tests/test_read_conn.py covers its reconnect."""
    backup = _backup_with(config, "kept")
    reader = connect(config.db_path, fence=False)
    try:
        restore_all_dbs(config, backup, pre_restore_backup=False, fence_wait_s=0.2)
    finally:
        reader.close()


def test_ensure_db_and_its_callers_leave_nothing_open(tmp_path, monkeypatch):
    """techne#1462: three callers dropped init_db()'s connection, and with it the
    shared fence `techne restore` waits on. Every connection must be closed."""
    from techne.config import Config
    from techne.core import archivist, database
    from techne.lifecycle import init_session_for_external_id, run_session_start

    opened = []
    real = database.connect

    def tracking(*args, **kwargs):
        conn = real(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(database, "connect", tracking)
    cfg = Config()
    cfg.data_dir = tmp_path
    cfg.db_path = tmp_path / "t.db"
    monkeypatch.setattr(archivist, "_resolve_archivist_path", lambda config: tmp_path / "a.db")

    database.ensure_db(cfg.db_path)
    run_session_start(cfg)
    init_session_for_external_id(cfg, "task-1")
    archivist.archivist_db(cfg)

    assert len(opened) >= 4
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            conn.execute("SELECT 1")
