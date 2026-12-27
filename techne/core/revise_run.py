"""The nightly `revise` job: find facts that newer ones have overtaken, check, and report.

    new rows since the last run -> revise_pairs -> screen (cheap model)
      -> waiting list -> plan (cheap model) -> revise_checks -> judge (better model)
      -> knowledge_candidates + a Markdown note

NOTHING IS APPLIED. A verdict becomes a pending candidate, promoted by a person or an agent
through the same review as every other candidate.

It is not one of `custodian.RAILS`: those are one prompt and one ingest per item, and this
needs two models with lookups between them. It shares their marker, so `techne doctor`
reads it the same way.

NOTHING IS DROPPED SILENTLY. What a run doesn't reach (a failed call, the nightly limit) stays
in the saved state for the next one, and the note says how much is waiting.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from techne.core.cards import CARD_TYPE
from techne.core.custodian import record_rail_marker
from techne.core.database import connect
from techne.core.extension_state import get_state, set_state
from techne.core.knowledge import LESSON_TYPES_SQL
from techne.core.redaction import redact_credentials
from techne.core.revise import (
    VERDICTS,
    judge_prompt,
    parse_judge,
    parse_plan,
    parse_screen,
    plan_prompt,
    screen_prompt,
)
from techne.core.revise_checks import Allowed, refresh_repos, run_check
from techne.core.revise_pairs import pairs_for

log = logging.getLogger(__name__)

RAIL = "revise"
STATE = "revise:state"
#: Replies include the model's own thinking on some models. The rails' 4,096 cut off about
#: one screening reply in five when measured.
_MAX_TOKENS = 12_000
#: Calls in a row that may fail before the run stops: the endpoint is down or out of budget.
_GIVE_UP_AFTER = 3
#: Seconds to wait after a failed call, for a rate limit to pass.
_PAUSE = 5
#: Nights a row or a pair is retried before it is dropped and counted.
_MAX_TRIES = 3
#: Later facts shown to the judge for each older one.
_LATER_PER_FACT = 3
#: How long an unanswered question stays in the note.
_ASK_DAYS = 14


class _Stopped(Exception):
    """Too many calls failed in a row."""


class _Caller:
    """Calls a model, counts what happened, and stops a run that is getting nowhere."""

    def __init__(self) -> None:
        self.calls = {"screen": 0, "plan": 0, "judge": 0}
        self.answered = dict.fromkeys(self.calls, 0)
        self.failed = 0
        self.first_error = ""
        # Per step: the two models can fail separately.
        self._in_a_row = dict.fromkeys(self.calls, 0)

    def ask(self, step: str, generate, prompt: str, parse):
        """The parsed reply, or None when the call failed or the reply was unreadable twice."""
        for _ in range(2):
            self.calls[step] += 1
            try:
                parsed = parse(generate(prompt))
            except Exception as e:  # noqa: BLE001 - any provider error; counted and reported
                log.warning("revise: %s call failed: %s", step, type(e).__name__)
                self._note(f"{step}: {type(e).__name__}: {str(e)[:200]}")
                self._in_a_row[step] += 1
                if self._in_a_row[step] >= _GIVE_UP_AFTER:
                    self.failed += 1
                    raise _Stopped from e
                time.sleep(_PAUSE)
                continue
            self._in_a_row[step] = 0
            if parsed is not None:
                self.answered[step] += 1
                return parsed
            self._note(f"{step}: unreadable reply")
        self.failed += 1
        return None

    def dead_step(self) -> str:
        """The reading or judging step that was tried and never answered, if there is one."""
        steps = ("screen", "judge")
        return next((s for s in steps if self.calls[s] and not self.answered[s]), "")

    def _note(self, error: str) -> None:
        self.first_error = self.first_error or redact_credentials(error)


def _generate_fn(config, model: str):
    from techne.core.thread_orchestrator import _make_generate_fn

    # A scoped copy, so no other caller inherits the model or the limits.
    scoped = copy.copy(config)
    scoped.model = model
    scoped.llm_timeout = config.revise.timeout_seconds
    scoped.llm_max_tokens = _MAX_TOKENS
    return _make_generate_fn(scoped)


_LIVE = (
    "superseded_by IS NULL AND status != 'archived' "
    f"AND type NOT IN {LESSON_TYPES_SQL} AND type != '{CARD_TYPE}'"
)


def _load_state(conn) -> dict:
    saved = get_state(conn, STATE) or {}
    seen = saved.get("seen_through")
    if seen is None:
        # First run: the last day only. The whole store at once would be a very large bill.
        since = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
        row = conn.execute("SELECT MAX(id) FROM knowledge WHERE created_at < ?", (since,))
        seen = row.fetchone()[0] or 0
    return {
        "seen_through": seen,
        "retry": saved.get("retry", {}),  # {new id: failed tries}
        "waiting": saved.get("waiting", []),  # flagged pairs not judged yet
        "asks": saved.get("asks", []),  # questions for the owner
    }


def _rows(conn, ids) -> dict[int, dict]:
    ids = list(ids)
    marks = ",".join("?" * len(ids))
    return {
        r["id"]: dict(r)
        for r in conn.execute(
            "SELECT id, type, content, tags, event_at, created_at FROM knowledge "
            f"WHERE id IN ({marks}) AND {_LIVE}",
            ids,
        )
    }


def _pending(conn) -> set[int]:
    """Older rows that already have a proposal from this job waiting for review."""
    return {
        json.loads(r["target_ids"])[0]
        for r in conn.execute(
            "SELECT target_ids FROM knowledge_candidates WHERE origin = ? AND status = 'pending'",
            (RAIL,),
        )
    }


def _new_ids(conn, state: dict, limit: int) -> tuple[list[int], int]:
    """Ids to screen now, retries first, and how many more are waiting behind the limit."""
    retry = list(_rows(conn, [int(i) for i in state["retry"]]))
    # One replaced or archived since has nothing left to compare.
    state["retry"] = {str(i): state["retry"][str(i)] for i in retry}
    fresh = [
        r["id"]
        for r in conn.execute(
            f"SELECT id FROM knowledge WHERE id > ? AND {_LIVE} ORDER BY id",
            (state["seen_through"],),
        )
    ]
    room = max(0, limit - len(retry))
    return retry[:limit] + fresh[:room], len(fresh) - len(fresh[:room])


def _weight(row: dict) -> int:
    """What gets judged first: rows people act on, then rows shared with others."""
    tags = {t.strip() for t in (row["tags"] or "").split(",")}
    return 2 * (row["type"] in ("decision", "procedure")) + ("team" in tags)


def _later_facts(conn, new: dict, older: list[dict], flags: list[dict]) -> list[dict]:
    """Live facts on the same subject written after an older one, besides the new fact."""
    from techne.core.search import search_knowledge_conn

    shown = {new["id"], *(r["id"] for r in older)}
    picked: list[int] = []
    for flag in flags:
        hits = search_knowledge_conn(conn, flag["outdated"] or flag["why"], 25)
        ids = [h["id"] for h in hits if h["id"] > flag["id"] and h["id"] not in shown]
        live = _rows(conn, ids)
        for i in [i for i in ids if i in live][:_LATER_PER_FACT]:
            shown.add(i)
            picked.append(i)
    rows = _rows(conn, picked)
    return [rows[i] for i in picked]


def _propose(conn, old: dict, verdict: dict, model: str) -> None:
    from techne.core.conflict import _insert_candidate
    from techne.core.sleepdream import _cluster_hash

    by = verdict["replaced_by"]
    if by is not None:
        action, targets, content = (
            "retire",
            [old["id"], by],
            verdict["correction"] or old["content"],
        )
    else:
        # The old text is kept whole under the correction, so nothing true is lost and no
        # model rewrites it.
        today = datetime.now().strftime("%Y-%m-%d")
        action, targets = "supersede", [old["id"]]
        content = f"CORRECTED {today}: {verdict['correction']}\n\nEARLIER TEXT: {old['content']}"
    checked = "; ".join(verdict["proof"]) or "no source, only later facts"
    _insert_candidate(
        conn,
        action=action,
        content=content,
        ktype=old["type"],
        confidence="medium",
        target_ids=targets,
        check_hash=_cluster_hash(targets),
        status="pending",
        decided_by=None,
        decision_reason=f"{verdict['why']} [checked: {checked}]",
        raw=None,
        model_used=model,
        origin=RAIL,
        tags=old["tags"] or "",
    )


def _screen_all(conn, state, ids, caller, screen, out: dict) -> None:
    """Screen each new row and put what it flags on the waiting list. Fills in `out` as it
    goes, so a run that stops part-way still reports what it did."""
    if not ids:
        return
    pairs, out["vectors"] = pairs_for(conn, ids)
    news = _rows(conn, ids)
    waiting = {(w["new"], w["old"]) for w in state["waiting"]}
    # Every row starts on the retry list and leaves it once it has been read, so a run that
    # stops part-way loses none.
    for i in ids:
        state["retry"].setdefault(str(i), 0)
    state["seen_through"] = max(state["seen_through"], *ids)
    set_state(conn, STATE, state)
    for i in ids:
        older = pairs.get(i) or []
        flags = []
        if older:
            offered = {r["id"] for r in older}
            flags = caller.ask(
                "screen", screen, screen_prompt(news[i], older), lambda r: parse_screen(r, offered)
            )
        if flags is None:
            state["retry"][str(i)] += 1
            if state["retry"][str(i)] >= _MAX_TRIES:
                del state["retry"][str(i)]
                out["dropped"] += 1
        else:
            del state["retry"][str(i)]
            out["screened"] += 1
            out["flagged"] += len(flags)
            out["records"] += sum(f["kind"] == "record" for f in flags)
            state["waiting"] += [
                {"new": i, "old": f["id"], "outdated": f["outdated"], "why": f["why"], "tries": 0}
                for f in flags
                if f["kind"] == "standing" and (i, f["id"]) not in waiting
            ]
        set_state(conn, STATE, state)


def _judge_all(conn, config, state, caller, screen, judge, allowed, out: dict) -> None:
    """Check and judge the waiting pairs, most useful first, up to the nightly limit."""
    settled = _pending(conn) | {a["old"] for a in state["asks"]}
    live = _rows(conn, {w[k] for w in state["waiting"] for k in ("new", "old")})
    state["waiting"] = [
        w
        for w in state["waiting"]
        if w["new"] in live and w["old"] in live and w["old"] not in settled
    ]
    groups: dict[int, list[dict]] = {}
    for w in state["waiting"]:
        groups.setdefault(w["new"], []).append(w)
    order = sorted(groups, key=lambda n: (-max(_weight(live[w["old"]]) for w in groups[n]), -n))
    for new_id in order[: config.revise.max_judged]:
        # An earlier group tonight may have settled some of these.
        group = [w for w in groups[new_id] if w["old"] not in settled]
        verdicts: list[dict] | None = []
        if group:
            new, older = live[new_id], [live[w["old"]] for w in group]
            flags = [{"id": w["old"], "outdated": w["outdated"], "why": w["why"]} for w in group]
            plan = caller.ask("plan", screen, plan_prompt(new, older, flags, allowed), parse_plan)
            evidence = [run_check(c, allowed) for c in plan or []]
            out["lookups"] += sum(e.ok for e in evidence)
            later = _later_facts(conn, new, older, flags)
            known = {new_id, *(r["id"] for r in older), *(r["id"] for r in later)}
            verdicts = caller.ask(
                "judge",
                judge,
                judge_prompt(new, older, flags, later, evidence),
                lambda r: parse_judge(r, {w["old"] for w in group}, known, evidence),
            )
        if verdicts is None:
            for w in group:
                w["tries"] += 1
            spent = [w for w in group if w["tries"] >= _MAX_TRIES]
            out["dropped"] += len(spent)
            state["waiting"] = [w for w in state["waiting"] if w not in spent]
        else:
            for v in verdicts:
                if v["verdict"] == "outdated":
                    _propose(conn, live[v["id"]], v, config.revise.judge_model)
                    settled.add(v["id"])
                elif v["verdict"] == "ask":
                    today = datetime.now().strftime("%Y-%m-%d")
                    state["asks"].append(
                        {"old": v["id"], "new": new_id, "question": v["correction"], "since": today}
                    )
                    settled.add(v["id"])
                out[v["verdict"]].append({**v, "new": new_id})
            state["waiting"] = [w for w in state["waiting"] if w["new"] != new_id]
        set_state(conn, STATE, state)


def _open_asks(conn, state: dict) -> None:
    """Forget questions that were answered (either fact replaced) or have aged out."""
    live = _rows(conn, {a[k] for a in state["asks"] for k in ("old", "new")})
    oldest = (datetime.now() - timedelta(days=_ASK_DAYS)).strftime("%Y-%m-%d")
    state["asks"] = [
        a for a in state["asks"] if a["old"] in live and a["new"] in live and a["since"] >= oldest
    ]


def _line(text: str, limit: int = 240) -> str:
    text = " ".join(redact_credentials(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def render_note(report: dict) -> str:
    """The morning note. What needs a person comes first."""
    r, day = report, datetime.now().strftime("%A %d %B %Y")
    lines = [f"# Memory check, {day}", ""]
    if r["error"]:
        lines += [f"**The run did not finish.** {_line(r['error'])}", ""]
    lines += [f"## Needs you ({len(r['asks'])})", ""]
    lines += [
        f"{n}. {_line(a['question'])} (knowledge {a['old']} and {a['new']}, since {a['since']})"
        for n, a in enumerate(r["asks"], 1)
    ] or ["Nothing."]
    for title, rows in (
        ("Ready to correct, checked at the source", [v for v in r["outdated"] if v["proof"]]),
        ("Ready to correct, from later facts only", [v for v in r["outdated"] if not v["proof"]]),
    ):
        lines += ["", f"## {title} ({len(rows)})", ""]
        for v in rows:
            gone = f"replaced by {v['replaced_by']}" if v["replaced_by"] else _line(v["correction"])
            lines.append(f"- knowledge {v['id']}: {gone}")
            if v["proof"]:
                lines.append(f"  - Source: {_line('; '.join(v['proof']))}")
    lines += ["", f"## Couldn't tell ({len(r['unsure'])})", ""]
    lines += [f"- knowledge {v['id']}: {_line(v['why'])}" for v in r["unsure"]] or ["None."]
    calls = r["calls"]
    lines += [
        "",
        "## The run",
        "",
        f"- New facts read: {r['screened']}. Still to read: {r['unread']}.",
        f"- Older facts flagged: {r['flagged']}, of which {r['records']} only log finished work.",
        f"- Judged and still right: {len(r['holds'])}. Waiting to be judged: {r['waiting']}.",
        f"- Source lookups that answered: {r['lookups']}.",
        f"- Model calls: {calls['screen']} screen, {calls['plan']} plan, {calls['judge']} judge; "
        f"{r['failed']} failed.",
    ]
    if r["dropped"]:
        lines.append(f"- Given up on after {_MAX_TRIES} tries: {r['dropped']}.")
    if r["stale_repos"]:
        lines.append(f"- Not brought up to date first: {', '.join(r['stale_repos'])}.")
    if not r["vectors"]:
        lines.append("- Vector search was off, so fewer older facts were found.")
    lines += ["", "Nothing was changed. Review with `techne reflect review`.", ""]
    return "\n".join(lines)


def _write_note(config, text: str) -> Path:
    folder = Path(config.data_dir) / "reports"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / f"memory-check-{datetime.now().strftime('%Y-%m-%d')}.md"
    # Fact text, so readable by the owner only. A second run the same day adds to the note.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as f:
        f.write(text if f.tell() == 0 else "\n---\n\n" + text)
    return path


def preview(config) -> dict:
    """What a run would read, without calling a model or saving anything."""
    conn = connect(config.db_path)
    try:
        state = _load_state(conn)
        ids, unread = _new_ids(conn, state, config.revise.max_new_facts)
        return {"new_facts": len(ids), "unread": unread, "waiting": len(state["waiting"])}
    finally:
        conn.close()


def run_revise(config, *, screen=None, judge=None) -> dict:
    """One night's run. Returns the report, with ``bound: False`` when no model is set."""
    from techne.core.sleepdream import _ensure_system_session

    cfg = config.revise
    if not (cfg.screen_model and cfg.judge_model) and not (screen and judge):
        return {"bound": False, "error": "", "note": ""}
    screen = screen or _generate_fn(config, cfg.screen_model)
    judge = judge or _generate_fn(config, cfg.judge_model)
    allowed = Allowed(cfg.repos, cfg.hosts, cfg.folders)
    caller = _Caller()
    screened = {"screened": 0, "flagged": 0, "records": 0, "dropped": 0, "vectors": True}
    judged: dict = {v: [] for v in VERDICTS} | {"dropped": 0, "lookups": 0}
    unread, stale, error = 0, [], ""
    _ensure_system_session(config.db_path)
    conn = connect(config.db_path)
    try:
        state = _load_state(conn)
        try:
            ids, unread = _new_ids(conn, state, cfg.max_new_facts)
            _screen_all(conn, state, ids, caller, screen, screened)
            if state["waiting"]:
                stale = refresh_repos(allowed)
            _judge_all(conn, config, state, caller, screen, judge, allowed, judged)
            # A quiet night has too few calls to reach the limit in `ask`.
            if step := caller.dead_step():
                error = f"No {step} call got a usable answer. {caller.first_error}"
        except _Stopped:
            error = f"Stopped after {_GIVE_UP_AFTER} failed calls in a row. {caller.first_error}"
        except Exception as e:  # noqa: BLE001 - unattended: record it, never vanish
            log.exception("revise: the run failed")
            error = f"{type(e).__name__}: {e}"
        _open_asks(conn, state)
        set_state(conn, STATE, state)
    finally:
        conn.close()
    report = {
        "bound": True,
        "error": redact_credentials(error),
        **{k: screened[k] for k in ("screened", "flagged", "records", "vectors")},
        **{k: judged[k] for k in ("outdated", "holds", "unsure", "lookups")},
        "asks": state["asks"],
        "new_asks": len(judged["ask"]),
        "dropped": screened["dropped"] + judged["dropped"],
        "unread": unread + len(state["retry"]),
        "waiting": len(state["waiting"]),
        "calls": caller.calls,
        "failed": caller.failed,
        "first_error": caller.first_error,
        "stale_repos": stale,
    }
    report["note"] = str(_write_note(config, render_note(report)))
    outcome = "error" if error else "partial" if caller.failed else "ok"
    detail = (
        f"read {report['screened']} new facts, proposed {len(report['outdated'])}, "
        f"{len(report['asks'])} need a person, {report['waiting']} waiting"
    )
    if error or caller.failed:
        detail += f"; {error or caller.first_error}"
    record_rail_marker(config, RAIL, outcome=outcome, detail=redact_credentials(detail))
    return report
