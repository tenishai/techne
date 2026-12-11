"""The lossless directory form of the architect corpus (issue #1366)."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from techne.core.architect import ARCHITECT_SCHEMA
from techne.core.pattern_share import ShareFormatError, export_dir, import_dir
from techne.core.patterns import (
    add_pattern,
    add_relation,
    dedup_url,
    get_pattern,
    record_outcome,
    retire,
    store_snapshot,
    supersede,
    tag_pattern,
    upsert_investigation,
)
from techne.core.stores import SqliteStore, plain_connect

TABLES = ("investigations", "patterns", "pattern_applies", "pattern_relations", "pattern_outcomes")


@pytest.fixture()
def home(tmp_path, monkeypatch):
    h = tmp_path / "techne-home"
    h.mkdir()
    (h / "config.yaml").write_text("architect:\n  pattern_targets: [techne, kobo]\n")
    monkeypatch.setenv("TECHNE_HOME", str(h))
    return h


def _db(path):
    SqliteStore("architect", path).migrate(ARCHITECT_SCHEMA)
    return path


def _rows(db):
    conn = plain_connect(db)
    try:
        return {
            t: sorted(
                json.dumps(dict(r), sort_keys=True) for r in conn.execute(f"SELECT * FROM {t}")
            )
            for t in TABLES
        }
    finally:
        conn.close()


def _mk(db, name, url=None, topic="eval-harness"):
    url = url or f"https://github.com/x/{name.lower().replace(' ', '-')}"
    inv = upsert_investigation(db, url=url, surveyed_at="2026-06-26", verdict="patterns-only")
    pid, _ = add_pattern(
        db,
        investigation_id=inv,
        name=name,
        source_url=url,
        source_path="src/a.py:1-9",
        body="**Where to apply in techne**: the egress rail.",
    )
    tag_pattern(db, pid, topic=topic)
    return pid


@pytest.fixture()
def full(tmp_path, home):
    """A store with every kind of row: all three statuses, relations, applies,
    outcomes, and a skip investigation that owns no pattern."""
    db = _db(tmp_path / "a.db")
    a = _mk(db, "Alpha Gauge")
    b = _mk(db, "Beta Gauge")
    c = _mk(db, "Gamma Gauge")
    supersede(db, old_id=a, new_id=b, absorbed="the rail")
    retire(db, pattern_id=c, reason="standard idiom")
    add_relation(db, src_pattern_id=b, dst_name="Gamma Gauge")
    tag_pattern(db, b, applies=["kobo"])
    record_outcome(db, pattern_id=b, ref="tenishai/techne#1366", kind="issue", state="filed")
    upsert_investigation(
        db,
        url="https://github.com/x/skipped",
        surveyed_at="2026-07-01",
        verdict="skip-with-flag",
        skip_reason="thin",
    )
    return db


def test_round_trip_into_an_empty_store_reproduces_every_table(full, tmp_path):
    assert all(_rows(full)[t] for t in TABLES), "the fixture must exercise every table"
    out = tmp_path / "share"
    export_dir(full, out)
    fresh = _db(tmp_path / "b.db")
    import_dir(fresh, out)
    assert _rows(fresh) == _rows(full)
    assert store_snapshot(fresh) == store_snapshot(full)
    statuses = {r["status"] for r in map(json.loads, _rows(fresh)["patterns"])}
    assert statuses == {"active", "superseded", "retired"}


def test_second_import_changes_nothing(full, tmp_path):
    out = tmp_path / "share"
    export_dir(full, out)
    fresh = _db(tmp_path / "b.db")
    import_dir(fresh, out)
    before = _rows(fresh)
    counts = import_dir(fresh, out)
    assert _rows(fresh) == before
    assert all(c["inserted"] == c["updated"] == 0 for c in counts.values())


def test_export_writes_the_same_bytes_twice(full, tmp_path):
    out = tmp_path / "share"
    export_dir(full, out)
    first = {p.relative_to(out): p.read_bytes() for p in out.rglob("*.json")}
    written = export_dir(full, out)
    assert {p.relative_to(out): p.read_bytes() for p in out.rglob("*.json")} == first
    assert sum(written.values()) == 0


def test_two_homes_converge_through_one_directory(tmp_path, home):
    shared = tmp_path / "share"
    a = _db(tmp_path / "a.db")
    b = _db(tmp_path / "b.db")
    base = _mk(a, "Base Gauge")
    export_dir(a, shared)
    import_dir(b, shared)

    # Each home works on its own: A supersedes the base, B adds a pattern and tags the base.
    new_a = _mk(a, "Successor Gauge")
    supersede(a, old_id=base, new_id=new_a, absorbed="all of it")
    _mk(b, "Other Gauge")
    tag_pattern(b, base, topic="policy-enforcement")

    # pull, import, export, push, in turn.
    for db in (a, b, a):
        import_dir(db, shared)
        export_dir(db, shared)

    assert _rows(a) == _rows(b)
    p = get_pattern(b, base)
    assert (p["status"], p["superseded_by"], p["absorbed"]) == ("superseded", new_a, "all of it")
    # B's topic change and A's supersession are different columns of the same row;
    # the further-moved row (superseded) wins, so its topic is A's.
    assert p["topic"] == "eval-harness"


def test_a_retirement_arrives_with_its_reason(tmp_path, home):
    shared = tmp_path / "share"
    a = _db(tmp_path / "a.db")
    b = _db(tmp_path / "b.db")
    pid = _mk(a, "Doomed Gauge")
    export_dir(a, shared)
    import_dir(b, shared)
    retire(a, pattern_id=pid, reason="docs only")
    export_dir(a, shared)
    import_dir(b, shared)
    p = get_pattern(b, pid)
    assert (p["status"], p["retired_reason"]) == ("retired", "docs only")


def test_an_import_never_reactivates_a_pattern(tmp_path, home):
    shared = tmp_path / "share"
    a = _db(tmp_path / "a.db")
    b = _db(tmp_path / "b.db")
    pid = _mk(a, "Stale Gauge")
    export_dir(a, shared)
    import_dir(b, shared)
    retire(b, pattern_id=pid, reason="superseded upstream")
    import_dir(b, shared)  # the shared copy still says active
    assert get_pattern(b, pid)["status"] == "retired"


def test_dedup_on_the_receiving_side_sees_imported_skips(full, tmp_path):
    out = tmp_path / "share"
    export_dir(full, out)
    fresh = _db(tmp_path / "b.db")
    import_dir(fresh, out)
    seen = dedup_url(fresh, "https://github.com/x/skipped")
    assert seen["investigations"], seen


def test_a_newer_format_is_refused_before_any_write(full, tmp_path):
    out = tmp_path / "share"
    export_dir(full, out)
    fmt = json.loads((out / "FORMAT.json").read_text())
    fmt["version"] += 1
    (out / "FORMAT.json").write_text(json.dumps(fmt))
    fresh = _db(tmp_path / "b.db")
    with pytest.raises(ShareFormatError, match="upgrade techne"):
        import_dir(fresh, out)
    assert all(not v for v in _rows(fresh).values())


def test_schema_version_alone_does_not_refuse(full, tmp_path):
    # A store built by SqliteStore.migrate reads user_version 0 whatever its shape;
    # refusing on that number refused a real corpus. Columns are the guard.
    out = tmp_path / "share"
    export_dir(full, out)
    fmt = json.loads((out / "FORMAT.json").read_text())
    fmt["schema_version"] = 99
    (out / "FORMAT.json").write_text(json.dumps(fmt))
    fresh = _db(tmp_path / "b.db")
    import_dir(fresh, out)
    assert _rows(fresh) == _rows(full)


def test_a_directory_without_format_is_refused(tmp_path):
    (tmp_path / "share" / "patterns").mkdir(parents=True)
    fresh = _db(tmp_path / "b.db")
    with pytest.raises(ShareFormatError, match="FORMAT.json"):
        import_dir(fresh, tmp_path / "share")
    assert all(not v for v in _rows(fresh).values())


def test_an_unknown_column_rolls_back_the_whole_import(full, tmp_path):
    out = tmp_path / "share"
    export_dir(full, out)
    victim = sorted((out / "patterns").glob("*.json"))[-1]
    row = json.loads(victim.read_text())
    row["future_column"] = "x"
    victim.write_text(json.dumps(row))
    fresh = _db(tmp_path / "b.db")
    with pytest.raises(ShareFormatError, match="future_column.*upgrade techne"):
        import_dir(fresh, out)
    assert all(not v for v in _rows(fresh).values())


def test_cli_export_dir_then_import(full, tmp_path, home, monkeypatch):
    from techne.cli import main

    out = tmp_path / "share"
    monkeypatch.setattr("techne.core.architect.architect_db", lambda config: full)
    r = CliRunner().invoke(main, ["architect", "export", "--dir", str(out)])
    assert r.exit_code == 0, r.output
    assert (out / "FORMAT.json").is_file()
    fresh = _db(tmp_path / "b.db")
    monkeypatch.setattr("techne.core.architect.architect_db", lambda config: fresh)
    r = CliRunner().invoke(main, ["architect", "import", str(out)])
    assert r.exit_code == 0, r.output
    assert "inserted" in r.output
    assert _rows(fresh) == _rows(full)
    r = CliRunner().invoke(
        main, ["architect", "export", "--dir", str(out), "-o", str(tmp_path / "x.md")]
    )
    assert r.exit_code != 0


def test_snapshot_ignores_physical_column_order(tmp_path, home):
    # A migrated store gains columns at the end; a fresh one has them in schema order.
    a = _db(tmp_path / "a.db")
    _mk(a, "Order Gauge")
    b = tmp_path / "b.db"
    conn = plain_connect(a)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(patterns)")]
    finally:
        conn.close()
    _db(b)
    conn = plain_connect(b)
    try:
        # Rebuild b's patterns table with the same columns in reverse order.
        conn.execute("DROP TABLE patterns")
        conn.execute(f"CREATE TABLE patterns ({', '.join(reversed(cols))})")
        conn.commit()
    finally:
        conn.close()
    out = tmp_path / "share"
    export_dir(a, out)
    import_dir(b, out)
    assert store_snapshot(a) == store_snapshot(b)


def test_snapshot_ignores_insertion_order_of_keyless_rows(tmp_path, home):
    # pattern_outcomes has no id column, and with columns sorted by name its first
    # one is `kind`, which is not unique. Same rows, inserted in opposite orders.
    a = _db(tmp_path / "a.db")
    b = _db(tmp_path / "b.db")
    for db, refs in ((a, ("r1", "r2")), (b, ("r2", "r1"))):
        pid = _mk(db, "Outcome Gauge")
        for ref in refs:
            record_outcome(db, pattern_id=pid, ref=ref, kind="issue", state="filed")
        conn = plain_connect(db)
        try:
            conn.execute("UPDATE pattern_outcomes SET recorded_at = '2026-01-01 00:00:00'")
            conn.execute("UPDATE patterns SET created_at = '2026-01-01 00:00:00'")
            conn.commit()
        finally:
            conn.close()
    assert store_snapshot(a) == store_snapshot(b)
