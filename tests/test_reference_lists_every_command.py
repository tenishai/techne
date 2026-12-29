"""docs/reference.md promises every command, so a new one must be added there."""

import re
from pathlib import Path

import click

from techne.cli import main

REFERENCE = Path(__file__).resolve().parents[1] / "docs" / "reference.md"


def _commands(group: click.Group, path: tuple[str, ...]):
    for name, cmd in group.commands.items():
        if cmd.hidden:
            continue
        if isinstance(cmd, click.Group):
            yield from _commands(cmd, (*path, name))
        else:
            yield " ".join((*path, name))


def test_the_reference_lists_every_command():
    text = REFERENCE.read_text(encoding="utf-8")
    missing = [
        c
        for c in _commands(main, ("techne",))
        if not re.search(rf"^{re.escape(c)}(?![\w-])", text, re.M)
    ]
    assert not missing, f"add these to the CLI reference in docs/reference.md: {missing}"
