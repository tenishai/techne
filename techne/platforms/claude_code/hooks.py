"""Claude Code platform adapter — hook registration and MCP setup."""

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from techne import DIST_NAME, install_spec
from techne.config import CLAUDE_CODE, Config
from techne.platforms.claude_code.paths import claude_config_dir, claude_json_path

#: The PreToolUse matcher for the codex grep-assist rail, DEFINED ONCE because it
#: is asserted in two places — the registration below and `expected_registrations`
#: for the #287 drift check. Two literals meant a matcher change made the drift
#: check report a phantom drift against our own registration, which is a second
#: definition of the same fact drifting from the first (techne#596).
GREP_ASSIST_MATCHER = "Grep|Bash"

# Import-time snapshots, honoring CLAUDE_CONFIG_DIR set before launch. The hook
# installer runs as a fresh `techne` process per invocation, so the env is fixed
# by then; tests monkeypatch these module attributes directly.
SETTINGS_PATH = claude_config_dir() / "settings.json"
MCP_CONFIG_PATH = claude_json_path()

# The standalone editable-install guard, shipped alongside this adapter. Wired as
# the first SessionStart hook; see preflight_guard.py for why it must be invoked
# by absolute path (it heals the very pointer that `-m techne...` depends on).
PREFLIGHT_GUARD = Path(__file__).resolve().parent / "preflight_guard.py"


def _install_root() -> Path:
    """Repo root of the running techne install — the editable pointer's target.

    ``<repo>/techne/platforms/claude_code/hooks.py`` → ``parents[3]`` is ``<repo>``.
    """
    return Path(__file__).resolve().parents[3]


def _is_worktree_path(p: Path) -> bool:
    """True if ``p`` is a git worktree — ASK GIT, don't guess from the path.

    KEEP IN SYNC with the identical copy in ``preflight_guard._is_worktree_path``.
    The duplication is deliberate: preflight_guard runs as a bare script *before*
    techne is known to be importable, so it cannot import this module.
    ``tests/test_worktree_guard.py`` fails if the two drift.

    A linked worktree writes ``.git`` as a FILE containing ``gitdir: <path>``, where
    a normal clone has a ``.git`` DIRECTORY. The test is then whether that git-dir
    contains a ``commondir`` file — git's own marker for "this git-dir is not the
    common one", i.e. exactly the ``git_dir != common_dir`` invariant already used
    in ``coord.py:397``, which reads it via ``git rev-parse`` and whose comment
    likewise warns that string-matching the path is fragile.

    Do NOT match ``/.git/worktrees/`` in the marker text: that silently assumes the
    git-dir is named ``.git``. A worktree of a BARE repo — the mainstream workflow —
    has ``gitdir: /srv/proj.git/worktrees/<id>`` and would be missed, as would
    worktrees of a ``--separate-git-dir`` clone or of a submodule. Verified against
    real git: the string form returned False for a bare-repo worktree
    (Prudence, PR #435).

    This previously matched only paths under ``.claude/worktrees/`` — the harness's
    own convention — so a worktree created anywhere else sailed straight through the
    guard in ``register_hooks``. That is not hypothetical: on 2026-07-31 a manual
    ``git worktree add ~/working/tenishai/techne-wt-428`` was registered, baked into
    ``~/.claude/settings.json`` and the launcher, and took every hook on the machine
    down when the worktree was pruned (techne#434, third occurrence of #578's class).

    A git SUBMODULE also uses a ``.git`` file, but points at ``.git/modules/<name>``.
    The ``worktrees`` path segment is what distinguishes them, and a submodule
    checkout is stable — it must NOT be refused.

    No subprocess: this runs on the preflight hot path and must still answer when
    git is absent, or the marker is unreadable.
    """
    p = p.resolve()
    marker = p / ".git"
    try:
        if marker.is_file():
            head = marker.read_text(encoding="utf-8", errors="replace")[:4096]
            for line in head.splitlines():
                line = line.strip()
                if not line.startswith("gitdir:"):
                    continue
                gitdir = Path(line.split(":", 1)[1].strip())
                if not gitdir.is_absolute():
                    gitdir = (p / gitdir).resolve()
                # `commondir` exists ONLY inside a linked worktree's admin dir —
                # git's own marker for "this git-dir is not the common one". A
                # primary checkout's `.git/` never has one, so walking UP is safe.
                #
                # The walk (rather than a single check) covers a SUBMODULE inside a
                # worktree: its git-dir is `<admin>/worktrees/<id>/modules/<name>`,
                # which has no `commondir` of its own but lives under one. That
                # nesting must still count — pruning the worktree takes the
                # submodule's git-dir with it.
                for d in (gitdir, *gitdir.parents):
                    if (d / "commondir").exists():
                        return True
                return False
    except OSError:
        pass  # unreadable marker: fall through to the path heuristic below

    # Retained as a belt-and-braces fallback: catches the harness's worktree dir
    # even if the marker is missing or unreadable.
    parts = p.parts
    return any(parts[i] == ".claude" and parts[i + 1] == "worktrees" for i in range(len(parts) - 1))


def _launcher_path() -> Path:
    """Path to the generated POSIX launcher in the claude config dir (techne#276).

    Derived from SETTINGS_PATH so test monkeypatching of SETTINGS_PATH
    automatically redirects the launcher to the fake home too.
    """
    return SETTINGS_PATH.parent / "techne-hook.sh"


# Per-path memo for the import probe. register_hooks runs it for at most two
# candidates, but the test suite calls register_hooks dozens of times; without this
# each call would spawn a fresh interpreter.
# Every module the registered commands invoke under the baked-in interpreter — the
# UNION the probe must satisfy. Previously the probe asserted only
# `techne.hooks.session_start`, which Prudence measured as tied for the WEAKEST of
# the eight: techne/__init__.py is lazy (PEP 562) and techne/hooks/__init__.py is
# empty, so it proves three files exist. Two shapes passed it while hooks died — a
# partial install, and a complete source tree with PyYAML missing (which kills
# pre_compact/post_compact/post_tool_use and techne.mcp_server). mcp_server matters
# most: register_mcp bakes the same interpreter and the old probe did not represent
# it at all. Kept as ONE tuple because this list was duplicated across four call
# sites, and drift between them is how this class of bug keeps recurring.
# (Prudence, PR #460.)
_BAKED_IN_MODULES = (
    "techne.hooks.session_start",
    "techne.hooks.session_end",
    "techne.hooks.pre_compact",
    "techne.hooks.post_compact",
    "techne.hooks.pre_tool_use",
    "techne.hooks.post_tool_use",
    "techne.hooks.user_prompt_submit",
    "techne.mcp_server",
)

_IMPORT_PROBE: dict[str, bool] = {}
# Generous on purpose: a cold interpreter on a slow/networked filesystem can take
# seconds just to start. This bounds a hung probe rather than policing performance —
# and a TIMEOUT IS NOT THE SAME ANSWER AS "cannot import", so it warns on stderr
# instead of being folded silently into a False (Prudence, PR #460).
_PROBE_TIMEOUT = 15
# (is_venv, sys.prefix) per interpreter — see _venv_state.
_VENV_PROBE: dict[str, tuple[bool, str]] = {}


