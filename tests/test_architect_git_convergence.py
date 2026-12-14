"""Two homes converge through a real bare git repo (issue #1366, acceptance 3).

Drives the documented loop for a shared repo, pull, import, export, commit, push,
with real git and the real `techne architect` commands, one TECHNE_HOME per home.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest
from click.testing import CliRunner

from techne.cli import main
from techne.config import Config
from techne.core.architect import ARCHITECT_SCHEMA
from techne.core.patterns import (
    add_apply,
    add_pattern,
    get_pattern,
    record_outcome,
    retire,
    supersede,
    tag_pattern,
    upsert_investigation,
)
from techne.core.stores import SqliteStore, plain_connect

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

TABLES = ("investigations", "patterns", "pattern_applies", "pattern_relations", "pattern_outcomes")


# The operator's own git config (signing, hooks) stays out of the test.
_GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


class GitConflict(AssertionError):
    """`git pull` stopped on a conflict: the failure the same-row xfail expects."""


def git(cwd, *args, check=True):
    r = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=_GIT_ENV,
    )
    if check and r.returncode:
        raise AssertionError(f"git {' '.join(args)} failed in {cwd}:\n{r.stdout}\n{r.stderr}")
    return r


class Home:
    """One operator: a TECHNE_HOME (its own architect.db) and a clone of the shared repo."""

    def __init__(self, root, bare):
        self.home = root / "home"
        self.home.mkdir(parents=True)
        (self.home / "config.yaml").write_text("architect:\n  pattern_targets: [techne]\n")
        self.clone = root / "clone"
        git(root, "clone", "-q", str(bare), str(self.clone))
        self.env = {"TECHNE_HOME": str(self.home)}
        self.db = self._db_path()

    def _db_path(self):
        """Where the CLI will put this home's architect.db (it migrates on first use)."""
        from techne.core.architect import architect_db

        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("TECHNE_HOME", str(self.home))
            db = architect_db(Config.load())
        SqliteStore("architect", db).migrate(ARCHITECT_SCHEMA)
        return db

    def run(self, *args):
        r = CliRunner(env=self.env).invoke(main, list(args))
        assert r.exit_code == 0, f"techne {' '.join(args)}: {r.output}"
        return r.output.strip()

    def rows(self):
        conn = plain_connect(self.db)
        try:
            return {
                t: sorted(
                    json.dumps(dict(r), sort_keys=True) for r in conn.execute(f"SELECT * FROM {t}")
                )
                for t in TABLES
            }
        finally:
            conn.close()

    def pattern(self, name):
        conn = plain_connect(self.db)
        try:
            return conn.execute("SELECT id FROM patterns WHERE name=?", (name,)).fetchone()[0]
        finally:
            conn.close()

    def add(self, name, topic="eval-harness"):
        url = f"https://github.com/x/{name.lower().replace(' ', '-')}"
        inv = upsert_investigation(
            self.db,
            url=url,
            surveyed_at="2026-06-26",
            verdict="patterns-only",
            surveyed_by=self.name,
        )
        pid, _ = add_pattern(
            self.db,
            investigation_id=inv,
            name=name,
            source_url=url,
            source_path="src/a.py:1-9",
            body="**Where to apply in techne**: the egress rail.",
        )
        tag_pattern(self.db, pid, topic=topic)
        return pid

    def pull(self):
        r = git(self.clone, "pull", "-q", "--no-rebase", "--no-edit", check=False)
        if r.returncode:
            raise GitConflict(f"{self.name}: git conflict on pull:\n{r.stdout}{r.stderr}")

    def prepare(self):
        """pull, import, export, commit. Returns True if this made a commit."""
        self.pull()
        self.merge_in()
        return self.commit()

    def merge_in(self):
        # The same two commands on every sync, the first included: on a new repo that
        # holds only a README, `import` imports nothing and exits 0.
        self.run("architect", "import", str(self.clone))
        self.run("architect", "export", "--dir", str(self.clone))

    def commit(self):
        if not git(self.clone, "status", "--porcelain").stdout.strip():
            return False
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-q", "-m", f"sync from {self.name}")
        return True

    def push(self):
        """Push; when rejected, pull again as an operator would, re-run import and export,
        commit what that changes, and push again."""
        for _ in range(4):
            if git(self.clone, "push", "-q", "origin", "HEAD", check=False).returncode == 0:
                return
            self.pull()
            self.merge_in()
            self.commit()
        raise AssertionError(f"{self.name}: push still rejected after 4 pulls")

    def sync(self):
        made = self.prepare()
        self.push()
        return made


