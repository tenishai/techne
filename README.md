# techne

**Memory for AI agents: one local file, no API key, no extra model.**

[![CI](https://github.com/tenishai/techne/actions/workflows/test.yml/badge.svg)](https://github.com/tenishai/techne/actions/workflows/test.yml)
[![PyPI](https://img.shields.io/pypi/v/tenish-techne)](https://pypi.org/project/tenish-techne/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/tenishai/techne/blob/main/LICENSE)

> **Status: alpha.** It is in daily use, and settings and commands can still change between releases.
> The [changelog](https://github.com/tenishai/techne/blob/main/CHANGELOG.md) says what to do on each upgrade.

*Technē* (τέχνη) is the Greek word for craft: what you know from doing. techne gives an agent that kind
of memory. It records what the agent did, what it learned and who it works with, and hands the parts
that matter back in the next session.

![Each session, techne records what the agent does, the agent's own model turns that into knowledge, and the next session starts with what matters.](https://raw.githubusercontent.com/tenishai/techne/main/docs/images/techne-loop.svg)

> **Part of [Tenish](https://tenish.ai).** techne runs on its own. To run agents with every piece wired
> together, install [bento](https://github.com/tenishai/bento) (one container, on your computer) or
> [stack](https://github.com/tenishai/stack) (your cluster).

## What it does

- **Remembers by itself.** In Claude Code, hooks record each session and bring matching memories back
  as you type. You don't have to ask it to save anything.
- **Stays on your machine.** Personal memory is one SQLite file, `~/.techne/techne.db`. You can open it
  with `sqlite3`, back it up and delete it.
- **Uses the model you already run.** Turning sessions into lasting knowledge, merging duplicates and
  checking claims are done by the agent itself.
- **Knows more than your sessions.** Ask for team knowledge, your documents, patterns worth borrowing
  or the shape of your code, each by name.
- **Says where an answer came from.** Every answer names the store it used, and marks memories that
  may be out of date.

## Install

You need Python 3.11 or later, git and [pipx](https://pipx.pypa.io).

```bash
pipx install "tenish-techne[recommended]"
pipx ensurepath                  # then open a new shell
techne init                      # makes the store, and sets up Claude Code's hooks and MCP server
```

The PyPI name is **`tenish-techne`**; the package called `techne` is a different project.
[Installing techne](https://github.com/tenishai/techne/blob/main/docs/install.md) covers other setups, the
optional extras, the container image and what to run after an upgrade.

## Quick start

Restart Claude Code after `techne init` and work as usual. Then look at what it kept:

```bash
techne status                    # sessions, threads, and whether the hooks are in place
techne history --days 7          # recent sessions and what each was about
techne search "auth migration"   # search everything
techne doctor                    # is each part working?
```

Using another agent? Any MCP client can start the server with `python -m techne.mcp_server`, using the
Python techne is installed in, and a Python program can
[use techne as a library](https://github.com/tenishai/techne/blob/main/docs/reference.md#quick-start--library-use).

## Documentation

| | |
|---|---|
| [Welcome](https://github.com/tenishai/techne/blob/main/docs/welcome.md) | Start here: what you get and what to turn on |
| [The four functions](https://github.com/tenishai/techne/blob/main/docs/four-functions.md) | Which store answers which question |
| [Reference](https://github.com/tenishai/techne/blob/main/docs/reference.md) | Every command, the Python library, ways to extend it |
| [Configuration](https://github.com/tenishai/techne/blob/main/docs/configuration.md) | The settings, models, what redaction misses |
| [MCP tools](https://github.com/tenishai/techne/blob/main/docs/mcp-tools.md) | Every tool an agent can call |
| [Operator guide](https://github.com/tenishai/techne/blob/main/docs/operator-guide.md) | Running it daily, or on several machines |
| [Contributing](https://github.com/tenishai/techne/blob/main/CONTRIBUTING.md) | Setup, sign-off, the policy on AI tools |

**For AI agents:** run `techne guide` for the guides that ship with techne, or call the `techne_guide`
tool. Working on techne's own code? Read [AGENTS.md](https://github.com/tenishai/techne/blob/main/AGENTS.md).

Questions: [SUPPORT.md](https://github.com/tenishai/techne/blob/main/SUPPORT.md). Security problems: [SECURITY.md](https://github.com/tenishai/techne/blob/main/SECURITY.md).

## License

MIT. Copyright (c) 2026 tenish and the techne contributors. See [LICENSE](https://github.com/tenishai/techne/blob/main/LICENSE).
