"""Issue 1452: a listing cut short by --limit says so, with the real total."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from click.testing import CliRunner

from techne.cli import _limit_notice, main
from techne.config import Config
from techne.core import patterns
from techne.core.architect import architect_db
from techne.core.cards import upsert_document_card
from techne.core.database import connect, init_db
from techne.core.knowledge import store

ROWS = 5


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A store holding ROWS matches for every listing, plus rows each filter must not count."""
    monkeypatch.setenv("TECHNE_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("architect:\n  pattern_targets: [techne, cabal]\n")
    db = tmp_path / "techne.db"
    init_db(db).close()
    conn = connect(db)
    for n in range(ROWS + 2):  # the last two: too old for `history`, nothing to resume
        extra = n >= ROWS
        conn.execute(
            "INSERT INTO sessions (id, started_at) VALUES (?, datetime('now', ?))",
            (f"session-{n}", "-90 days" if extra else "-1 hour"),
        )
        conn.execute(
            "INSERT INTO threads (id, session_id, thread_num, label, summary, resume_points)"
            " VALUES (?, ?, 1, ?, 'did things', ?)",
            (f"thread-{n}", f"session-{n}", f"label {n}", "" if extra else "next"),
        )
        conn.execute(
            "INSERT INTO knowledge_candidates"
            " (scope, type, content, source_session_id, model_used, prompt_hash, status)"
            " VALUES ('knowledge', 'fact', ?, 'session-0', 'm', 'h', ?)",
            (f"candidate {n}", "discarded" if extra else "pending"),
        )
    conn.commit()
    conn.close()
    for n in range(ROWS):
        store(db, f"distinct fact number {n}", type="fact")
        url = f"claude-code-transcript:s{n}"
        upsert_document_card(db, source_url=url, doc_id=n, source_version="v1", title=f"card {n}")
    store(db, "a decision", type="decision")

    adb = architect_db(Config.load())
    url = "https://example.com/r"
    inv = patterns.upsert_investigation(
        adb, url=url, surveyed_at="2026-06-26", verdict="patterns-only"
    )
    for n in range(ROWS + 1):
        target = "techne" if n < ROWS else "cabal"
        pid, _ = patterns.add_pattern(
            adb,
            investigation_id=inv,
            name=f"Pattern {n}",
            source_url=url,
            body=f"**What**: x{n}\n\n**Where to apply in {target}**: here.",
        )
        if n == ROWS:
            patterns.record_outcome(adb, pattern_id=pid, ref="o/r#1", kind="issue", state="filed")
    patterns.backfill_graph(adb)
    return tmp_path


LISTINGS = [
    ("architect", "applies", "techne"),
    ("architect", "unrealized"),
    ("knowledge", "list", "--type", "fact"),
    ("threads", "--active"),
    ("history",),
    ("reflect", "review"),
    ("librarian", "cards", "list"),
]
each_listing = pytest.mark.parametrize("cmd", LISTINGS, ids=" ".join)


def _run(*cmd):
    res = CliRunner().invoke(main, list(cmd), catch_exceptions=False)
    assert res.exit_code == 0, res.output
    return res


@each_listing
def test_a_cut_listing_reports_the_total_before_and_after_its_rows(home, cmd):
    res = _run(*cmd, "--limit", "3")
    notice = f"3 of {ROWS} shown; use --limit {ROWS} to see all"
    assert res.stderr.splitlines() == [notice, notice]
    assert notice not in res.stdout
    lines = res.output.splitlines()  # stdout and stderr in the order they were written
    assert lines[0] == lines[-1] == notice and len(lines) > 2


@each_listing
@pytest.mark.parametrize("limit", [ROWS, ROWS + 1])
def test_a_complete_listing_says_nothing(home, cmd, limit):
    res = _run(*cmd, "--limit", str(limit))
    assert res.stderr == ""
    assert res.stdout


@each_listing
def test_help_shows_the_default_limit(cmd):
    path = [w for w in cmd if not w.startswith("--") and w not in ("fact", "techne")]
    out = " ".join(_run(*path, "--help").output.split())
    assert "[default: " in out[out.index("--limit") :]


def test_a_terminal_gets_the_notice_once_at_the_end(monkeypatch, capsys):
    monkeypatch.setattr("sys.stderr.isatty", lambda: True, raising=False)
    with _limit_notice([1, 2], 2, lambda: [1, 2, 3]):
        assert capsys.readouterr().err == ""
    assert capsys.readouterr().err == "2 of 3 shown; use --limit 3 to see all\n"


@pytest.mark.parametrize("cut", ["head -1", "tail -1"])
def test_the_notice_survives_a_piped_cut(home, cut):
    out = subprocess.run(
        f'"{sys.executable}" -m techne.cli history --limit 3 2>&1 | {cut}',
        shell=True,
        capture_output=True,
        text=True,
        env={**os.environ, "TECHNE_HOME": str(home)},
        timeout=60,
    ).stdout
    assert out == f"3 of {ROWS} shown; use --limit {ROWS} to see all\n"
