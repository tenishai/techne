"""The restore fence (techne#1258): a restore waits for open writers, and new ones wait for it.

``restore_all_dbs`` replaces each live db file with ``os.replace``. A connection
that was open across the swap keeps its file descriptors on the old, unlinked
file, so its next commit succeeds and is lost (reproduced: the row is gone from
the restored store, with no error). Documenting "stop other techne processes
first" did not fence anything, and every open Claude session runs hooks and an
MCP server.

The fence is one ``flock`` per db, on ``<db>.restore.lock`` beside it:

* every WRITING connection holds a SHARED lock for its whole life (``hold``),
  taken when it opens and released when it closes or is collected;
* a restore takes the EXCLUSIVE lock on every db it will replace (``exclusive``)
  just before its commit pass, so it waits until the writers open at that moment
  have closed, and writers that open during the commit wait for it to finish.

Hooks and MCP tool calls open a connection per call, so waits are short. The
MCP server's long-lived READ connection (``core/read_conn.py``) is opened
without the fence: it is ``query_only``, so it cannot lose a write, and it checks
the file's inode before every call and reconnects after a restore. Holding the
fence there would block every restore for as long as a session is open.

Where ``fcntl`` is absent (Windows) the fence is a no-op, as the migration lock
in ``core/migrator.py`` is.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import time
from collections.abc import Generator
from pathlib import Path
from typing import IO

try:
    import fcntl  # POSIX only
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

#: How long a new connection waits for a restore's commit pass, which is a few
#: unlinks and renames. Matches the 5 s busy_timeout every connection sets.
CONNECT_WAIT_S = 5.0
#: How long a restore waits for open writers to close before refusing.
RESTORE_WAIT_S = 30.0
_POLL_S = 0.05


class RestoreInProgress(sqlite3.OperationalError):
    """A restore held the fence for longer than a new connection will wait.

    An ``OperationalError``, so callers that already treat "database is locked"
    as a transient failure treat this the same way."""


def fence_path(db_path: Path) -> Path:
    db_path = Path(db_path)
    return db_path.with_name(db_path.name + ".restore.lock")


def _try_lock(fh: IO[bytes], mode: int, wait_s: float) -> bool:
    assert fcntl is not None
    # The clock is read only once the lock is contended, so the common path (no
    # restore running) costs one flock call and nothing else.
    deadline: float | None = None
    while True:
        try:
            fcntl.flock(fh, mode | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            now = time.monotonic()
            if deadline is None:
                deadline = now + wait_s
            if now >= deadline:
                return False
            time.sleep(_POLL_S)


def hold(db_path: Path, wait_s: float | None = None) -> IO[bytes] | None:
    """Take the SHARED fence on ``db_path``; the caller keeps the returned handle open
    for as long as its connection is. ``None`` where flock is unavailable."""
    if fcntl is None:
        return None
    if wait_s is None:
        wait_s = CONNECT_WAIT_S
    path = fence_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "ab")  # noqa: SIM115 - lives as long as the connection
    try:
        if not _try_lock(fh, fcntl.LOCK_SH, wait_s):
            raise RestoreInProgress(
                f"{db_path} is being restored; gave up after {wait_s:g}s ({path} is held)"
            )
    except BaseException:
        fh.close()
        raise
    return fh


@contextlib.contextmanager
def exclusive(db_paths: list[Path], wait_s: float = RESTORE_WAIT_S) -> Generator[None]:
    """Hold the EXCLUSIVE fence on every path at once, or raise ``TimeoutError``
    naming the ones still held open.

    All or nothing on each attempt: holding one db's lock while waiting for
    another could stall a process that has the second open and is opening the first."""
    if fcntl is None:
        yield
        return
    handles: list[IO[bytes]] = []
    for p in sorted({Path(p) for p in db_paths}):
        fp = fence_path(p)
        fp.parent.mkdir(parents=True, exist_ok=True)
        handles.append(open(fp, "ab"))  # noqa: SIM115 - closed in finally
    try:
        deadline = time.monotonic() + wait_s
        while True:
            busy: list[str] = []
            taken: list[IO[bytes]] = []
            for fh in handles:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    taken.append(fh)
                except BlockingIOError:
                    busy.append(os.path.basename(fh.name).removesuffix(".restore.lock"))
            if not busy:
                break
            for fh in taken:
                fcntl.flock(fh, fcntl.LOCK_UN)
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"other techne processes still have {', '.join(busy)} open after {wait_s:g}s"
                )
            time.sleep(_POLL_S)
        log.debug("restore fence: exclusive on %d db(s)", len(handles))
        yield
    finally:
        for fh in handles:
            fh.close()  # closing releases the lock


class FencedConnection(sqlite3.Connection):
    """A ``sqlite3.Connection`` that owns its shared fence handle and drops it on close.

    A connection that is never closed releases the fence when it is collected,
    because the handle goes with it."""

    _fence: IO[bytes] | None = None

    def close(self) -> None:
        # Release only after a close that worked: if close raises (wrong thread,
        # say) the connection is still open and can still write, so it keeps the fence.
        super().close()
        fh, self._fence = self._fence, None
        if fh is not None:
            fh.close()


def fenced_connect(db_path: Path, *, fence: bool = True, **kwargs) -> sqlite3.Connection:
    """``sqlite3.connect`` holding the shared fence for the connection's life.

    ``fence=False`` is for read-only connections that re-check the file themselves."""
    if not fence:
        return sqlite3.connect(str(db_path), **kwargs)
    fh = hold(db_path)
    try:
        conn = sqlite3.connect(str(db_path), factory=FencedConnection, **kwargs)
    except BaseException:
        if fh is not None:
            fh.close()
        raise
    conn._fence = fh
    return conn
