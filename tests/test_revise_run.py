"""The nightly `revise` run, end to end with stand-in models."""

from __future__ import annotations

import json
import re

import pytest
from click.testing import CliRunner

from techne.cli import custodian_revise
from techne.config import Config
from techne.core import revise_run
from techne.core.database import connect, init_db
from techne.core.extension_state import get_state, set_state
from techne.core.knowledge import store
from techne.core.reflect import promote_candidate
from techne.core.revise_run import run_revise


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(revise_run, "_PAUSE", 0)
    c = Config(db_path=tmp_path / "t.db", data_dir=tmp_path)
    init_db(c.db_path).close()
    return c


@pytest.fixture
def pair(cfg):
    old = store(cfg.db_path, "widgetd listens on port 9410 behind the proxy", type="procedure")
    new = store(cfg.db_path, "widgetd moved to port 9500 today", type="fact")
    return old, new


def screen_flagging(*olds, kind="standing", only_from=None):
    """Flags `olds` where they are offered (`only_from`: {old: the one new fact that flags
    it}), and asks for no lookups."""

    def screen(prompt):
        if prompt.startswith("Some stored facts"):
            return "[]"
        offered = {int(i) for i in re.findall(r'<older_fact id="(\d+)"', prompt)}
        new = int(re.search(r'<new_fact id="(\d+)"', prompt)[1])
        hits = [o for o in olds if o in offered and (only_from or {}).get(o, new) == new]
        return json.dumps(
            [{"id": o, "kind": kind, "outdated": "port 9410", "why": "moved"} for o in hits]
        )

    return screen


def judge_saying(verdict, **more):
    def judge(prompt):
        olds = re.findall(r'<older_fact id="(\d+)"', prompt)
        return json.dumps([{"id": int(o), "verdict": verdict, "why": "w", **more} for o in olds])

    return judge


def boom(prompt):
    raise RuntimeError("no budget left")


def candidates(cfg):
    conn = connect(cfg.db_path)
    try:
        return [
            dict(r)
            for r in conn.execute("SELECT * FROM knowledge_candidates WHERE origin='revise'")
        ]
    finally:
        conn.close()


def state(cfg):
    conn = connect(cfg.db_path)
    try:
        return get_state(conn, revise_run.STATE)
    finally:
        conn.close()


def test_off_until_both_models_are_set(cfg, pair):
    cfg.revise.screen_model = "m"
    assert run_revise(cfg) == {"bound": False, "error": "", "note": ""}
    assert state(cfg) is None


def test_a_correction_waits_for_review_and_keeps_the_old_text(cfg, pair):
    old, _ = pair
    judge = judge_saying("outdated", correction="widgetd listens on 9500.")
    r = run_revise(cfg, screen=screen_flagging(old), judge=judge)
    assert not r["error"] and [v["id"] for v in r["outdated"]] == [old]
    (c,) = candidates(cfg)
    assert (c["action"], c["status"], json.loads(c["target_ids"])) == (
        "supersede",
        "pending",
        [old],
    )
    conn = connect(cfg.db_path)
    assert (
        conn.execute("SELECT superseded_by FROM knowledge WHERE id=?", (old,)).fetchone()[0] is None
    )
    conn.close()

    # The proposal is one the ordinary review can apply.
    new_id = promote_candidate(cfg.db_path, c["id"])
    conn = connect(cfg.db_path)
    text = conn.execute("SELECT content FROM knowledge WHERE id=?", (new_id,)).fetchone()[0]
    conn.close()
    assert "listens on 9500" in text and "port 9410 behind the proxy" in text


def test_a_full_replacement_links_to_the_fact_that_exists(cfg, pair):
    old, new = pair
    run_revise(cfg, screen=screen_flagging(old), judge=judge_saying("outdated", replaced_by=new))
    (c,) = candidates(cfg)
    assert (c["action"], json.loads(c["target_ids"])) == ("retire", [old, new])
    assert promote_candidate(cfg.db_path, c["id"]) == new


def test_a_question_reaches_the_note_and_stays_open(cfg, pair):
    old, _ = pair
    judge = judge_saying("ask", correction="Which port holds?")
    r = run_revise(cfg, screen=screen_flagging(old), judge=judge)
    assert "## Needs you (1)" in open(r["note"]).read() and not candidates(cfg)
    r = run_revise(cfg, screen=boom, judge=boom)
    assert len(r["asks"]) == 1 and r["new_asks"] == 0


def test_logs_of_finished_work_are_counted_but_not_judged(cfg, pair):
    r = run_revise(cfg, screen=screen_flagging(pair[0], kind="record"), judge=boom)
    assert (r["flagged"], r["records"], r["calls"]["judge"], r["failed"]) == (1, 1, 0, 0)


def test_a_second_run_reads_only_what_is_new(cfg, pair):
    run_revise(cfg, screen=screen_flagging(), judge=boom)
    r = run_revise(cfg, screen=boom, judge=boom)
    assert r["calls"]["screen"] == 0 and not r["error"]


def test_a_dead_endpoint_stops_the_run_and_loses_nothing(cfg, pair):
    old, new = pair
    more = [store(cfg.db_path, f"widgetd port note number {n}", type="fact") for n in range(6)]
    r = run_revise(cfg, screen=boom, judge=boom)
    assert r["calls"]["screen"] == 3 and "no budget left" in r["error"]
    assert "did not finish" in open(r["note"]).read()
    screen = screen_flagging(old, only_from={old: new})
    r = run_revise(cfg, screen=screen, judge=judge_saying("holds"))
    # `old` had nothing older to be read against, so the first run had already finished it.
    assert r["screened"] == 1 + len(more) and [v["id"] for v in r["holds"]] == [old]


