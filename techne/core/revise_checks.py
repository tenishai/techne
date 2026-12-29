"""Read-only source checks for the `revise` job.

A model asks for a check by filling in one of the shapes in `MENU`; this module runs it. The
model never supplies a command, a host address or a flag: repos, hosts and folders are looked
up by name in the operator's config, everything else is passed as a literal argument, and
nothing goes through a local shell. So the worst a hostile fact or issue can cause is a
pointless lookup.

Every check returns `Evidence`. ``ok=False`` means the question was NOT answered (refused,
unreachable, timed out). "The text is not there" is an answer, and is ``ok=True``.
"""

from __future__ import annotations

import json
import logging
import os
import posixpath
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

from techne.core.redaction import redact_credentials, safe_cut

log = logging.getLogger(__name__)

_TIMEOUT = 25
_MAX_CHARS = 1500
_MAX_FILE_BYTES = 2_000_000
#: Lines shown either side of a match in a file.
_AROUND = 2

#: What the model is told it may ask for.
MENU = """\
{"check": "repo_text", "repo": "<repo>", "text": "<exact text>", "path": "<optional path>"}
  does this exact text appear on the main branch, and where
{"check": "repo_file", "repo": "<repo>", "path": "<file>", "text": "<optional exact text>"}
  the lines around that text in one file on the main branch, or the top of the file
{"check": "github", "repo": "<repo>", "number": <issue or pull request number>}
  its title and whether it is open, closed or merged
{"check": "release", "repo": "<repo>"}
  the newest published release
{"check": "file", "path": "<absolute path or ~/path>", "text": "<optional exact text>"}
  the same as repo_file, for a file on this machine
{"check": "container", "host": "<host>", "name": "<container>"}
  the image it runs, whether it is up, and since when"""

#: Names that hold secrets, matched against every part of a path.
_SECRET_PART = re.compile(
    r"(^\.env)|(\.env$)|(^\.(ssh|gnupg|aws|netrc|pgpass|docker|kube|pypirc|npmrc)$)|(^id_[a-z0-9]+$)"
    r"|(\.(key|pem|p12|pfx|kdbx?|keyx|jks|asc|gpg)$)|(^auth\.json$)|(^login\.)"
    r"|(secret|credential|passw|token|keepass|webhook)",
    re.IGNORECASE,
)
_CONTAINER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_GITHUB_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")


class Refused(Exception):
    """The request is outside what the operator allowed, or isn't well formed."""


@dataclass(frozen=True)
class Evidence:
    ok: bool
    source: str
    text: str


@dataclass(frozen=True)
class Allowed:
    """The operator's lists. An empty one switches its checks off."""

    repos: dict[str, str]
    hosts: dict[str, str]
    folders: list[str]


def _run(argv: list[str], *, ok_codes: tuple[int, ...] = (0,)) -> str:
    env = {**os.environ, "GIT_LITERAL_PATHSPECS": "1", "GIT_TERMINAL_PROMPT": "0"}
    env |= {"GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"}
    done = subprocess.run(  # noqa: S603 - a fixed program, literal arguments, no shell
        argv, capture_output=True, text=True, errors="replace", timeout=_TIMEOUT, env=env,
        stdin=subprocess.DEVNULL,
    )  # fmt: skip
    if done.returncode not in ok_codes:
        raise RuntimeError((done.stderr or done.stdout).strip()[:200] or f"exit {done.returncode}")
    return done.stdout


def _is_secret(path: str) -> bool:
    return any(_SECRET_PART.search(part) for part in Path(path).parts)


def _word(req: dict, key: str, *, needed: bool = True, limit: int = 300) -> str:
    value = req.get(key)
    value = value.strip() if isinstance(value, str) else ""
    if needed and not value:
        raise Refused(f"no {key} given")
    if len(value) > limit or "\n" in value or "\0" in value:
        raise Refused(f"{key} is too long or spans lines")
    return value


def _repo(req: dict, allowed: Allowed) -> tuple[str, str]:
    name = _word(req, "repo")
    if name not in allowed.repos:
        raise Refused(f"repo {name!r} is not on the operator's list")
    return name, str(Path(allowed.repos[name]).expanduser())