def _probe_env() -> dict[str, str]:
    """Environment for the import probe, with ``PYTHONPATH`` entries that resolve
    INTO the install root stripped out.

    Neutralizing ``cwd`` is not enough. ``PYTHONPATH`` is the same masking channel
    wearing a different coat: measured, ``_can_import_techne(/usr/bin/python3)`` is
    False bare and True under ``PYTHONPATH=<checkout>``, so
    ``PYTHONPATH=. python3 -m techne.cli init`` would reproduce techne#458 straight
    through this guard. (Prudence, PR #460.)

    A blanket ``-E`` is deliberately NOT used: it would also drop ``PYTHONHOME``,
    virtualenv plumbing and proxy/CA settings that a legitimate install may need, so
    it could fail a genuinely good interpreter. Strip only the masking entries.
    """
    env = dict(os.environ)
    raw = env.get("PYTHONPATH")
    if not raw:
        return env
    try:
        root = _install_root().resolve()
    except OSError:
        return env
    kept: list[str] = []
    for entry in raw.split(os.pathsep):
        if not entry:
            continue
        try:
            # Relative entries (".", "") resolve against the CURRENT cwd — which is
            # exactly the checkout in the incident shape, so this catches them too.
            resolved = Path(entry).resolve()
        except OSError:
            kept.append(entry)  # unresolvable: can't prove it masks, so keep it
            continue
        if resolved == root or root in resolved.parents:
            continue
        # Strip anything that SUPPLIES techne, not merely anything under our root.
        # The root is literally named `techne`, so its PARENT is a namespace-package
        # source; a second checkout or worktree is another. Both were measured
        # masking a broken interpreter while sitting nowhere near this root.
        # (Prudence, PR #460.)
        # `.is_dir()` alone: an `__init__.py` check would be dead code, since its
        # existence implies the parent is a directory (Prudence, PR #460).
        if (resolved / "techne").is_dir():
            continue
        kept.append(entry)
    if kept:
        env["PYTHONPATH"] = os.pathsep.join(kept)
    else:
        env.pop("PYTHONPATH", None)
    return env


