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
        full = " ".join((*path, name))
        if isinstance(cmd, click.Group):
            # A group that runs on its own needs its own line: only options or a
            # comment may follow, or a subcommand's line would count.
            if cmd.invoke_without_command:
                yield full, r"(?=\s*$| +#| \[-)"
            yield from _commands(cmd, (*path, name))
        else:
            yield full, r"(?![\w-])"


def test_the_reference_lists_every_command():
    text = REFERENCE.read_text(encoding="utf-8")
    missing = [
        c
        for c, after in _commands(main, ("techne",))
        if not re.search(rf"^{re.escape(c)}{after}", text, re.M)
    ]
    assert not missing, f"add these to the CLI reference in docs/reference.md: {missing}"
