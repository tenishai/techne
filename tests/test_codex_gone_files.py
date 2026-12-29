"""Issue #1254: rows for files that no longer exist, a grammar that won't load, and
what the watcher indexes."""

import sqlite3
import time

import pytest

pytest.importorskip("tree_sitter")
pytest.importorskip("tree_sitter_python")

from techne.codex import source  # noqa: E402
from techne.codex.source import RepoSource, _GrammarCache, purge_gone_files  # noqa: E402
from techne.core.codex import CODEX_SCHEMA  # noqa: E402


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "a.py").write_text("def alpha():\n    return 1\n")
    (root / "pkg" / "b.py").write_text("from a import alpha\n\ndef beta():\n    return alpha()\n")
    return root


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "codex.db"
    conn = sqlite3.connect(path)
    conn.executescript(CODEX_SCHEMA)
    conn.close()
    return path


def _files(db):
    conn = sqlite3.connect(db)
    try:
        return {r[0] for r in conn.execute("SELECT DISTINCT file FROM symbols")}
    finally:
        conn.close()


def _walk(db, repo):
    src = RepoSource(db, repo, languages=["python"])
    src.initial_walk()
    return src


def test_a_renamed_file_leaves_no_rows_behind(db, repo):
    _walk(db, repo)
    (repo / "pkg" / "b.py").rename(repo / "pkg" / "c.py")
    src = _walk(db, repo)
    assert src.last_gone == ["pkg/b.py"]
    assert _files(db) == {"a.py", "pkg/c.py"}
    conn = sqlite3.connect(db)
    edges = conn.execute("SELECT COUNT(*) FROM edges WHERE from_symbol LIKE 'pkg/b.py%'").fetchone()
    conn.close()
    assert edges == (0,)
    assert _walk(db, repo).last_gone == []


def test_a_file_that_is_there_but_unreadable_keeps_its_rows(db, repo):
    """A broken link is still something; only an absent path is a deletion."""
    _walk(db, repo)
    (repo / "a.py").unlink()
    (repo / "a.py").symlink_to(repo / "nowhere.py")
    assert purge_gone_files(db, repo) == []


def test_a_file_whose_directory_became_a_file_is_gone(db, repo):
    _walk(db, repo)
    (repo / "pkg" / "b.py").unlink()
    (repo / "pkg").rmdir()
    (repo / "pkg").write_text("")
    assert purge_gone_files(db, repo) == ["pkg/b.py"]


def test_a_missing_root_purges_nothing(db, repo):
    _walk(db, repo)
    repo.rename(repo.with_name("elsewhere"))
    assert purge_gone_files(db, repo) == []
    assert _files(db) == {"a.py", "pkg/b.py"}


def test_a_stored_path_outside_the_repo_is_left_alone(db, repo):
    _walk(db, repo)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE symbols SET file = '/nowhere/else.py' WHERE file = 'a.py'")
    conn.commit()
    conn.close()
    assert purge_gone_files(db, repo) == []


def test_a_grammar_that_fails_to_load_is_a_failed_file_not_an_empty_one(db, repo, monkeypatch):
    _walk(db, repo)
    (repo / "a.py").write_text("def renamed():\n    return 1\n")

    class Broken(_GrammarCache):
        loads = 0

        def _load(self, language):
            Broken.loads += 1
            self._langs[language] = None

    broken = Broken()
    monkeypatch.setattr(source, "_GRAMMAR", broken)
    src = RepoSource(db, repo, languages=["python"])
    src.initial_walk(force=True)
    assert src.last_failed == 2
    assert Broken.loads == 1  # tried once a walk, not once a file
    assert _files(db) == {"a.py", "pkg/b.py"}  # the old rows are kept

    # The failure is not remembered: the next walk tries again.
    src.initial_walk(force=True)
    assert Broken.loads == 2


def _wait(predicate):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_the_watcher_follows_deletes_and_renames_and_skips_a_venv(db, repo):
    pytest.importorskip("watchdog")
    (repo / ".venv").mkdir()
    src = RepoSource(db, repo, languages=["python"], debounce_ms=20)
    src.initial_walk()
    src.start_watch()
    try:
        (repo / ".venv" / "vendored.py").write_text("def vendored():\n    return 1\n")
        (repo / "a.py").unlink()
        assert _wait(lambda: _files(db) == {"pkg/b.py"}), _files(db)
        # On its own, so the purge for the delete can't cover for the rename.
        (repo / "pkg" / "b.py").rename(repo / "pkg" / "c.py")
        assert _wait(lambda: _files(db) == {"pkg/c.py"}), _files(db)
    finally:
        src.stop_watch()
    assert _files(db) == {"pkg/c.py"}


def test_the_watcher_tries_a_broken_grammar_again_at_each_edit(db, repo, monkeypatch):
    """A grammar installed while the watcher runs is picked up at the next edit."""
    pytest.importorskip("watchdog")

    class Installable(_GrammarCache):
        installed = True
        failed = 0

        def _load(self, language):
            if self.installed:
                return super()._load(language)
            self.failed += 1
            self._langs[language] = None

    grammar = Installable()
    monkeypatch.setattr(source, "_GRAMMAR", grammar)
    src = RepoSource(db, repo, languages=["python"], debounce_ms=20)
    src.initial_walk()

    def names():
        conn = sqlite3.connect(db)
        try:
            return {r[0] for r in conn.execute("SELECT name FROM symbols WHERE file = 'a.py'")}
        finally:
            conn.close()

    grammar.installed = False
    grammar._langs.clear()
    src.start_watch()
    try:
        (repo / "a.py").write_text("def second():\n    return 1\n")
        assert _wait(lambda: grammar.failed > 0)
        assert "alpha" in names()
        grammar.installed = True
        (repo / "a.py").write_text("def third():\n    return 1\n")
        assert _wait(lambda: "third" in names()), names()
    finally:
        src.stop_watch()