def _inside_repo(path: str) -> str:
    if path.startswith(("/", "-")) or ".." in Path(path).parts or ":" in path:
        raise Refused("path must stay inside the repo")
    if _is_secret(path):
        raise Refused("that path may hold secrets")
    # "deploy/" and "deploy/." list what is in the folder, "deploy" names the folder itself.
    return posixpath.normpath(path) if path else path


def _around(body: str, text: str) -> str:
    """The lines around each place `text` appears, numbered; the top of the file without it."""
    lines = body.splitlines()
    if not text:
        return "\n".join(f"{n}: {line}" for n, line in enumerate(lines[:40], 1))
    hits = [n for n, line in enumerate(lines) if text in line]
    if not hits:
        return f"The file exists ({len(lines)} lines) and does not contain that text."
    keep = sorted({k for n in hits[:5] for k in range(n - _AROUND, n + _AROUND + 1)})
    return f"{len(hits)} matching line(s).\n" + "\n".join(
        f"{k + 1}: {lines[k]}" for k in keep if 0 <= k < len(lines)
    )


#: One row of `git grep -z -n origin/main`: "origin/main:<path>\\0<line>\\0<text>\\n".
_GREP_ROW = re.compile(r"origin/main:([^\0]*)\0(\d+)\0([^\n]*)(?:\n|\Z)")


def _repo_text(req: dict, allowed: Allowed) -> tuple[str, str]:
    name, folder = _repo(req, allowed)
    text, path = _word(req, "text"), _inside_repo(_word(req, "path", needed=False))
    # -z: without it git quotes unusual names, and a ":" in one looks like its end.
    argv = ["git", "-C", folder, "grep", "-z", "-n", "-I", "-F", "-e", text, "origin/main", "--"]
    found = _run(argv + ([path] if path else []), ok_codes=(0, 1))
    # A path may hold a newline, which -z does not quote, so read up to the NUL, not by
    # line, and never show such a file: no check can name it.
    rows = _GREP_ROW.findall(found)
    shown = [":".join(r) for r in rows if "\n" not in r[0] and not _is_secret(r[0])]
    where = f"{name} at origin/main" + (f", {path}" if path else "")
    # Count only what is shown: a count that includes refused files would answer a guess about them.
    if not shown:
        return where, f"Not found in the files that may be read: {text!r}"
    return where, f"{len(shown)} matching line(s).\n" + "\n".join(r[:300] for r in shown[:12])


def _repo_file(req: dict, allowed: Allowed) -> tuple[str, str]:
    name, folder = _repo(req, allowed)
    path = _inside_repo(_word(req, "path"))
    listed = _run(["git", "-C", folder, "ls-tree", "-z", "origin/main", "--", path])
    where = f"{name}/{path} at origin/main"
    if not listed:
        return where, "There is no such file on the main branch."
    # "<mode> <type> <id>\t<path>\0" for each entry. Trust the path git found, not the request.
    entry, _, rest = listed.partition("\0")
    about, _, found = entry.partition("\t")
    kind, blob = about.split()[1:3]
    if rest or kind != "blob" or found != path:
        raise Refused("that path is not one file")
    if _is_secret(found):
        raise Refused("that path may hold secrets")
    body = _run(["git", "-C", folder, "cat-file", "blob", blob])
    return where, _around(body, _word(req, "text", needed=False))


def _on_github(req: dict, allowed: Allowed) -> str:
    name, _ = _repo(req, allowed)
    if not _GITHUB_REPO.fullmatch(name):
        raise Refused(f"{name!r} is not an owner/name GitHub repo")
    return name


