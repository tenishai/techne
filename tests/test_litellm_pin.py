"""LiteLLM is pinned exactly, and to one version, wherever techne asks for it.

litellm 1.107.0 shipped a credential stealer on PyPI (2026-10-21), so an open range
is a way in: any fresh install takes whatever is newest.
"""

import re
import tomllib
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def test_every_litellm_requirement_is_the_same_exact_pin():
    project = tomllib.loads(PYPROJECT.read_text())["project"]
    groups = {"dependencies": project["dependencies"], **project["optional-dependencies"]}
    found = {
        group: req
        for group, reqs in groups.items()
        for req in reqs
        if re.match(r"litellm(?![\w-])", req, re.I)
    }
    assert set(found) == {"llm", "dev"}
    assert len(set(found.values())) == 1, found
    assert re.fullmatch(r"litellm==\d+\.\d+\.\d+", found["llm"]), found