@pytest.mark.parametrize("dead", ["screen", "judge"])
def test_one_fact_and_a_dead_model_is_a_failed_run(cfg, pair, monkeypatch, dead):
    """Two failed calls are too few to stop the run, and must still reach the exit status."""
    old, new = pair
    screen = boom if dead == "screen" else screen_flagging(old)
    monkeypatch.setattr(cfg.revise, "screen_model", "s")
    monkeypatch.setattr(cfg.revise, "judge_model", "j")
    monkeypatch.setattr(revise_run, "_generate_fn", lambda c, m: screen if m == "s" else boom)
    result = CliRunner().invoke(custodian_revise, [], obj={"config": cfg})
    assert result.exit_code == 1, result.output
    assert f"No {dead} call got a usable answer" in result.output
    assert _doctor(cfg) == "broken"


def test_an_unreadable_reply_is_retried_then_dropped_out_loud(cfg, pair):
    for night in range(3):
        r = run_revise(cfg, screen=lambda p: "I'm not sure.", judge=boom)
        assert r["failed"] and r["dropped"] == (0 if night < 2 else 1)
    assert "Given up on" in open(r["note"]).read()
    assert not state(cfg)["retry"]


def _three_moves(cfg):
    """{old: new} for three unrelated services; the first old fact is a decision."""
    words = ("alpha", "bravo", "carrot")
    types = ("decision", "fact", "fact")
    olds = [
        store(cfg.db_path, f"{w}svc uses {w}port", type=t)
        for w, t in zip(words, types, strict=True)
    ]
    return {o: store(cfg.db_path, f"{w}svc left {w}port") for o, w in zip(olds, words, strict=True)}


def test_the_judging_limit_carries_the_rest_over(cfg):
    moves = _three_moves(cfg)
    cfg.revise.max_judged = 2
    screen = screen_flagging(*moves, only_from=moves)
    first, second, third = moves
    r = run_revise(cfg, screen=screen, judge=judge_saying("holds"))
    # The decision goes first although it is the oldest, then the newest.
    assert [v["id"] for v in r["holds"]] == [first, third] and r["waiting"] == 1
    r = run_revise(cfg, screen=screen, judge=judge_saying("holds"))
    assert [v["id"] for v in r["holds"]] == [second] and r["waiting"] == 0


def test_what_was_judged_before_a_stop_is_still_reported(cfg):
    moves = _three_moves(cfg)
    calls = []

    def judge(prompt):
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("down")
        return judge_saying("outdated", correction="It left.")(prompt)

    r = run_revise(cfg, screen=screen_flagging(*moves, only_from=moves), judge=judge)
    assert r["error"] and len(r["outdated"]) == len(candidates(cfg)) == 1
    assert r["waiting"] == 2


def test_the_same_fact_is_not_proposed_twice(cfg, pair):
    old, _ = pair
    judge = judge_saying("outdated", correction="It moved.")
    run_revise(cfg, screen=screen_flagging(old), judge=judge)
    store(cfg.db_path, "widgetd port changed again behind the proxy", type="fact")
    run_revise(cfg, screen=screen_flagging(old), judge=judge)
    assert len(candidates(cfg)) == 1


def test_the_first_run_skips_what_is_older_than_a_day(cfg, pair):
    conn = connect(cfg.db_path)
    conn.execute("UPDATE knowledge SET created_at = datetime('now', '-3 days')")
    conn.commit()
    conn.close()
    assert run_revise(cfg, screen=boom, judge=boom)["calls"]["screen"] == 0


def test_the_note_is_private_and_kept_when_run_twice(cfg, pair):
    a = run_revise(cfg, screen=screen_flagging(), judge=boom)["note"]
    run_revise(cfg, screen=screen_flagging(), judge=boom)
    import os

    assert os.stat(a).st_mode & 0o077 == 0
    assert open(a).read().count("# Memory check,") == 2


def _doctor(cfg):
    from techne.core.checks import check_model_bound_rails

    (r,) = [c for c in check_model_bound_rails(cfg) if c.name == "rail:revise:bound"]
    return r.verdict.value


def test_doctor_reads_the_last_run_and_notices_a_schedule_that_stopped(cfg, pair):
    assert _doctor(cfg) == "dormant"
    cfg.revise.screen_model = cfg.revise.judge_model = "m"
    run_revise(cfg, screen=screen_flagging(), judge=boom)
    assert _doctor(cfg) == "live"
    conn = connect(cfg.db_path)
    key = "rail:revise:last_run"
    set_state(conn, key, {**get_state(conn, key), "ts": "2026-01-02T03:04:05+00:00"})
    conn.close()
    assert _doctor(cfg) == "stale"
    cfg.revise.judge_model = ""
    assert _doctor(cfg) == "dormant"


def test_doctor_reports_a_failed_run(cfg, pair):
    cfg.revise.screen_model = cfg.revise.judge_model = "m"
    run_revise(cfg, screen=boom, judge=boom)
    assert _doctor(cfg) == "broken"


@pytest.mark.parametrize(
    "block",
    [{"max_judged": 0}, {"timeout_seconds": 0}, {"repos": ["a"]}, {"folders": "~"}, {"host": {}}],
)
def test_a_setting_that_would_quietly_do_nothing_is_refused(block):
    with pytest.raises(ValueError, match="revise"):
        Config._from_dict({"revise": block})


def test_settings_survive_a_save(tmp_path):
    from dataclasses import asdict

    block = {"judge_model": "openai/x", "repos": {"a/b": "~/b"}, "folders": ["~/n"]}
    c = Config._from_dict({"revise": block})
    path = tmp_path / "config.yaml"
    c.save(path)
    assert asdict(Config.load(path).revise) == asdict(c.revise)
