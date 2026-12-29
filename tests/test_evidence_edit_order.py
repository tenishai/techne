"""Issue #1474: a green run vouches only for the files as they were when it ran."""

import itertools

import pytest

from techne.core.database import connect, init_db
from techne.core.evidence import check_claims, query_turn_evidence
from techne.hooks.post_tool_use import summarize

RUN = ("Bash", "Ran: pytest -q\nOutput: 12 passed in 0.50s")
LINT = ("Bash", "Ran: ruff check .\nOutput: All checks passed!")
MYPY = ("Bash", "Ran: mypy src\nOutput: Success: no issues found in 3 source files")


def edit(path):
    return ("Edit", f"Edited: {path}\nChange: a → b")


@pytest.fixture
def verdict(tmp_path):
    stores = itertools.count()

    def _verdict(claim, *rows):
        db = tmp_path / f"{next(stores)}.db"
        init_db(db)
        conn = connect(db)
        conn.execute("INSERT INTO sessions (id, project_path) VALUES ('s', '/p')")
        for tool, content in rows:
            # One timestamp for all: capture writes whole seconds, so the id must decide.
            conn.execute(
                "INSERT INTO observations (session_id, tool_name, content, tier, timestamp) "
                "VALUES ('s', ?, ?, 'hot', '2026-12-28 10:00:00')",
                (tool, content),
            )
        conn.commit()
        conn.close()
        return check_claims([{"type": claim}], query_turn_evidence(db, "s"))[0]

    return _verdict


def test_green_then_an_edit_is_unverifiable_and_names_the_file(verdict):
    v = verdict("tests_green", RUN, edit("/p/a.py"))
    assert v["status"] == "unverifiable"
    assert "/p/a.py" in v["detail"]


@pytest.mark.parametrize(
    "rows",
    [
        (edit("/p/a.py"), RUN),
        (RUN, edit("/p/README.md")),
        (RUN, edit("/p/a.py"), RUN),
    ],
    ids=["edit then green", "docs-only edit", "green, edit, green"],
)
def test_a_run_that_saw_the_code_still_backs_the_claim(verdict, rows):
    assert verdict("tests_green", *rows)["status"] == "backed"


def test_a_failed_run_stays_unbacked_whatever_was_edited_after(verdict):
    red = ("Bash", "Ran: pytest -q\nOutput: 1 failed, 11 passed in 0.50s")
    assert verdict("tests_green", red, edit("/p/a.py"))["status"] == "unbacked"


def test_every_check_has_to_have_seen_the_edit(verdict):
    assert verdict("checks_green", LINT, MYPY)["status"] == "backed"
    assert verdict("checks_green", LINT, MYPY, edit("/p/a.py"))["status"] == "unverifiable"
    # mypy ran again and ruff did not, so ruff's result is about the old code.
    v = verdict("checks_green", LINT, edit("/p/a.py"), MYPY)
    assert v["status"] == "unverifiable"
    assert v["detail"].startswith("ruff reported")


@pytest.mark.parametrize(
    ("tool", "tool_input", "named"),
    [
        ("NotebookEdit", {"notebook_path": "/p/é.ipynb", "new_source": "x"}, "/p/é.ipynb"),
        ("MultiEdit", {"file_path": "/p/a.py", "edits": []}, "/p/a.py"),
        ("NotebookEdit", {"new_source": "x" * 900, "notebook_path": "/p/n.ipynb"}, "NotebookEdit"),
        ("Write", {"file_path": "/p/requirements.txt", "content": "x"}, "/p/requirements.txt"),
    ],
    ids=["notebook", "multi-edit", "path cut off", "a .txt build input"],
)
def test_every_edit_tool_counts_as_the_hook_stores_it(verdict, tool, tool_input, named):
    v = verdict("tests_green", RUN, (tool, summarize(tool, tool_input, "ok")))
    assert v["status"] == "unverifiable"
    assert named in v["detail"]


def test_a_document_changed_with_another_edit_tool_does_not_count(verdict):
    row = ("MultiEdit", summarize("MultiEdit", {"file_path": "/p/README.md"}, "ok"))
    assert verdict("tests_green", RUN, row)["status"] == "backed"


def test_a_long_list_of_files_is_cut(verdict):
    v = verdict("tests_green", RUN, *(edit(f"/p/{n}.py") for n in range(8)))
    assert "and 3 more" in v["detail"]
