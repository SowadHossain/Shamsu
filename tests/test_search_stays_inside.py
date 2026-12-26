"""A search must not read files outside the project through a link or `..`."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from shamsu.tools.agent_tools import AgentToolRegistry
from tests.test_simple_chat import _loop

SECRET = "TOP_SECRET_OUTSIDE"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_text(SECRET, encoding="utf-8")
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "src" / "here.txt").write_text("INSIDE_FILE", encoding="utf-8")
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(outside), str(root / "link"))
    else:
        (root / "link").symlink_to(outside, target_is_directory=True)
    assert (root / "link" / "private.txt").read_text(encoding="utf-8") == SECRET
    return root


def test_search_files_does_not_read_through_a_link(project: Path):
    tools = AgentToolRegistry(project, approval_func=lambda _r: True)

    leaked = tools.execute("grep_files", {"query": SECRET})
    found = tools.execute("grep_files", {"query": "INSIDE_FILE"})

    assert "private.txt" not in leaked.to_json()
    assert "here.txt" in found.to_json()


@pytest.mark.parametrize("pattern", ["link/*", "**/*.txt", "../outside/*", "src/../../outside/*"])
def test_find_files_does_not_list_what_is_outside(project: Path, pattern: str):
    result = _loop(project, [])._execute("find_files", {"pattern": pattern})

    assert "private.txt" not in result.to_json()


def test_find_files_still_finds_the_project(project: Path):
    result = _loop(project, [])._execute("find_files", {"pattern": "**/*.txt"})

    assert result.data["files"] == ["src/here.txt"]
