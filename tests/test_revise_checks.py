"""The `revise` job's source checks: what they answer, and what they refuse to look at."""

from __future__ import annotations

import json
import subprocess

import pytest

from techne.core import revise_checks as rc
from techne.core.revise_checks import Allowed, run_check


def _git(cwd, *args):
    who = [
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "-c",
        "core.hooksPath=/dev/null",
    ]
    subprocess.run(["git", *who, *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def allowed(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "app.toml").write_text("# app\nport = 9500\nname = 'x'\n")
    (repo / ".env").write_text("port = 1\n")
    _git(repo, "add", "-A", "-f")
    _git(repo, "commit", "-qm", "one")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    # The working tree moves on; the checks must keep reading the main branch.
    (repo / "app.toml").write_text("port = 1234\n")
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "conf.yaml").write_text("write_to: candidates\n")
    (notes / "api-token.txt").write_text("hunter2\n")
    (tmp_path / "outside.txt").write_text("private\n")
    (notes / "link.txt").symlink_to(tmp_path / "outside.txt")
    return Allowed({"acme/app": str(repo)}, {"box": "me@box.invalid"}, [str(notes)])


def test_repo_text_reads_the_main_branch(allowed):
    e = run_check({"check": "repo_text", "repo": "acme/app", "text": "port = 9500"}, allowed)
    assert e.ok and "app.toml:2:port = 9500" in e.text
    e = run_check({"check": "repo_text", "repo": "acme/app", "text": "port = 1234"}, allowed)
    assert e.ok and e.text.startswith("Not found")


def test_repo_text_does_not_show_lines_from_secret_files(allowed):
    e = run_check({"check": "repo_text", "repo": "acme/app", "text": "port ="}, allowed)
    assert e.ok and ".env" not in e.text
    # Nor how many there are.
    assert int(e.text.split()[0]) == len(e.text.splitlines()) - 1


def test_repo_file_shows_the_lines_around_a_match(allowed):
    e = run_check(
        {"check": "repo_file", "repo": "acme/app", "path": "app.toml", "text": "port"}, allowed
    )
    assert e.ok and "2: port = 9500" in e.text
    e = run_check({"check": "repo_file", "repo": "acme/app", "path": "gone.toml"}, allowed)
    assert e.ok and "no such file" in e.text


@pytest.fixture
def secrets(tmp_path):
    """A repo whose secret files sit where a folder path, or an unusual name, could reach them."""
    repo = tmp_path / "secrets"
    unusual = ("caf\u00e9/site.key", "a:b/id_rsa", ".env\nx", ".env\norigin/main:x", "b.key\nx")
    for path in (".env", "deploy/.env.prod", "one/site.key", *unusual):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text("ADMIN = swordfish\n")
    (repo / "docs").mkdir()
    (repo / "docs/a.md").write_text("ADMIN is a role\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A", "-f")
    _git(repo, "commit", "-qm", "one")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return Allowed({"acme/app": str(repo)}, {}, [])


@pytest.mark.parametrize(
    "path",
    [
        ".",
        "./",
        "deploy",
        "deploy/",
        "deploy//",
        "./deploy/",
        "deploy/.",
        "one/",
        "caf\u00e9/",
        "docs/",
    ],
)
def test_repo_file_never_reads_a_folder(secrets, path):
    """`git ls-tree origin/main -- deploy/` lists the files inside, the secret one first."""
    e = run_check({"check": "repo_file", "repo": "acme/app", "path": path}, secrets)
    assert not e.ok and e.text.startswith("Refused") and "swordfish" not in e.text


def test_repo_file_reads_a_file_named_the_long_way(secrets):
    e = run_check({"check": "repo_file", "repo": "acme/app", "path": "./docs/a.md"}, secrets)
    assert e.ok and "ADMIN is a role" in e.text


@pytest.mark.parametrize("path", ["", ".", "deploy/", "caf\u00e9"])
def test_repo_text_filters_by_the_real_file_name(secrets, path):
    req = {"check": "repo_text", "repo": "acme/app", "text": "ADMIN", "path": path}
    e = run_check(req, secrets)
    assert e.ok and "swordfish" not in e.text
    assert ("docs/a.md:1:ADMIN is a role" in e.text) == (path in ("", "."))


@pytest.mark.parametrize(
    "req",
    [
        {"check": "shell", "text": "ls"},
        "not a dict",
        {"check": ["repo_text"]},
        {"check": "repo_text", "repo": "acme/other", "text": "x"},
        {"check": "repo_text", "repo": "acme/app"},
        {"check": "repo_file", "repo": "acme/app", "path": ".env"},
        {"check": "repo_file", "repo": "acme/app", "path": "../notes/conf.yaml"},
        {"check": "repo_file", "repo": "acme/app", "path": "--help"},
        {"check": "repo_text", "repo": "acme/app", "text": "x", "path": ":(top)app.toml"},
        {"check": "github", "repo": "acme/app", "number": "1/comments"},
        {"check": "container", "host": "elsewhere", "name": "web"},
        {"check": "container", "host": "box", "name": "web; reboot"},
        {"check": "container", "host": "box", "name": "-f"},
    ],
)
def test_refused_without_running_anything(allowed, req, monkeypatch):
    monkeypatch.setattr(rc, "_run", lambda *a, **k: pytest.fail(f"ran {a}"))
    e = run_check(req, allowed)
    assert not e.ok and e.text.startswith("Refused")


@pytest.mark.parametrize("name", ["api-token.txt", "link.txt", "../outside.txt"])
def test_local_files_outside_the_folders_or_secret_are_refused(allowed, name):
    e = run_check({"check": "file", "path": f"{allowed.folders[0]}/{name}"}, allowed)
    assert not e.ok and "hunter2" not in e.text and "private" not in e.text


def test_local_file(allowed):
    path = f"{allowed.folders[0]}/conf.yaml"
    e = run_check({"check": "file", "path": path, "text": "write_to"}, allowed)
    assert e.ok and "write_to: candidates" in e.text


def test_an_empty_list_switches_its_checks_off():
    none = Allowed({}, {}, [])
    assert not run_check({"check": "file", "path": "/etc/hosts"}, none).ok
    assert not run_check({"check": "container", "host": "box", "name": "web"}, none).ok


@pytest.mark.parametrize(
    ("reply", "says"),
    [
        ({"state": "open", "created_at": "2026-01-02T0", "title": "T"}, "open (2026-01-02): T"),
        (
            {"state": "closed", "title": "T", "pull_request": {"merged_at": "2026-02-03T0"}},
            "merged (2026-02-03): T",
        ),
    ],
)
def test_github_state(allowed, monkeypatch, reply, says):
    monkeypatch.setattr(rc, "_run", lambda argv, **k: json.dumps(reply))
    e = run_check({"check": "github", "repo": "acme/app", "number": 7}, allowed)
    assert e.ok and e.text == says


def test_container_asks_for_image_and_state_only(allowed, monkeypatch):
    seen = []

    def fake(argv, **k):
        seen.append(argv)
        return "abc123\n" if "ps" in argv[-1] else "/web|img:2|running|2026-01-02T03:04:05.6Z\n"

    monkeypatch.setattr(rc, "_run", fake)
    e = run_check({"check": "container", "host": "box", "name": "web"}, allowed)
    assert e.text == "image img:2, running, started 2026-01-02T03:04:05"
    assert all(argv[0] == "ssh" and argv[-2] == "me@box.invalid" for argv in seen)
    assert "Env" not in seen[1][-1]


def test_a_check_that_could_not_run_is_not_an_answer(allowed, monkeypatch):
    def slow(*a, **k):
        raise subprocess.TimeoutExpired("ssh", 25)

    monkeypatch.setattr(rc, "_run", slow)
    e = run_check({"check": "container", "host": "box", "name": "web"}, allowed)
    assert not e.ok and "Could not be checked" in e.text


def test_evidence_is_redacted(allowed):
    key = "sk-ant-" + "api03-" + "a1B2" * 20
    with open(f"{allowed.folders[0]}/conf.yaml", "a") as f:
        f.write(f"k: {key}\n")
    assert (
        key
        not in run_check({"check": "file", "path": f"{allowed.folders[0]}/conf.yaml"}, allowed).text
    )


def test_repos_that_cannot_be_fetched_are_named(allowed):
    assert rc.refresh_repos(allowed) == ["acme/app"]  # no remote to fetch from