def _venv_state(exe: Path) -> tuple[bool, str]:
    """``(is_venv, sys.prefix)`` OF THE GIVEN INTERPRETER — asked of it, not of us.

    Before techne#458 the interpreter baked into the launcher was always the one
    running init, so reading our own ``sys.prefix``/``sys.base_prefix`` was correct
    by construction. Now that ``_interpreter()`` can return a DIFFERENT interpreter,
    mixing the two produces actively wrong remediation — naming one venv as dead
    while telling the operator to rebuild another, or routing a venv install down
    the ``--break-system-packages`` branch. (Prudence, PR #460.)
    """
    key = str(exe)
    if key in _VENV_PROBE:
        return _VENV_PROBE[key]
    if key == sys.executable:
        state = (sys.prefix != sys.base_prefix, sys.prefix)
    else:
        state = (False, "")
        try:
            proc = subprocess.run(
                [key, "-c", "import sys;print(int(sys.prefix!=sys.base_prefix));print(sys.prefix)"],
                capture_output=True,
                text=True,
                timeout=_PROBE_TIMEOUT,
            )
            lines = proc.stdout.splitlines()
            if proc.returncode == 0 and len(lines) >= 2:
                state = (lines[0].strip() == "1", lines[1].strip())
        except subprocess.TimeoutExpired:
            # Loud, for the same reason _can_import_techne's is: folding a timeout
            # into (False, "") silently routes a VENV install down the
            # --break-system-packages branch — the exact harm this function exists
            # to prevent, forty lines from where the sibling timeout is already
            # made loud. (Prudence, PR #460.)
            print(
                f"techne: venv probe timed out after {_PROBE_TIMEOUT}s: {key}\n"
                "        heal command may name the wrong install method.",
                file=sys.stderr,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    _VENV_PROBE[key] = state
    return state


def _can_import_techne(candidate: Path) -> bool:
    """Can *candidate* ``import techne`` from a NEUTRAL working directory?

    The neutral cwd is the whole point, not defensive dressing. In the 2026-08-02
    incident the poisoning interpreter imported techne **successfully** — because
    the command ran inside the repo checkout, where ``techne/`` is importable from
    cwd. An in-place probe would have passed and pinned a Homebrew python with no
    techne installed, which is precisely what happened. Probing somewhere that
    cannot mask a missing install is what makes this a real check.

    Never raises: any failure to probe is reported as "cannot import".
    """
    key = str(candidate)
    if key in _IMPORT_PROBE:
        return _IMPORT_PROBE[key]
    ok = False
    try:
        import tempfile

        with tempfile.TemporaryDirectory() as neutral:
            proc = subprocess.run(
                # Probe EVERY module that gets baked in, not a representative one.
                # Under PEP 420 `import techne` can succeed from a namespace package
                # supplying no submodules, and any single hook module proves only its
                # own import closure — a missing third-party dep (PyYAML) kills four
                # of the eight while the other four still import.
                [key, "-c", "import " + ",".join(_BAKED_IN_MODULES)],
                cwd=neutral,
                env=_probe_env(),  # cwd alone is not enough — see _probe_env
                capture_output=True,
                timeout=_PROBE_TIMEOUT,
            )
            ok = proc.returncode == 0
    except subprocess.TimeoutExpired:
        # Distinct from "cannot import": we did not get an answer. Still refuse to
        # pin it (an interpreter we can't verify must not reach ~/.claude), but say
        # so, because a silent False here looks identical to a real failure.
        print(
            f"techne: interpreter probe timed out after {_PROBE_TIMEOUT}s: {key}\n"
            "        treating it as unusable — re-run if this was a transient stall.",
            file=sys.stderr,
        )
        ok = False
    except (OSError, subprocess.SubprocessError):
        ok = False
    _IMPORT_PROBE[key] = ok
    return ok


def _imports_only_via_pythonpath(candidate: Path) -> bool:
    """True if *candidate* imports the baked-in modules ONLY with PYTHONPATH intact.

    Distinguishes two shapes that the strict probe reports identically, because they
    ARE identical to a prober: an interpreter with no techne being MASKED by
    PYTHONPATH, and a legitimate `pip install --target=DIR` + exported PYTHONPATH.

    We still refuse both — and that is deliberate, not an oversight. The hooks run
    from Claude Code's environment, not from the one that ran `techne init`, so an
    install reachable only through an exported PYTHONPATH is fragile in exactly the
    way the masked one is broken: same fragility, different intent. What we owe the
    operator is not acceptance but an accurate diagnosis, since a bare "cannot
    determine a stable interpreter" is baffling when `python -c "import techne"`
    plainly works in their shell. (Prudence measured the false-negative on PR #460.)
    """
    try:
        import tempfile

        with tempfile.TemporaryDirectory() as neutral:
            proc = subprocess.run(
                [str(candidate), "-c", "import " + ",".join(_BAKED_IN_MODULES)],
                cwd=neutral,
                env=dict(os.environ),  # UNSTRIPPED, deliberately
                capture_output=True,
                timeout=_PROBE_TIMEOUT,
            )
            return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _console_script_interpreter() -> Path | None:
    """The interpreter behind the installed ``techne`` console script, read from its
    shebang — the stable, discoverable interpreter techne#576 asked for.

    This is the fallback that repairs the failure mode rather than merely detecting
    it: when the running interpreter can't import techne, the installed entry point
    almost always can (pipx venv, uv tool, plain venv), because that is what the
    operator actually installed. Returns None when there's no console script or its
    shebang isn't parseable — callers treat that as "no candidate".
    """
    import shutil

    script = shutil.which("techne")
    if not script:
        return None
    try:
        with open(script, encoding="utf-8", errors="replace") as fh:
            first = fh.readline().strip()
    except OSError:
        return None
    if not first.startswith("#!"):
        return None  # not a POSIX text script (e.g. a Windows launcher .exe)
    try:
        parts = shlex.split(first[2:])
    except ValueError:
        return None
    return Path(parts[0]) if parts else None


def _interpreter() -> Path:
    """The interpreter register_hooks is about to bake in (launcher ``PY=``, MCP
    command, heal). A seam, not indirection for its own sake: tests must be able
    to pin it without monkeypatching the global ``sys.executable``, which would
    break every test that spawns a subprocess.

    VALIDATED, not assumed (techne#458). Baking in a bare ``sys.executable`` has
    poisoned this machine's hooks three times (#574/#576/#584/#587): running
    ``techne`` under any interpreter that can't import techne kills EVERY hook with
    ``ModuleNotFoundError``, and the launcher's own liveness guard can't catch it
    because it tests ``[ -x "$PY" ]`` — the poisoned interpreter exists and is
    executable, it just has no techne. techne#576 named the fix on 2026-07-06:

        techne should pin a stable, discoverable interpreter (the install's own
        venv) rather than whatever ``sys.executable`` happens to be.

    Order: the running interpreter first (correct in the overwhelmingly common
    case), then the installed console script's interpreter. Each must prove it can
    import techne from a neutral cwd before it is written anywhere.

    Raises RuntimeError when nothing validates. That is deliberate: a failed
    ``techne init`` is visible and fixable in one command, whereas silently pinning
    a broken interpreter takes down every hook with no diagnostic and has, three
    times now, cost hours to trace back.
    """
    candidates = [Path(sys.executable)]
    console = _console_script_interpreter()
    if console is not None and console != candidates[0]:
        candidates.append(console)

    for candidate in candidates:
        if _can_import_techne(candidate):
            if candidate != candidates[0]:
                # SAY SO. Substituting a different install is the right repair, but
                # doing it silently means the operator's ~/.claude quietly points at
                # an interpreter they did not choose and cannot see (Prudence, #460).
                print(
                    f"techne: {candidates[0]} cannot import techne; wiring hooks to "
                    f"{candidate} (from the installed `techne` console script) instead.",
                    file=sys.stderr,
                )
            return candidate

    if any(_imports_only_via_pythonpath(c) for c in candidates):
        raise RuntimeError(
            "techne is importable only via PYTHONPATH, not from the interpreter "
            "itself.\n"
            "Hooks run in Claude Code's environment, not the one running this "
            "command, so a PYTHONPATH-only install would leave every hook dead with "
            "ModuleNotFoundError (techne#458).\n"
            "Install it INTO an interpreter instead:\n"
            f"  pipx install '{install_spec()}'   # or: pipx install -e <checkout>\n"
            "  <python> -m pip install -e <canonical-techne-checkout>\n"
            "A --target layout cannot be made to work here: the probe strips exactly "
            "the PYTHONPATH entry that supplies techne, so re-running init after "
            "exporting it produces this same message."
        )
    tried = "\n".join(f"  - {c}" for c in candidates)
    raise RuntimeError(
        "techne cannot determine a stable interpreter to wire into ~/.claude.\n"
        "None of these could `import techne` from a neutral working directory:\n"
        f"{tried}\n"
        "Writing one of them anyway would break every techne hook with "
        "ModuleNotFoundError (techne#458).\n"
        "Install techne so its entry point resolves, then re-run `techne init`:\n"
        f"  pipx install '{install_spec()}'   # or: pipx install -e <checkout>\n"
        f"  {sys.executable} -m pip install -e <canonical-techne-checkout>\n"
        "NOTE: running `techne init` from inside the source checkout is NOT enough "
        "— the repo cwd makes techne importable there but not from where hooks run."
    )


def _under_worktree(p: Path) -> Path | None:
    """The worktree ancestor of *p*, or None. Checks *p* and every parent.

    `_is_worktree_path` answers "is this dir a worktree root"; register_hooks bakes
    in paths that merely LIVE inside one. The gap that matters (Prudence, PR #435):
    a plain (non-editable) install into `<worktree>/.venv` puts `_install_root()`
    in site-packages — no `.git`, guard passes — while `sys.executable` is still
    `<worktree>/.venv/bin/python`, so a prunable path lands in machine-global
    config anyway. Walking ancestors closes that.

    Checks the LITERAL path AND its resolved form, and this is load-bearing in both
    directions:

    * Resolving FIRST is wrong, which is what the first version did. A venv's
      ``bin/python`` is a symlink to the base interpreter, so ``resolve()`` walks
      straight OUT of the worktree and the check goes inert for the mainstream
      install shape. Measured on this machine: ``<worktree>/.venv/bin/python`` →
      ``~/.local/share/uv/python/.../bin/python3.13``, no worktree ancestor. And
      the literal — not the resolved — path is what ``_write_launcher`` bakes into
      ``PY=`` and ``register_mcp`` writes to ``~/.claude.json``.
    * The resolved form still matters: a system interpreter symlinked INTO a
      worktree venv dangles just the same when the worktree is pruned.
    """
    candidates = [p]
    try:
        r = p.resolve()
        if r != p:
            candidates.append(r)
    except OSError:
        pass  # unresolvable (dangling symlink): the literal form still counts

    for cand in candidates:
        for d in (cand, *cand.parents):
            if _is_worktree_path(d):
                return d
    return None


def _uv_tool_heal(exe: str) -> str | None:
    """Heal for a uv tool venv: ``uv tool install --force`` of the recorded requirement.

    ``uv tool upgrade`` refuses a tool whose interpreter is gone ("not installed"),
    so the heal reinstalls from scratch. Only ``uv-receipt.toml`` records the extras,
    and a reinstall that drops them loses sqlite_vec and model2vec while everything
    still appears to work. ``--python`` pins the dead venv's minor version (from its
    pyvenv.cfg, which survives the interpreter) so wheels resolve as before.

    Receipt shapes verified against uv 0.13.1 and 0.13.5: ``editable``, ``directory``
    and ``git`` (``<url>?rev=<rev>``). Anything else, a ``--with`` requirement, a
    ``[tool]`` key beyond ``requirements``/``entrypoints``/``python`` (``constraints``
    and ``options`` record ``-c`` and resolver flags the reinstall would drop), or an
    unreadable receipt returns None rather than a heal that installs the wrong thing.

    A uv tool venv is recognised by its receipt, not by a ``/uv/tools/`` path
    segment: ``UV_TOOL_DIR`` can put it anywhere.
    """
    tool_dir = Path(exe).parent.parent  # <venv>/bin/python, unresolved
    if not (tool_dir / "uv-receipt.toml").is_file():
        return None
    try:
        import tomllib

        receipt = tomllib.loads((tool_dir / "uv-receipt.toml").read_text())["tool"]
        if set(receipt) - {"requirements", "entrypoints", "python"}:
            return None
        reqs = receipt["requirements"]
        if len(reqs) != 1:
            return None
        req = reqs[0]
        extras = f"[{','.join(req['extras'])}]" if req.get("extras") else ""
        if "editable" in req:
            target = f"--editable {shlex.quote(req['editable'] + extras)}"
        elif "directory" in req:
            target = shlex.quote(f"{req['name']}{extras} @ {Path(req['directory']).as_uri()}")
        elif "git" in req:
            url, _, query = req["git"].split("#")[0].partition("?")
            params = dict(p.split("=", 1) for p in query.split("&") if p)
            if set(params) - {"rev"}:
                return None
            rev = f"@{params['rev']}" if "rev" in params else ""
            target = shlex.quote(f"{req['name']}{extras} @ git+{url}{rev}")
        else:
            return None
        cfg = (tool_dir / "pyvenv.cfg").read_text()
    except (OSError, KeyError, IndexError, TypeError, ValueError):
        return None
    version = re.search(r"^version_info\s*=\s*(\d+\.\d+)", cfg, re.M)
    python = f"--python {version.group(1)} " if version else ""
    return f"uv tool install --force {python}{target}"


def _heal_command() -> str:
    """Install-method-aware heal command baked into the launcher (techne#276).

    Three cases, mirroring preflight_guard._pip_install_editable's venv detection:

    - **pipx** (sys.executable contains ``pipx/venvs/``):
      ``pipx reinstall --python "$(command -v python3)" <venv>``, where ``<venv>`` is
      the pipx environment the interpreter lives in (``tenish-techne`` for 0.18.2+,
      ``techne`` for an install made before the rename).
      Explicitly passes ``--python`` to force the PATH-resolved ``python3`` rather than
      pipx's default (``sys.executable`` on non-Windows — i.e. the Python that pipx
      itself runs under; verified against pipx source at pypa/pipx main, 2026-07-07).
      By naming ``python3`` explicitly we survive the common case of a minor-version
      removal (e.g. 3.11→3.12 Homebrew upgrade) as long as ``python3`` and ``pipx`` are
      on PATH at heal time. MEDIUM confidence. Best-effort path.

    - **uv tool** (the venv holds a ``uv-receipt.toml``): ``uv tool install --force``
      of the requirement recorded in the tool's ``uv-receipt.toml``; see
      ``_uv_tool_heal``. A receipt it cannot rebuild falls through to the plain-venv
      message below.

    - **system/non-venv** (sys.prefix == sys.base_prefix): attempt ``pip install -e``
      under whatever ``python3`` PATH resolves to at heal time, with
      ``--break-system-packages`` (same flag logic as preflight_guard), then reassign
      ``PY="$(command -v python3)"`` so the ``exec "$PY" "$@"`` that follows targets the
      freshly-resolved interpreter rather than the original dead one. Works if ``python3``
      is on PATH at heal time; ``command -v`` returning empty still fails loudly. Best-effort.

    - **plain venv, non-pipx**: safe automatic rebuild is impossible once the base
      interpreter is gone — print a clear remediation message to stderr and exit 1.
      The message includes pipx/uv alternatives for users who may have installed via
      those tools but whose interpreter path did not match the ``pipx/venvs/`` pattern.
      The user must recreate and reinstall manually (techne#276).
    """
    # The validated interpreter (techne#458), so install-method detection describes
    # the interpreter actually being baked in rather than whichever one happened to
    # run init — otherwise a poisoned run could emit a heal for the wrong install.
    exe_path = _interpreter()
    exe = str(exe_path)
    # Both read from the interpreter being BAKED IN, never from the one running init
    # — those can now differ, and mixing them emits remediation for the wrong venv.
    in_venv, venv_prefix = _venv_state(exe_path)
    is_pipx = "pipx/venvs/" in exe
    repo = _install_root()

    if is_pipx:
        # Use --python to avoid relying on pipx's DEFAULT_PYTHON (= its own sys.executable).
        venv_name = re.search(r"pipx/venvs/([^/]+)/", exe)
        name = venv_name.group(1) if venv_name else DIST_NAME
        return f'pipx reinstall --python "$(command -v python3)" {shlex.quote(name)}'

    uv_heal = _uv_tool_heal(exe)
    if uv_heal:
        return uv_heal

    if not in_venv:
        # system install: fresh editable install under PATH's python3, then re-point PY
        # so the exec that follows targets the new interpreter, not the dead one.
        return (
            f"python3 -m pip install -e {shlex.quote(str(repo))} --break-system-packages"
            '; PY="$(command -v python3)"'
        )

    # plain venv, non-pipx: safe automatic rebuild is impossible once the interpreter is
    # gone — emit a clear remediation message (with pipx/uv alternatives) and exit 1.
    msg = (
        f"[techne] interpreter dead ({exe}) — "
        f"recreate the venv and reinstall: "
        f"python3 -m venv {venv_prefix} && "
        f"{venv_prefix}/bin/pip install -e {repo}"
        f"; or if installed via pipx/uv: "
        f"pipx reinstall {DIST_NAME} (or techne, for an install from before 0.18.2) / "
        f"uv tool install --force '{install_spec()}'"
    )
    return f"echo {shlex.quote(msg)} >&2; exit 1"


def _write_launcher() -> Path:
    """Generate (or regenerate) the POSIX launcher; called by register_hooks (techne#276).

    The launcher is an executable ``/bin/sh`` script that:

    1. Tests whether the baked-in interpreter (``$PY``) is still executable — a single
       ``-x`` stat. A dangling symlink tests as non-executable, so the happy path costs
       one stat and no subprocess.
    2. Fires the install-method-aware heal command only when the interpreter is dead.
    3. ``exec``'s ``$PY`` with all original arguments.

    Regenerated on every ``register_hooks`` call so interpreter and heal stay in sync.

    Written atomically (write to a sibling ``.tmp.<pid>`` then ``os.replace``): a hook
    firing mid-write would otherwise read an empty/partial script and silently not fire.
    Mirrors ``_save_json``'s atomic-write pattern.

    POSIX only (macOS + Linux). Windows ``.cmd``/``.ps1`` is a follow-up.
    """
    launcher = _launcher_path()
    launcher.parent.mkdir(parents=True, exist_ok=True)
    content = (
        "#!/bin/sh\n"
        f"PY={shlex.quote(str(_interpreter()))}\n"
        '[ -x "$PY" ] || { ' + _heal_command() + "; }\n"
        'exec "$PY" "$@"\n'
    )
    tmp = launcher.with_name(f"{launcher.name}.tmp.{os.getpid()}")
    tmp.write_text(content)
    tmp.chmod(0o755)
    os.replace(tmp, launcher)
    return launcher


def _preflight_command() -> str:
    # Route through the launcher (#276) so a dead interpreter triggers the
    # install-method heal before the guard runs. The guard is still invoked by
    # absolute path — it cannot ``import techne``, so ``-m`` would be a
    # chicken-and-egg trap; see preflight_guard.py for the full rationale.
    return f"/bin/sh {shlex.quote(str(_launcher_path()))} {shlex.quote(str(PREFLIGHT_GUARD))}"


def _hook_command(module: str) -> str:
    # Route through the launcher (#276) so a dead Homebrew interpreter triggers
    # auto-heal before the module is imported. Same interpreter pin as before —
    # the launcher bakes in sys.executable at register time; the happy-path overhead
    # is a single -x stat then exec.
    return f"/bin/sh {shlex.quote(str(_launcher_path()))} -m {module}"


def _backfill_command() -> str:
    """The `techne vectors backfill` step of the SessionStart chain.

    Routed through the launcher like every other segment (#276) and invoked as
    `-m techne.cli` rather than a bare `techne`, because the console script's
    location is an install detail (pipx shim, venv bin, Homebrew prefix) that a
    baked absolute path gets wrong the moment the install moves.

    `>/dev/null` IS PROTOCOL, NOT TIDINESS — do not remove it to see the output.
    `vectors backfill` writes to stdout on almost every exit — a JSON counts blob
    whenever a backend RESOLVED, even if every count is zero, and a prose `vector
    search unavailable` line when none did (the distinction the 0.16.1 upgrade notes
    hang their success test on). The exception is an interpreter that cannot load
    extensions with no backend: it writes only to stderr and exits 1 (techne#1321),
    which is safe here because segments are joined with `;` and the chain's status
    is the last segment's. And
    for SessionStart Claude Code consumes the whole chain's stdout. Unredirected,
    that output prepends to session_start's payload and corrupts it on EVERY
    session start — a total loss of the banner, dressed
    as a working hook. Measured on PR #815 review; there is a test pinning it.

    STDERR IS DELIBERATELY LEFT OPEN (no `2>&1`). A hook that exits 0 has its
    stderr sent to the debug log only — never the transcript, and Claude never
    sees it — so keeping it costs nothing in noise and is the only channel that
    can say why a backfill failed. Closing it was the state this review called
    "no diagnostic on any channel".

    `--no-download` keeps a cold model cache from blocking session start on a
    Hugging Face fetch. See `backfill_vectors`: the bare CLI still downloads, so
    docs/install.md's cold-cache recovery is unaffected.
    """
    return f"{_hook_command('techne.cli')} vectors backfill --no-download >/dev/null"


# Harness-level per-hook timeouts, in seconds, by event (Claude Code's
# settings.json `timeout` field).
#
# THE 600s DEFAULT IS NOT WITNESSED ANYWHERE IN THIS TREE and it is load-bearing:
# if the real default were below 120 this constant would LENGTHEN the stall it
# claims to shorten. Source is the harness documentation
# (code.claude.com/docs/en/hooks, "Common fields": command/http/mcp_tool default
# to 600s; a timed-out hook is cancelled and its output discarded), read
# 2026-08-28. It is a property of the host, not of techne, so it can change
# under us without any signal here — re-read the docs before trusting this
# number in an argument. Only
# SessionStart carries one: it is the sole chain that can reach the network at
# all. A SIGALRM budget does not bound a Hub fetch — the harness cancelling the
# subprocess does. This is a stall breaker, not a performance budget. A
# full re-embed CAN outlast it: model2vec did about 1,270 rows/s on an Intel Mac
# with a 167k-row store (2026-12-28), so 120s covers about 150k rows. Cutting it
# off loses nothing: `backfill_vectors` commits each batch, and the next session
# start carries on.
#
# IT IS ALSO A CEILING OVER `hooks.timeout_s`, and the relationship is written
# down nowhere else. That knob is operator-facing, unclamped, documented at
# docs/configuration.md (default 5.0, read at config.py:883, applied at
# session_start.py:202) and bounds session_start's own blocking work. At
# defaults there is 24x headroom, but an operator who raised it past ~115 would
# have the harness cancel the WHOLE chain — guard and banner included — and
# docs/arch/liveness.md:44 notes this path is fail-open, so they would get no
# diagnostic. Raise this constant with that knob, or clamp that knob to this.
#
# SessionEnd (techne#1187): Claude Code gives ALL SessionEnd hooks a shared 1.5 s
# budget unless a hook's own `timeout` is longer, which raises the budget to match,
# up to 60 s (https://code.claude.com/docs/en/hooks). 1.5 s is less than a cold
# Python start plus thread detection, so without this the final pass would be cut
# off on most exits. The hook bounds its own work with `hooks.timeout_s` as well.
_HOOK_TIMEOUTS_S = {"SessionStart": 120, "SessionEnd": 60}


def _matcher_of(group: dict) -> str:
    """A group's `matcher` as a STRING, whatever settings.json actually holds.

    Third crash level found on this PR, below two rounds of validator work. `matcher`
    is a leaf that _settings_shape_error never inspects and _group_contains_techne
    never touches, and it flows into `(event, matcher) not in expected_set` — a HASH.
    A truthy list or dict there raises `TypeError: unhashable type`, which
    `techne status` surfaces as a traceback and the banner swallows into the green
    tick. The old `g.get("matcher") or ""` HID it: falsy containers ([] and {})
    collapse to "" and hashable scalars (5, true) survive, so only truthy containers
    trip it — which is why it took a third look. (Prudence, PR #457.)
    """
    m = group.get("matcher")
    return m if isinstance(m, str) else ""


# What only techne's own hook commands contain (techne#1250). The bare substring
# "techne" also matched any personal hook under a path like
# ~/working/tenishai/techne/scripts/guard.sh, and register_hooks deleted it.
# Every shape techne has written: `python -m techne.hooks.X` (v0.2 on), the
# launcher `.../techne-hook.sh -m techne.hooks.X` (#276), its `-m techne.cli`
# backfill segment, the packaged preflight guard, and the old hand-wired
# ~/.claude/techne_preflight.py stopgap.
_TECHNE_COMMAND = re.compile(
    r"-m\s+techne\.(?:hooks\.|cli\b)"
    r"|(?:^|[\s/'\"])techne-hook\.sh(?=$|[\s'\"])"
    r"|(?:^|[\s/'\"])techne_preflight\.py(?=$|[\s'\"])"
    r"|techne/platforms/claude_code/preflight_guard\.py"
)


def _group_contains_techne(group: dict) -> bool:
    """True if a settings.json hook-group entry holds one of techne's own commands.

    Handles both the wrapped shape ``{matcher, hooks: [{type, command}, ...]}``
    and the legacy flat shape ``{type, command}`` that earlier techne versions
    (pre-0.4.1) wrote — we still need to recognize and replace those so a
    re-init cleans up an old install.

    Also recognizes the new launcher-based shape (techne#276): commands contain
    ``techne`` via both the launcher filename (``techne-hook.sh``) and the
    ``-m techne.hooks.X`` module argument, so this check requires no change.
    """

    # isinstance at the DEREFERENCE, not another clause in the shape validator.
    # A non-string `command` (a JSON number/bool) makes `"techne" in 5` raise
    # TypeError — measured: `techne status` exits 1 with a traceback, and at session
    # start render_drift_block raises into session_start's `except Exception`, giving
    # the unqualified green tick #452 exists to kill, through a narrower door.
    # Guarding here closes BOTH call sites at once and cannot drift out of sync with
    # _settings_shape_error the way a parallel validator clause would.
    # (Prudence, PR #457.)
    def _mentions_techne(value: object) -> bool:
        return isinstance(value, str) and _TECHNE_COMMAND.search(value) is not None

    if _mentions_techne(group.get("command")):
        return True
    inner = group.get("hooks")
    for h in inner if isinstance(inner, list) else []:
        if isinstance(h, dict) and _mentions_techne(h.get("command")):
            return True
    return False


def register_hooks(config: Config, *, allow_worktree: bool = False):
    """Register techne hooks in Claude Code settings.json.

    Writes the current Claude Code hook shape:
    ``{<Event>: [{"matcher": "", "hooks": [{"type": "command", "command": "..."}]}]}``.
    Empty matcher means "every tool / every fire of this event".

    ``allow_worktree`` is `techne init --allow-worktree` and nothing else (issue
    #436). It exists because the guard below catches every linked worktree, so an
    operator whose only checkout is a bare-repo worktree had no way to install at
    all. A flag, never an env var: an env-based bypass is how CLAUDE_CONFIG_DIR
    became production-reachable by accident (techne#113).
    """
    # Refuse to bake a worktree path into the config. If techne is installed from
    # a git worktree, its editable pointer — and everything we're about to wire —
    # will break the moment that worktree is pruned (the -32000 footgun). Fail
    # loud with the remediation rather than register a self-destructing install.
    #
    # The guard is deliberately STRICT — no sandbox carve-out. Tests are isolated
    # from the host repo layout by conftest's autouse `_isolate_install_root`,
    # mirroring how `_isolate_host_config` (techne#288) already pins SETTINGS_PATH.
    # An earlier attempt at this change instead let the guard stand down whenever
    # SETTINGS_PATH was redirected; that made the suite pass but silently weakened
    # the guard in every sandboxed context, and broke the existing
    # `test_refuses_worktree_install`. Isolating the input is right; loosening the
    # invariant to fit the test harness is not.
    # Check EVERY prunable path this function is about to bake into machine-global
    # config, not just the install root: the launcher's `PY=`, the MCP server
    # command and the heal all carry `sys.executable`, and SessionStart carries the
    # preflight guard's absolute path. A non-editable install into `<worktree>/.venv`
    # leaves _install_root() in site-packages — clean — while sys.executable is
    # still inside the worktree (Prudence, PR #435).
    for label, candidate in (
        ("install root", _install_root()),
        ("interpreter", _interpreter()),
        ("preflight guard", PREFLIGHT_GUARD),
    ):
        wt = _under_worktree(candidate)
        if wt is not None and allow_worktree:
            print(
                f"techne: WARNING — registering anyway (--allow-worktree). The {label} "
                f"({candidate}) is inside the git worktree {wt}. If that worktree is "
                "pruned or moved, the MCP server and every techne hook stop working "
                "until you reinstall and re-run `techne init`.",
                file=sys.stderr,
            )
        elif wt is not None:
            raise RuntimeError(
                f"techne's {label} ({candidate}) is inside a git worktree ({wt}). "
                "Wiring that into ~/.claude would break the MCP server and every "
                "techne hook the moment the worktree is pruned. Reinstall from your "
                "canonical checkout, then re-run `techne init`:\n"
                f"  {sys.executable} -m pip install -e <canonical-techne-checkout>\n"
                "If a worktree is your only checkout, `techne init --allow-worktree` "
                "registers it anyway."
            )

    # Generate the interpreter launcher before baking paths into settings.json
    # (techne#276): hooks route through the launcher so a Homebrew upgrade/removal
    # that kills sys.executable triggers auto-heal rather than silently breaking.
    _write_launcher()

    settings = _load_json(SETTINGS_PATH)
    if settings is None:
        settings = {}

    hooks = settings.setdefault("hooks", {})

    # SessionStart chains the preflight guard and session_start into ONE shell
    # command joined by `;`. This is load-bearing: Claude Code runs all hooks
    # matching an event IN PARALLEL with no ordering guarantee — even multiple
    # commands inside a single group's `hooks` array
    # (https://code.claude.com/docs/en/hooks-guide). So two separate hooks would
    # RACE: session_start's `import techne` could fire before the guard heals the
    # pointer. Sequencing them in one shell process is the only way to guarantee
    # the guard runs to completion first; session_start then starts as a fresh
    # process and reads the just-healed `.pth` at its own interpreter startup.
    # `;` (not `&&`) so a guard crash can never suppress session_start — a broken
    # guard must not regress the normal hook when the pointer was fine anyway.
    # Both halves route through the launcher (#276) so interpreter-death heal
    # fires before either the guard or session_start tries to import anything.
    # BACKFILL SITS BETWEEN THE GUARD AND THE BANNER, and it belongs in this
    # template rather than in the operator's settings.json (techne#704). It was
    # hand-wired here for weeks; because the strip below removes any group whose
    # command contains "techne" and re-appends this freshly-built string, every
    # `techne init` silently deleted it. The edit verified clean and vanished
    # later with no error — five days of drift (883 observations, 62 knowledge
    # rows) before anyone noticed. A config this function rewrites cannot hold a
    # hand edit, so the fix is to own the segment.
    #
    # ORDER IS LOAD-BEARING: before session_start, so the banner's
    # `vectors:coverage` measures a just-embedded store rather than reporting
    # drift it is about to fix. `;` not `&&`, matching the guard above — a
    # backfill failure must never suppress the banner.
    #
    # COLD CACHE: CLOSED, not merely bounded. This chain cannot reach the
    # network — `_backfill_command()` passes `--no-download`, so an uncached
    # model raises in ~0.2s and the backfill degrades to "swept, embedded
    # nothing". The bare CLI keeps allow_download=True, which is what docs/install.md's
    # cold-cache recovery needs; see core/embeddings.py for why the two
    # directions are both correct. An install with no embedding backend at all
    # returns earlier still.
    #
    # SO THE `timeout` BELOW IS DEFENCE IN DEPTH, NOT THE PRIMARY GUARD, and an
    # earlier revision of this comment said otherwise — it claimed the harness
    # timeout "is what actually bounds it", which was true when the segment
    # still downloaded and became false one commit later. Do not restore that
    # reading. What the timeout covers now is everything the flag does not:
    # a hung filesystem, a wedged interpreter, an sqlite lock. Not a Hub fetch,
    # because there is no longer one to bound.
    session_start = (
        f"{_preflight_command()} ; {_backfill_command()} ; "
        f"{_hook_command('techne.hooks.session_start')}"
    )
    commands_per_event = {
        "SessionStart": session_start,
        "PreCompact": _hook_command("techne.hooks.pre_compact"),
        "PostCompact": _hook_command("techne.hooks.post_compact"),
        # Same module on both (techne#1187): Stop fires every turn and runs it as a
        # checkpoint; SessionEnd fires once and runs the final pass.
        "Stop": _hook_command("techne.hooks.session_end"),
        "SessionEnd": _hook_command("techne.hooks.session_end"),
    }
    if config.hooks.post_tool_use:
        commands_per_event["PostToolUse"] = _hook_command("techne.hooks.post_tool_use")

    for event, command in commands_per_event.items():
        groups = hooks.setdefault(event, [])
        # Strip any prior techne entry, in either the wrapped or legacy shape.
        # This also migrates a hand-wired preflight hook: its command contains
        # "techne", so it's recognized, removed, and replaced by the packaged one.
        groups[:] = [g for g in groups if not _group_contains_techne(g)]
        entry: dict = {"type": "command", "command": command}
        if event in _HOOK_TIMEOUTS_S:
            entry["timeout"] = _HOOK_TIMEOUTS_S[event]
        groups.append({"matcher": "", "hooks": [entry]})

    # PreToolUse grep-assist (techne#206) — ON by default (#1020), experimental. Only registered
    # when hooks.codex_grep_assist is ON. It's the sole techne PreToolUse entry —
    # so a flipped-off flag on re-init cleanly removes it (the strip below drops
    # any prior techne PreToolUse group).
    #
    # MATCHER IS "Grep|Bash", NOT "Grep" (techne#596). With Grep alone the rail was
    # enabled, registered, and NEVER FIRED ONCE across a full session of searching
    # this codebase — because every search was `grep` inside a Bash call, which is
    # the natural reach when already running shell commands. The matcher was the
    # guard's precondition and falsifying it was free and accidental.
    #
    # Bash is the noisy half of that pair: most Bash calls are not searches at all,
    # so `_bash_search_pattern` declines unless the command is a real search tool
    # with a bare identifier pattern. The cost of a decline is one extra hook
    # invocation that exits early; the cost of NOT matching Bash was the whole rail.
    pre_groups = hooks.setdefault("PreToolUse", [])
    pre_groups[:] = [g for g in pre_groups if not _group_contains_techne(g)]
    if config.hooks.codex_grep_assist:
        pre_groups.append(
            {
                "matcher": GREP_ASSIST_MATCHER,
                "hooks": [
                    {"type": "command", "command": _hook_command("techne.hooks.pre_tool_use")}
                ],
            }
        )
    if not pre_groups:
        del hooks["PreToolUse"]

    # UserPromptSubmit per-turn recall (techne#109/#277) — ON by default (#1020), experimental.
    # The DYNAMIC per-turn complement to the stable SessionStart injection: on each
    # prompt, inject the durable facts most relevant to it. Gated on hook_enabled
    # (below), not per_turn_recall alone; empty matcher (UserPromptSubmit isn't
    # tool-scoped). It's
    # the sole techne UserPromptSubmit entry, so a flipped-off flag on re-init cleanly
    # removes it (the strip drops any prior techne UserPromptSubmit group).
    # Registered when ANY of the hook's five blocks is on, the gate the hook itself and
    # doctor use: on per_turn_recall alone, coord_on_prompt (on by default) and the
    # opt-in blocks never ran on an install with per-turn recall off.
    from techne.hooks.user_prompt_submit import hook_enabled

    ups_groups = hooks.setdefault("UserPromptSubmit", [])
    ups_groups[:] = [g for g in ups_groups if not _group_contains_techne(g)]
    if hook_enabled(config):
        ups_groups.append(
            {
                "matcher": "",
                "hooks": [
                    {"type": "command", "command": _hook_command("techne.hooks.user_prompt_submit")}
                ],
            }
        )
    if not ups_groups:
        del hooks["UserPromptSubmit"]

    _save_json(SETTINGS_PATH, settings)


def _expected_registrations(config: Config) -> list[tuple[str, str]]:
    """The ``(event, matcher)`` techne registrations ``register_hooks`` writes for
    this config — the single source of truth for "correctly registered" (techne#287).

    MUST stay in lockstep with ``register_hooks`` above: any hook whose registration
    is gated on a config flag there needs its gate mirrored here, or ``check_hook_drift``
    will diverge from what init actually writes.
    """
    expected = [
        ("SessionStart", ""),
        ("PreCompact", ""),
        ("PostCompact", ""),
        ("Stop", ""),
        ("SessionEnd", ""),
    ]
    if config.hooks.post_tool_use:
        expected.append(("PostToolUse", ""))
    if config.hooks.codex_grep_assist:
        expected.append(("PreToolUse", GREP_ASSIST_MATCHER))
    from techne.hooks.user_prompt_submit import hook_enabled

    if hook_enabled(config):
        expected.append(("UserPromptSubmit", ""))
    return expected


_UNVERIFIABLE = " — hook registration cannot be verified; every techne hook may be unregistered"


def _settings_shape_error(settings: object) -> str | None:
    """Why *settings* cannot be traversed to verify hook registration, or None.

    VALIDATES THE SHAPE THE TRAVERSAL ACTUALLY WALKS — five levels, not two. The
    first cut checked only that `settings` and `hooks` were objects; Prudence then
    measured 10 of 14 malformed shapes STILL raising AttributeError further down,
    including ``{"hooks": {"SessionStart": {...}}}`` — an object where an array
    belongs, i.e. the likeliest hand-edit slip. Those exceptions land in the
    session-start hook's ``except Exception`` and render a GREEN TICK with every
    hook dead, which is the exact failure techne#452 exists to kill.

    Rule of thumb this encodes: validate every level you are about to walk, not the
    first one that occurred to you. (Prudence, PR #457.)
    """
    if settings is None:
        return None  # absent file is a normal state; drift logic handles it
    if not isinstance(settings, dict):
        return (
            "settings.json is valid JSON but not an object "
            f"(got {type(settings).__name__}){_UNVERIFIABLE}"
        )
    hooks = settings.get("hooks", {})
    if not isinstance(hooks, dict):
        return (
            "settings.json's `hooks` key is not an object "
            f"(got {type(hooks).__name__}){_UNVERIFIABLE}"
        )
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            return (
                f"settings.json's `hooks.{event}` is not an array (got "
                f"{type(groups).__name__}){_UNVERIFIABLE}"
            )
        for group in groups:
            if not isinstance(group, dict):
                return (
                    f"settings.json has a non-object entry in `hooks.{event}` (got "
                    f"{type(group).__name__}){_UNVERIFIABLE}"
                )
            inner = group.get("hooks")
            if inner is None:
                continue  # legacy flat shape; _group_contains_techne handles it
            if not isinstance(inner, list):
                return (
                    f"settings.json has a non-array `hooks` inside a `hooks.{event}` "
                    f"group (got {type(inner).__name__}){_UNVERIFIABLE}"
                )
            for entry in inner:
                if not isinstance(entry, dict):
                    return (
                        f"settings.json has a non-object hook in `hooks.{event}` (got "
                        f"{type(entry).__name__}){_UNVERIFIABLE}"
                    )
    return None


def settings_unusable_reason(config: Config) -> str | None:
    """The single source of truth for "settings.json cannot be verified", or None.

    Exists so callers branch on the CONDITION rather than grepping prose. The banner
    previously decided its heading with ``any("cannot be verified" in w ...)``, which
    reaches across a module boundary into message wording: Prudence flipped it two
    ways — rewording a message here left the suite 56/56 green while the banner
    reverted to the mislabel, and because a drift warning embeds the `matcher` read
    from settings.json, a hook group literally named "cannot be verified" filed six
    genuine drift warnings under "settings.json unusable". User data must not steer
    control flow. (Prudence, PR #457.)
    """
    if config.platform != CLAUDE_CODE:
        return None
    try:
        settings = _load_json(SETTINGS_PATH)
    except RuntimeError as exc:
        return f"settings.json is unreadable ({exc}){_UNVERIFIABLE}"
    return _settings_shape_error(settings)


def check_hook_drift(config: Config) -> list[str]:
    """Report drift between config-enabled techne hooks and what's actually wired
    in settings.json. Returns human-readable warnings; empty list == in sync (techne#287).

    Catches the silent-no-op failure mode where a ``hooks.*`` flag is flipped in
    ``config.yaml`` but ``techne init`` was never re-run, so the hook is enabled in
    config yet absent from settings.json and never fires — with no other diagnostic.

    Comparison is COARSE: by ``(event, matcher)`` presence of a techne-referencing
    group (``_group_contains_techne``), NOT exact command match. Interpreter and
    launcher-path differences (a re-pinned shim, a moved home) must not false-positive;
    only genuinely missing or orphaned registrations are reported.
    """
    try:
        settings = _load_json(SETTINGS_PATH)
    except RuntimeError as exc:
        # Report it HERE rather than deferring to register/unregister. The old
        # comment reasoned that those "already surface it loudly with remediation",
        # which is true and beside the point: they run only at `techne init`, never
        # at session start and never from `techne status`. Returning [] meant a
        # corrupt settings.json rendered a CLEAN bill of health while every hook
        # was in an unknown state — a worse silence than the drift this function
        # exists to report. (techne#452; Prudence, PR #457.)
        return [
            f"settings.json is unreadable ({exc}) — hook registration cannot be "
            "verified; every techne hook may be unregistered"
        ]
    shape = _settings_shape_error(settings)
    if shape:
        return [shape]
    if settings is None:
        settings = {}
    hooks = settings.get("hooks", {})

    def _has_techne_group(event: str, matcher: str) -> bool:
        for g in hooks.get(event, []):
            if _matcher_of(g) == matcher and _group_contains_techne(g):
                return True
        return False

    expected = _expected_registrations(config)
    expected_set = set(expected)
    warnings: list[str] = []

    def _label(event: str, matcher: str) -> str:
        return f"{event}/{matcher}" if matcher else event

    # Missing: config enables it, settings.json has no techne group for it. This is
    # the reported incident — grep-assist ON in config, PreToolUse absent (techne#287).
    for event, matcher in expected:
        if not _has_techne_group(event, matcher):
            warnings.append(
                f"{_label(event, matcher)} hook enabled in config but NOT "
                f"registered in settings.json"
            )

    # Orphaned: a techne group wired for an (event, matcher) config no longer enables
    # (e.g. a flag flipped off without a re-init) — it will keep firing until re-init.
    for event, groups in hooks.items():
        for g in groups:
            matcher = _matcher_of(g)
            if _group_contains_techne(g) and (event, matcher) not in expected_set:
                warnings.append(
                    f"{_label(event, matcher)} techne hook registered in "
                    f"settings.json but not enabled in config"
                )

    return warnings


def register_mcp(config: Config):
    """Register the techne MCP server in Claude's MCP config.

    ROUTED THROUGH THE SAME LAUNCHER AS THE HOOKS (techne#370). This recorded a
    raw interpreter path, which is a pointer to a FILE rather than to an install —
    so it went stale on a reboot that cleared a /tmp venv, a worktree cleanup, or
    a pipx/uv reinstall landing elsewhere. The observed failure was split-brain
    and silent: the SessionStart badge rendered `techne ✅ live` from the hooks,
    which self-heal, while `claude mcp list` showed `✘ Failed to connect` and no
    `mcp__techne__*` tool existed for the whole session. The CLI, hooks and DB all
    worked; only the surface the agent talks through was dead.

    The launcher already solves exactly this for hooks — it stats the baked
    interpreter and fires the install-method-aware heal before exec'ing — so this
    reuses it rather than inventing a second mechanism. `/bin/sh <launcher>`
    rather than executing the launcher directly, matching `_hook_command`: it
    survives the exec bit being lost, which a copy across filesystems does.

    NOTE ON EXISTING INSTALLS: this only takes effect on the next `techne init`.
    A machine registered before this change keeps its raw path, which is why
    `check_mcp_registration` (core/checks.py) reports an unlaunchable command
    rather than leaving it to be discovered mid-session.
    """
    mcp_config = _load_json(MCP_CONFIG_PATH)
    if mcp_config is None:
        mcp_config = {}

    servers = mcp_config.setdefault("mcpServers", {})
    servers["techne"] = {
        "command": "/bin/sh",
        "args": [str(_launcher_path()), "-m", "techne.mcp_server"],
        "env": {},
    }

    _save_json(MCP_CONFIG_PATH, mcp_config)


def mcp_registration_problem(config: Config) -> str | None:
    """Why the recorded MCP launch command cannot run, or None.

    THE SINGLE SOURCE OF TRUTH for "is the MCP surface launchable", so callers
    branch on the CONDITION rather than re-deriving it — the same discipline
    `settings_unusable_reason` enforces for settings.json (PR #457).

    Deliberately checks the RECORDED command rather than what we would write
    today: the whole failure mode is a registration that has drifted from the
    install, so asking "what would I register now?" answers the wrong question.
    """
    if config.platform != CLAUDE_CODE:
        return None
    try:
        mcp_config = _load_json(MCP_CONFIG_PATH)
    except RuntimeError as exc:
        return f"{MCP_CONFIG_PATH.name} is unreadable ({exc})"
    if mcp_config is not None and not isinstance(mcp_config, dict):
        return f"{MCP_CONFIG_PATH.name} is not an object"

    if mcp_config is None:
        # ABSENT FILE IS NOT HEALTHY. An earlier cut returned None here, which
        # read as "the MCP surface is fine" for a machine that has no MCP config
        # at all — the false green this check exists to remove. Gated on the
        # launcher below rather than reported unconditionally, so a machine that
        # never ran `techne init` is not told off for it (the same
        # installed-or-not distinction the hook-drift block makes).
        return "no MCP config file, so techne is not registered as an MCP server"

    servers = mcp_config.get("mcpServers")
    if not isinstance(servers, dict) or "techne" not in servers:
        return "techne is not registered as an MCP server"
    entry = servers.get("techne")
    if not isinstance(entry, dict):
        return "the techne MCP entry is not an object"

    command = entry.get("command")
    if not isinstance(command, str) or not command:
        return "the techne MCP entry has no command"

    # The thing that actually gets executed. For the launcher form that is
    # /bin/sh (always present), so the script it is handed is what can go
    # missing; for a legacy raw-interpreter registration it is the interpreter.
    args = entry.get("args") or []
    target = Path(command)
    if command in ("/bin/sh", "sh", "/bin/bash", "bash") and args:
        target = Path(str(args[0]))
    if not target.exists():
        return f"the MCP launch target does not exist: {target}"
    return None


def unregister(config: Config):
    """Remove techne hooks and MCP registration."""
    # Remove hooks (handle both wrapped and legacy shapes). Uninstall must be
    # resilient: a corrupt settings.json shouldn't strand the user — _load_json
    # raises on it (correct for register, which must not clobber), but here we
    # warn and press on so the MCP-config cleanup below still runs (techne#166).
    try:
        settings = _load_json(SETTINGS_PATH)
    except RuntimeError as e:
        print(f"techne: skipping hook cleanup: {e}", file=sys.stderr)
        settings = None
    if settings:
        hooks = settings.get("hooks", {})
        for event in list(hooks.keys()):
            hooks[event] = [g for g in hooks[event] if not _group_contains_techne(g)]
            if not hooks[event]:
                del hooks[event]
        _save_json(SETTINGS_PATH, settings)

    # Remove the generated launcher so it doesn't orphan after uninstall.
    _launcher_path().unlink(missing_ok=True)

    # Remove MCP server
    try:
        mcp_config = _load_json(MCP_CONFIG_PATH)
    except RuntimeError as e:
        print(f"techne: skipping MCP cleanup: {e}", file=sys.stderr)
        mcp_config = None
    if mcp_config:
        servers = mcp_config.get("mcpServers", {})
        servers.pop("techne", None)
        _save_json(MCP_CONFIG_PATH, mcp_config)


def _load_json(path: Path) -> dict | None:
    """Load a JSON config. Returns None ONLY when the file genuinely does not exist
    (caller starts fresh). An EXISTING-but-unparseable file RAISES — returning None
    there would make register_hooks treat it as empty and OVERWRITE the user's real
    Claude Code settings with just ours (techne#166). Fail loud, lose nothing."""
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as e:
        raise RuntimeError(
            f"{path} exists but could not be read/parsed ({e}); refusing to overwrite it. "
            "Fix or remove the file, then re-run."
        ) from e


def auto_memory_enabled() -> bool:
    """Is Claude Code's own auto-memory on? Mirrors Claude Code's own order (read from
    the 2.1.281 binary, #1030 r1): CLAUDE_CODE_DISABLE_AUTO_MEMORY truthy -> off;
    explicitly falsy ("0", "false") -> FORCED ON, whatever settings say; unset ->
    settings.json `autoMemoryEnabled`, which defaults on."""
    env = os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY", "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return False
    if env in ("0", "false", "no", "off"):
        return True
    return (_load_json(SETTINGS_PATH) or {}).get("autoMemoryEnabled", True) is not False


def disable_auto_memory() -> None:
    """Set `autoMemoryEnabled: false` and change nothing else (techne#1023).

    settings.json is shared by every Claude Code session on the machine, so it is
    re-read immediately before the write and only this one key is set: a copy read
    earlier would silently revert another session's change (knowledge #1013).
    """
    data = _load_json(SETTINGS_PATH) or {}
    data["autoMemoryEnabled"] = False
    _save_json(SETTINGS_PATH, data)


def _save_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic write: a crash mid-write must never leave the file truncated/empty — the
    # next _load_json would then (now) raise, or pre-#166 silently wipe the user's
    # settings. Write a sibling temp then os.replace (POSIX-atomic rename). The pid
    # suffix keeps two racing writers (e.g. concurrent `techne init`) from sharing
    # one temp and interleaving bytes.
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)
