"""Share the architect corpus through a directory: one JSON file per row (issue #1366).

`export_patterns_md` writes the markdown that `ingest` reads, so it carries only what
that format has fields for (name, source, surveyed date, body, skip reasons). Ids,
topics, applies, relations, outcomes and every superseded or retired pattern are lost.
This module is the lossless form, meant for a git repo several operators share.

LAYOUT. Under the directory:

    FORMAT.json                  format name, format version, architect schema version
    investigations/<id>.json     one per investigations row
    patterns/<id>.json           one per patterns row, every column
    applies/<key>.json           pattern_applies
    relations/<key>.json         pattern_relations
    outcomes/<key>.json          pattern_outcomes

A file holds one row as JSON with sorted keys, so the same row always writes the same
bytes. Side tables have composite keys, so their file name is a hash of the key columns.
Files are never deleted by export: a row removed locally stays in the shared directory.

IMPORT is an id-keyed merge into the local store. It never deletes a row and never
recomputes an id. When a file and a local row share a key and differ, `_merge` picks a
winner with a rule that does not depend on which side is local, then fills the
winner's empty columns from the loser. Filling a NULL never lowers a row: a NULL rank
column takes the lowest rank, and the column-by-column tie-break puts NULL below any
value. So the merged row always compares at least as high as both of its inputs: merging it
with either input again gives it back unchanged. Both homes therefore reach the same
row whatever order they import in, in one round trip, which is what lets two stores
converge through one repo. The order is: pull, import, export, commit, push. It keeps
git conflict-free while each row changes in only one home between syncs; two homes
that both commit a change to the same row before either pushes get a git content
conflict on that row's file when the second one pulls. A new, empty shared repo starts with the same loop: importing a
directory that holds no architect data (see `is_empty_share`) imports nothing.

Status only moves forward: a superseded or retired pattern never becomes active again
through an import. So `unsupersede` in one home does not travel, and a home that still
has the superseded row will hand it back on the next sync; it sticks only once every
home has run it. Superseded and retired rank equal, so a pattern superseded in one home
and retired in another keeps the larger row's status with the other's fields filled
in (a retired row can carry a `superseded_by`; nothing acts on it).
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

from techne.core.stores import plain_connect

log = logging.getLogger(__name__)

FORMAT_NAME = "techne-architect-share"
FORMAT_VERSION = 1

# table -> (subdirectory, key columns). Order matters for import: a pattern references
# its investigation, and the side tables reference patterns.
TABLES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("investigations", "investigations", ("id",)),
    ("patterns", "patterns", ("id",)),
    ("pattern_applies", "applies", ("pattern_id", "target")),
    ("pattern_relations", "relations", ("src_pattern_id", "dst_name", "kind")),
    ("pattern_outcomes", "outcomes", ("pattern_id", "ref")),
)

# How far a row has moved; the further one wins a merge. Unknown values rank 0.
_RANKS: dict[str, tuple[str, dict[str, int]]] = {
    "patterns": ("status", {"active": 0, "superseded": 1, "retired": 1}),
    "pattern_applies": ("origin", {"body": 0, "curated": 1, "excluded": 2}),
    "pattern_relations": ("resolution_status", {"unresolved": 0, "resolved": 1}),
    "pattern_outcomes": ("state", {"filed": 0, "shipped": 1, "rejected": 1}),
}


class ShareFormatError(ValueError):
    """The directory has a format, or a column, this techne cannot read without loss."""


def _file_name(key_cols: tuple[str, ...], row: dict) -> str:
    if key_cols == ("id",):
        return f"{row['id']}.json"
    raw = "\x1f".join(str(row[c]) for c in key_cols)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16] + ".json"


def _columns(conn, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def _schema_version(conn) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _column_order(row: dict) -> tuple:
    # Column by column in name order, NULL below every value. Filling a NULL can then
    # only raise a row, never lower it, which is what makes a merged row a fixed point.
    # (Comparing canonical JSON instead put null above strings: PR 1440 round 4.)
    return tuple(
        (row[k] is not None, json.dumps(row[k], sort_keys=True, ensure_ascii=False))
        for k in sorted(row)
    )


def _sort_key(table: str, row: dict) -> tuple:
    col, ranks = _RANKS.get(table, ("", {}))
    rank = ranks.get(row.get(col) or "", 0) if col else 0
    if table == "investigations":
        return (row.get("surveyed_at") or "", _column_order(row))
    return (rank, _column_order(row))


def _merge(table: str, a: dict, b: dict) -> dict:
    """The row both homes agree on, whichever side is local.

    The winner is the row that has moved further (status, origin, resolution, state),
    or for an investigation the later `surveyed_at`; a tie goes to the row that is
    larger column by column in name order, with NULL lowest. The winner's empty columns
    are then filled from the other row, so a topic set in one home and a supersession
    made in the other both survive. The result compares at least as high as both
    inputs, so `_merge(t, _merge(t, a, b), a) == _merge(t, a, b)`, and the result does
    not depend on argument order.
    """
    win, lose = (a, b) if _sort_key(table, a) >= _sort_key(table, b) else (b, a)
    merged = dict(win)
    for k, v in lose.items():
        if merged.get(k) is None and v is not None:
            merged[k] = v
    return merged


def export_dir(db_path: Path, out_dir: Path) -> dict[str, int]:
    """Write every row of the five architect tables under `out_dir`. Returns files
    written (new or changed) per table; an unchanged file is not rewritten."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    conn = plain_connect(db_path)
    try:
        version = _schema_version(conn)
        written: dict[str, int] = {}
        for table, sub, key_cols in TABLES:
            d = out_dir / sub
            d.mkdir(exist_ok=True)
            n = 0
            for r in conn.execute(f"SELECT * FROM {table}"):
                row = dict(r)
                text = json.dumps(row, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
                p = d / _file_name(key_cols, row)
                if not p.exists() or p.read_text(encoding="utf-8") != text:
                    p.write_text(text, encoding="utf-8")
                    n += 1
            written[table] = n
            log.debug("architect share export: %s %d written", table, n)
    finally:
        conn.close()
    fmt = {"format": FORMAT_NAME, "version": FORMAT_VERSION, "schema_version": version}
    (out_dir / "FORMAT.json").write_text(
        json.dumps(fmt, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    return written


def is_empty_share(in_dir: Path) -> bool:
    """True for a directory that holds no architect data: no FORMAT.json and none of the
    per-table subdirectories or files an export writes. Dotfiles (.git) and unrelated
    files (a README) do not count. A table subdirectory counts even if empty, and a
    file with a table's name counts, so a half-written or foreign export is still
    refused by `_read_format` rather than read as a new repo."""
    in_dir = Path(in_dir)
    if not in_dir.is_dir() or (in_dir / "FORMAT.json").exists():
        return False
    return not any((in_dir / sub).exists() for _, sub, _ in TABLES)


def _read_format(in_dir: Path, local_version: int) -> None:
    p = in_dir / "FORMAT.json"
    if not p.is_file():
        raise ShareFormatError(f"{in_dir} has no FORMAT.json; not an architect share directory")
    try:
        fmt = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ShareFormatError(f"{p}: not valid JSON ({e})") from e
    if not isinstance(fmt, dict):
        raise ShareFormatError(f"{p}: expected a JSON object")
    try:
        version = int(fmt.get("version", 0))
    except (TypeError, ValueError) as e:
        raise ShareFormatError(f"{p}: version {fmt.get('version')!r} is not a number") from e
    if fmt.get("format") != FORMAT_NAME:
        raise ShareFormatError(f"{p}: format {fmt.get('format')!r}, expected {FORMAT_NAME!r}")
    if version > FORMAT_VERSION:
        raise ShareFormatError(
            f"{p}: format version {fmt.get('version')} is newer than this techne reads "
            f"({FORMAT_VERSION}); upgrade techne"
        )
    # `schema_version` is recorded for a reader, not checked: a store built by
    # SqliteStore.migrate, or retrofit-versioned, reads user_version 0 whatever its
    # shape. The real guard is per row: a column the local table lacks refuses the
    # import (see import_dir), which is the loss a newer exporter would cause.
    log.debug(
        "architect share: %s schema %s, local user_version %s",
        p,
        fmt.get("schema_version"),
        local_version,
    )


def import_dir(db_path: Path, in_dir: Path) -> dict[str, dict[str, int]]:
    """Merge a share directory into the local store by key. Never deletes, never
    recomputes an id. Returns inserted/updated/unchanged counts per table. One
    transaction: a bad file leaves the store as it was. A directory with no architect
    data at all (a freshly created shared repo) is an empty corpus: nothing is imported,
    so the first home's pull, import, export loop works."""
    in_dir = Path(in_dir)
    if is_empty_share(in_dir):
        log.debug("architect share import: %s holds no architect data; nothing to import", in_dir)
        return {t: {"inserted": 0, "updated": 0, "unchanged": 0} for t, _, _ in TABLES}
    conn = plain_connect(db_path)
    try:
        _read_format(in_dir, _schema_version(conn))
        counts: dict[str, dict[str, int]] = {}
        with conn:
            for table, sub, key_cols in TABLES:
                cols = _columns(conn, table)
                c = {"inserted": 0, "updated": 0, "unchanged": 0}
                d = in_dir / sub
                files = sorted(d.glob("*.json")) if d.is_dir() else []
                for f in files:
                    try:
                        row = json.loads(f.read_text(encoding="utf-8"))
                    except json.JSONDecodeError as e:
                        raise ShareFormatError(f"{f}: not valid JSON ({e})") from e
                    if not isinstance(row, dict):
                        raise ShareFormatError(f"{f}: expected one JSON object per file")
                    missing = [k for k in key_cols if row.get(k) is None]
                    if missing:
                        raise ShareFormatError(f"{f}: key columns {missing} are missing")
                    extra = set(row) - set(cols)
                    if extra:
                        raise ShareFormatError(
                            f"{f}: columns {sorted(extra)} are not in the local {table} table; "
                            "upgrade techne first, or they would be dropped"
                        )
                    where = " AND ".join(f"{k} = ?" for k in key_cols)
                    key = [row[k] for k in key_cols]
                    cur = conn.execute(f"SELECT * FROM {table} WHERE {where}", key).fetchone()
                    if cur is None:
                        names = list(row)
                        marks = ", ".join("?" for _ in names)
                        conn.execute(
                            f"INSERT INTO {table} ({', '.join(names)}) VALUES ({marks})",
                            [row[n] for n in names],
                        )
                        c["inserted"] += 1
                        continue
                    local = dict(cur)
                    # Compare on the file's columns only: a column the file lacks (an
                    # older exporter) keeps its local value.
                    local_view = {k: local[k] for k in row}
                    merged = _merge(table, local_view, row)
                    if merged == local_view:
                        c["unchanged"] += 1
                        continue
                    sets = [k for k in merged if k not in key_cols and merged[k] != local[k]]
                    conn.execute(
                        f"UPDATE {table} SET {', '.join(f'{k} = ?' for k in sets)} WHERE {where}",
                        [merged[k] for k in sets] + key,
                    )
                    c["updated"] += 1
                counts[table] = c
                log.debug("architect share import: %s %s", table, c)
    finally:
        conn.close()
    return counts