@pytest.fixture()
def homes(tmp_path):
    bare = tmp_path / "shared.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    # Seed the repo so both clones have a branch to track.
    seed = tmp_path / "seed"
    git(tmp_path, "clone", "-q", str(bare), str(seed))
    git(seed, "checkout", "-q", "-b", "main")
    (seed / "README").write_text("shared architect corpus\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "seed")
    git(seed, "push", "-q", "origin", "main")
    a, b = Home(tmp_path / "a", bare), Home(tmp_path / "b", bare)
    a.name, b.name = "a", "b"
    return a, b


SAME_ROW = pytest.param(
    True,
    id="both-homes-change-the-same-row",
    marks=pytest.mark.xfail(
        strict=True,
        raises=GitConflict,
        reason="issue #1366: one file per row means two homes that change the same row in "
        "concurrent commits get a git content conflict on pull, which the issue's "
        "acceptance criteria rule out; the append-only marker files it proposed are not built",
    ),
)


@pytest.mark.parametrize("same_row", [False, SAME_ROW])
def test_two_homes_converge_through_a_bare_repo(homes, same_row):
    a, b = homes
    # A shared starting point: three patterns that both homes hold.
    for n in ("Alpha Gauge", "Beta Gauge", "Gamma Gauge"):
        a.add(n)
    a.sync()
    b.sync()
    assert a.rows() == b.rows()

    # Divergence. A adds a pattern and supersedes Alpha with it. B adds a pattern and
    # retires Beta, which A also holds. With same_row, B retires Alpha too, so both
    # homes change one row.
    new_a = a.add("Successor Gauge")
    supersede(a.db, old_id=a.pattern("Alpha Gauge"), new_id=new_a, absorbed="the whole rail")
    b.add("Other Gauge", topic="policy-enforcement")
    retire(b.db, pattern_id=b.pattern("Beta Gauge"), reason="standard idiom")
    if same_row:
        retire(b.db, pattern_id=b.pattern("Alpha Gauge"), reason="docs only")
    # The two side tables whose file names hash a composite key travel too: A files an
    # outcome on Gamma, B curates an applies row on it.
    record_outcome(a.db, pattern_id=a.pattern("Gamma Gauge"), ref="tenishai/techne#1")
    add_apply(b.db, pattern_id=b.pattern("Gamma Gauge"), target="techne", origin="curated")

    # Round one: both prepare a commit before either pushes, so B's push is rejected
    # and B has to pull a branch that changed the same row files.
    a.prepare()
    b.prepare()
    a.push()
    b.push()
    # Round two, in turn.
    a.sync()
    b.sync()

    assert a.run("architect", "snapshot") == b.run("architect", "snapshot")
    assert a.rows() == b.rows()
    assert len(a.rows()["patterns"]) == 5
    assert len(a.rows()["pattern_outcomes"]) == 1
    assert len(a.rows()["pattern_applies"]) >= 1
    alpha = get_pattern(b.db, a.pattern("Alpha Gauge"))
    assert alpha["status"] in ("superseded", "retired")
    if not same_row:
        assert (alpha["status"], alpha["superseded_by"]) == ("superseded", new_a)
    assert get_pattern(b.db, a.pattern("Beta Gauge"))["status"] == "retired"

    # A further round changes nothing: no commit from either home, same snapshot.
    snap = a.run("architect", "snapshot")
    head = git(a.clone, "ls-remote", "origin", "main").stdout
    assert a.sync() is False
    assert b.sync() is False
    assert git(a.clone, "ls-remote", "origin", "main").stdout == head
    assert a.run("architect", "snapshot") == b.run("architect", "snapshot") == snap
