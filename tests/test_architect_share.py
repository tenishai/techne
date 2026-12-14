"""The lossless directory form of the architect corpus (issue #1366)."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from techne.core.architect import ARCHITECT_SCHEMA
from techne.core.pattern_share import ShareFormatError, export_dir, import_dir, is_empty_share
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
    # Give every column a value that is neither NULL nor its schema default somewhere,
    # so a column dropped on export or import cannot be refilled by the default and
    # pass unnoticed (Temperance, PR 1440 round 3).
    conn = plain_connect(db)
    try:
        with conn:
            conn.execute(
                "UPDATE investigations SET summary='a summary', maturity='alpha', "
                "lens='security', surveyed_by='kai' WHERE url='https://github.com/x/skipped'"
            )
            conn.execute(
                "UPDATE patterns SET lens_kind='security', confidence='high', "
                "source_commit='0123abc', valid_at='2026-06-27', "
                "created_at='2026-01-02 03:04:05' WHERE id=?",
                (b,),
            )
            conn.execute("UPDATE pattern_applies SET origin='curated' WHERE pattern_id=?", (b,))
            conn.execute(
                "UPDATE pattern_relations SET dst_pattern_id=?, kind='extends', "
                "resolution_status='resolved' WHERE src_pattern_id=?",
                (c, b),
            )
            conn.execute(
                "UPDATE pattern_outcomes SET kind='pr', state='shipped', "
                "recorded_at='2026-12-01', note='merged' WHERE pattern_id=?",
                (b,),
            )
    finally:
        conn.close()
    return db


def _undefaulted_columns(db):
    """Columns of the five tables where every row is NULL or the schema default."""
    conn = plain_connect(db)
    try:
        bare = []
        for t in TABLES:
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM {t}")]
            for info in conn.execute(f"PRAGMA table_info({t})"):
                col, default = info[1], (info[4] or "").strip("'")
                if all(r[col] is None or str(r[col]) == default for r in rows):
                    bare.append(f"{t}.{col}")
        return bare
    finally:
        conn.close()


def test_round_trip_into_an_empty_store_reproduces_every_table(full, tmp_path):
    assert all(_rows(full)[t] for t in TABLES), "the fixture must exercise every table"
    assert not _undefaulted_columns(full), "a column left at its default would round-trip by luck"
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


@pytest.mark.parametrize(
    "layout",
    ["FORMAT.json", "file:patterns"]
    + [f"dir:{sub}" for sub in ("investigations", "patterns", "applies", "relations", "outcomes")],
)
def test_any_trace_of_an_export_is_not_empty(tmp_path, layout):
    """Each thing an export writes, alone, makes a directory not empty: FORMAT.json,
    a file named after a table, or any one table subdirectory."""
    if layout == "FORMAT.json":
        (tmp_path / "FORMAT.json").write_text("{}")
    elif layout.startswith("file:"):
        (tmp_path / layout[5:]).write_text("")
    else:
        (tmp_path / layout[4:]).mkdir()
    assert is_empty_share(tmp_path) is False


def test_an_empty_directory_imports_nothing(tmp_path):
    (tmp_path / "share").mkdir()
    fresh = _db(tmp_path / "b.db")
    counts = import_dir(fresh, tmp_path / "share")
    assert all(c == {"inserted": 0, "updated": 0, "unchanged": 0} for c in counts.values())
    assert all(not v for v in _rows(fresh).values())


def test_a_directory_with_only_dotfiles_and_a_readme_imports_nothing(tmp_path):
    share = tmp_path / "share"
    (share / ".git").mkdir(parents=True)
    (share / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (share / "README.md").write_text("shared architect corpus\n")
    fresh = _db(tmp_path / "b.db")
    import_dir(fresh, share)
    assert all(not v for v in _rows(fresh).values())


def test_a_directory_with_row_files_but_no_format_is_refused(full, tmp_path):
    out = tmp_path / "share"
    export_dir(full, out)
    (out / "FORMAT.json").unlink()
    fresh = _db(tmp_path / "b.db")
    with pytest.raises(ShareFormatError, match="FORMAT.json"):
        import_dir(fresh, out)
    assert all(not v for v in _rows(fresh).values())


def test_cli_import_of_an_empty_directory_succeeds(tmp_path, home, monkeypatch):
    from techne.cli import main

    share = tmp_path / "share"
    (share / ".git").mkdir(parents=True)
    fresh = _db(tmp_path / "b.db")
    monkeypatch.setattr("techne.core.architect.architect_db", lambda config: fresh)
    r = CliRunner().invoke(main, ["architect", "import", str(share)])
    assert r.exit_code == 0, r.output
    assert "nothing to import" in r.output


def test_cli_import_of_a_missing_directory_is_still_refused(tmp_path, home):
    from techne.cli import main

    r = CliRunner().invoke(main, ["architect", "import", str(tmp_path / "typo")])
    assert r.exit_code != 0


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


# --- each merge rule, with two different values for one key, in both import orders ---


def _set(db, sql, args=()):
    conn = plain_connect(db)
    try:
        conn.execute(sql, args)
        conn.commit()
    finally:
        conn.close()


def _one(db, sql, args=()):
    conn = plain_connect(db)
    try:
        return conn.execute(sql, args).fetchone()[0]
    finally:
        conn.close()


def _diverge_then_sync(tmp_path, edit_a, edit_b, first):
    """Two homes share one base, each edits the same row its own way, then they sync
    through one directory with `first` going first. Returns both stores."""
    shared = tmp_path / f"share-{first}"
    a = _db(tmp_path / f"a-{first}.db")
    b = _db(tmp_path / f"b-{first}.db")
    pid = _mk(a, "Rule Gauge")
    add_relation(a, src_pattern_id=pid, dst_name="Missing Gauge")
    record_outcome(a, pattern_id=pid, ref="tenishai/techne#1", kind="issue", state="filed")
    tag_pattern(a, pid, applies=["kobo"])
    export_dir(a, shared)
    import_dir(b, shared)
    edit_a(a, pid)
    edit_b(b, pid)
    order = (a, b, a) if first == "a" else (b, a, b)
    for db in order:
        import_dir(db, shared)
        export_dir(db, shared)
    assert _rows(a) == _rows(b)
    return a, pid


@pytest.mark.parametrize("first", ["a", "b"])
def test_excluded_applies_beats_curated(tmp_path, home, first):
    # origin is the only non-key column, and body < curated < excluded alphabetically,
    # so the column tie-break agrees with the rank here: this pins the outcome, not
    # the rank. These sync tests pin outcomes end to end; that each rank is needed is
    # test_each_rank_beats_the_column_tie_break's job.
    def excl(db, pid):
        _set(
            db,
            "UPDATE pattern_applies SET origin='excluded' WHERE pattern_id=? AND target='kobo'",
            (pid,),
        )

    def cur(db, pid):
        _set(
            db,
            "UPDATE pattern_applies SET origin='curated' WHERE pattern_id=? AND target='kobo'",
            (pid,),
        )

    a, pid = _diverge_then_sync(tmp_path, excl, cur, first)
    q = "SELECT origin FROM pattern_applies WHERE pattern_id=? AND target='kobo'"
    assert _one(a, q, (pid,)) == "excluded"


@pytest.mark.parametrize("first", ["a", "b"])
def test_resolved_relation_beats_unresolved(tmp_path, home, first):
    def resolve(db, pid):
        _set(
            db,
            "UPDATE pattern_relations SET resolution_status='resolved' WHERE src_pattern_id=?",
            (pid,),
        )

    a, pid = _diverge_then_sync(tmp_path, lambda db, p: None, resolve, first)
    q = "SELECT resolution_status FROM pattern_relations WHERE src_pattern_id=?"
    assert _one(a, q, (pid,)) == "resolved"


@pytest.mark.parametrize("first", ["a", "b"])
def test_shipped_outcome_beats_filed(tmp_path, home, first):
    def ship(db, pid):
        # The note travels with the shipped row and fills nothing on the other side.
        _set(
            db,
            "UPDATE pattern_outcomes SET state='shipped', note='done' WHERE pattern_id=?",
            (pid,),
        )

    a, pid = _diverge_then_sync(tmp_path, ship, lambda db, p: None, first)
    assert _one(a, "SELECT state FROM pattern_outcomes WHERE pattern_id=?", (pid,)) == "shipped"


@pytest.mark.parametrize("first", ["a", "b"])
def test_later_survey_beats_earlier(tmp_path, home, first):
    inv = "(SELECT investigation_id FROM patterns WHERE id=?)"

    def resurvey(db, pid):
        # The later survey's verdict and skip_reason must arrive whole.
        _set(
            db,
            "UPDATE investigations SET surveyed_at='2026-12-01', verdict='skip-with-flag', "
            f"skip_reason='thin' WHERE id={inv}",
            (pid,),
        )

    a, pid = _diverge_then_sync(tmp_path, lambda db, p: None, resurvey, first)
    conn = plain_connect(a)
    try:
        got = conn.execute(
            f"SELECT surveyed_at, verdict FROM investigations WHERE id={inv}", (pid,)
        )
        assert tuple(got.fetchone()) == ("2026-12-01", "skip-with-flag")
    finally:
        conn.close()


@pytest.mark.parametrize("first", ["a", "b"])
def test_supersession_and_topic_converge_in_either_order(tmp_path, home, first):
    def sup(db, pid):
        new = _mk(db, "Rule Successor")
        supersede(db, old_id=pid, new_id=new, absorbed="all")

    def topic(db, pid):
        tag_pattern(db, pid, topic="policy-enforcement")

    a, pid = _diverge_then_sync(tmp_path, sup, topic, first)
    p = get_pattern(a, pid)
    assert (p["status"], p["absorbed"]) == ("superseded", "all")


# --- the merged row is a fixed point (Prudence, PR 1440 round 4) ---


@pytest.mark.parametrize("first", ["a", "b"])
def test_two_columns_edited_in_two_homes_converge_in_either_order(tmp_path, home, first):
    # Home A sets lens_kind and topic zz; home B sets topic aa. With null sorting above
    # strings, B's merged row lost the tie when it came back to A, and a, b, a ended
    # with the homes disagreeing.
    def a_edit(db, pid):
        _set(db, "UPDATE patterns SET lens_kind='code', topic='zz' WHERE id=?", (pid,))

    def b_edit(db, pid):
        _set(db, "UPDATE patterns SET topic='aa' WHERE id=?", (pid,))

    _diverge_then_sync(tmp_path, a_edit, b_edit, first)


def test_merge_is_order_free_and_a_fixed_point():
    """Every pair of rows over a small domain: _merge(a, b) == _merge(b, a), and merging
    the result with either input again changes nothing."""
    import itertools

    from techne.core.pattern_share import _merge

    values = [None, "aa", "zz"]
    statuses = [None, "active", "superseded", "retired", "zz"]  # rank 0, 0, 1, 1, unknown
    rows = [
        {"id": "p", "status": s, "lens_kind": k, "topic": t, "absorbed": a}
        for s, k, t, a in itertools.product(statuses, values, values, values)
    ]
    for a, b in itertools.product(rows, repeat=2):
        m = _merge("patterns", a, b)
        assert m == _merge("patterns", b, a), (a, b)
        assert _merge("patterns", m, a) == m and _merge("patterns", m, b) == m, (a, b)


@pytest.mark.parametrize(
    "text, match",
    [
        ("{not json", "not valid JSON"),
        ("[1, 2]", "one JSON object"),
        ('{"name": "x"}', "key columns"),
    ],
)
def test_a_malformed_file_names_itself_and_rolls_back(full, tmp_path, text, match):
    out = tmp_path / "share"
    export_dir(full, out)
    victim = sorted((out / "patterns").glob("*.json"))[-1]
    victim.write_text(text)
    fresh = _db(tmp_path / "b.db")
    with pytest.raises(ShareFormatError, match=match) as e:
        import_dir(fresh, out)
    assert victim.name in str(e.value)
    assert all(not v for v in _rows(fresh).values())


@pytest.mark.parametrize(
    "table, ahead, behind, col",
    [
        # In each pair the row that has moved less is larger column by column (it has a
        # value where the other has NULL, in an earlier column), so only the rank can
        # make the right one win.
        (
            "patterns",
            {"id": "p", "status": "retired", "absorbed": None},
            {"id": "p", "status": "active", "absorbed": "zz"},
            "status",
        ),
        (
            "patterns",
            {"id": "p", "status": "superseded", "absorbed": None},
            {"id": "p", "status": "active", "absorbed": "zz"},
            "status",
        ),
        (
            "pattern_relations",
            {
                "src_pattern_id": "p",
                "dst_name": "n",
                "kind": "related",
                "dst_pattern_id": None,
                "resolution_status": "resolved",
            },
            {
                "src_pattern_id": "p",
                "dst_name": "n",
                "kind": "related",
                "dst_pattern_id": "zz",
                "resolution_status": "unresolved",
            },
            "resolution_status",
        ),
        (
            "pattern_outcomes",
            {"pattern_id": "p", "ref": "r", "note": None, "state": "shipped"},
            {"pattern_id": "p", "ref": "r", "note": "zz", "state": "filed"},
            "state",
        ),
        (
            "pattern_outcomes",
            {"pattern_id": "p", "ref": "r", "note": None, "state": "rejected"},
            {"pattern_id": "p", "ref": "r", "note": "zz", "state": "filed"},
            "state",
        ),
        (
            "investigations",
            {"id": "i", "summary": None, "surveyed_at": "2026-12-01"},
            {"id": "i", "summary": "zz", "surveyed_at": "2026-06-01"},
            "surveyed_at",
        ),
    ],
)
def test_each_rank_beats_the_column_tie_break(table, ahead, behind, col):
    from techne.core.pattern_share import _merge

    for a, b in ((ahead, behind), (behind, ahead)):
        m = _merge(table, a, b)
        assert m[col] == ahead[col], (a, b, m)


@pytest.mark.parametrize(
    "text, match",
    [
        ("{not json", "not valid JSON"),
        ("[1]", "expected a JSON object"),
        ('{"format": "something-else", "version": 1}', "expected 'techne-architect-share'"),
        ('{"format": "techne-architect-share", "version": "two"}', "not a number"),
    ],
)
def test_a_bad_format_file_is_refused_by_name(full, tmp_path, text, match):
    out = tmp_path / "share"
    export_dir(full, out)
    (out / "FORMAT.json").write_text(text)
    fresh = _db(tmp_path / "b.db")
    with pytest.raises(ShareFormatError, match=match) as e:
        import_dir(fresh, out)
    assert "FORMAT.json" in str(e.value)
    assert all(not v for v in _rows(fresh).values())