def _github(req: dict, allowed: Allowed) -> tuple[str, str]:
    name = _on_github(req, allowed)
    try:
        number = int(req.get("number"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise Refused("number must be a whole number") from None
    if number < 1:
        raise Refused("number must be positive")
    d = json.loads(_run(["gh", "api", f"repos/{name}/issues/{number}"]))
    pull = d.get("pull_request")
    state = "merged" if pull and pull.get("merged_at") else d["state"]
    when = (pull or {}).get("merged_at") or d.get("closed_at") or d.get("created_at")
    kind = "pull request" if pull else "issue"
    return f"{name} {kind} {number}", f"{state} ({str(when)[:10]}): {d['title']}"


def _release(req: dict, allowed: Allowed) -> tuple[str, str]:
    name = _on_github(req, allowed)
    rows = json.loads(_run(["gh", "api", f"repos/{name}/releases?per_page=5"]))
    live = [r for r in rows if not r.get("draft")]
    if not live:
        return f"{name} releases", "No published release."
    return f"{name} releases", f"newest is {live[0]['tag_name']} ({live[0]['published_at'][:10]})"


def _file(req: dict, allowed: Allowed) -> tuple[str, str]:
    asked = _word(req, "path")
    # Resolved before every test, so a symlink or ".." can't lead out of the allowed folders.
    path = Path(asked).expanduser().resolve()
    roots = [Path(f).expanduser().resolve() for f in allowed.folders]
    if not any(path.is_relative_to(r) for r in roots):
        raise Refused("that path is outside the operator's folders")
    if _is_secret(str(path)) or _is_secret(asked):
        raise Refused("that path may hold secrets")
    if not path.exists():
        return asked, "There is no such file."
    if not path.is_file() or path.stat().st_size > _MAX_FILE_BYTES:
        raise Refused("that is not a regular file of a readable size")
    body = path.read_text(encoding="utf-8", errors="replace")
    return asked, _around(body, _word(req, "text", needed=False))


def _container(req: dict, allowed: Allowed) -> tuple[str, str]:
    host, name = _word(req, "host"), _word(req, "name")
    if host not in allowed.hosts:
        raise Refused(f"host {host!r} is not on the operator's list")
    if not _CONTAINER.fullmatch(name):
        raise Refused("that is not a container name")
    dest = allowed.hosts[host]
    # Config.Image and State only: a full inspect prints the environment, secrets included.
    fmt = "{{.Name}}|{{.Config.Image}}|{{.State.Status}}|{{.State.StartedAt}}"
    listing = shlex.join(["docker", "ps", "-aq", "--filter", f"name=^/?{re.escape(name)}$"])
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "--", dest]
    where = f"container {name} on {host}"
    ids = _run([*ssh, listing]).split()
    if not ids:
        return where, "No container has that name."
    out = _run([*ssh, shlex.join(["docker", "inspect", "--format", fmt, ids[0]])]).strip()
    _, image, status, started = out.split("|", 3)
    return where, f"image {image}, {status}, started {started[:19]}"


_CHECKS = {
    "repo_text": _repo_text,
    "repo_file": _repo_file,
    "github": _github,
    "release": _release,
    "file": _file,
    "container": _container,
}


def run_check(req: object, allowed: Allowed) -> Evidence:
    """Run one requested check. Never raises: a check that couldn't run says so."""
    kind = req.get("check") if isinstance(req, dict) else None
    if not isinstance(kind, str) or kind not in _CHECKS:
        return Evidence(False, "unknown check", "Refused: not on the list of checks.")
    label = " ".join(
        str(req.get(k)) for k in ("check", "repo", "host", "path", "name", "number") if req.get(k)
    )[:200]
    try:
        source, text = _CHECKS[kind](req, allowed)
    except Refused as e:
        log.info("revise: refused %s: %s", label, e)
        return Evidence(False, label, f"Refused: {e}.")
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, KeyError) as e:
        log.warning("revise: could not run %s: %s", label, e)
        # Not the error text: it can carry an address or a path.
        return Evidence(False, label, f"Could not be checked ({type(e).__name__}).")
    return Evidence(True, source, redact_credentials(safe_cut(text, _MAX_CHARS)))


def refresh_repos(allowed: Allowed) -> list[str]:
    """Fetch each repo's main branch. Returns the names that could not be brought up to date."""
    stale = []
    for name, folder in allowed.repos.items():
        try:
            _run(["git", "-C", str(Path(folder).expanduser()), "fetch", "-q", "origin", "main"])
        except (OSError, subprocess.SubprocessError, RuntimeError) as e:
            log.warning("revise: could not fetch %s: %s", name, e)
            stale.append(name)
    return stale
