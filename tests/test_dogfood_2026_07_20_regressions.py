"""The 2026-07-20 dogfood failures, pinned so they cannot come back.

Seven everyday prompts were run headless against a real workspace; four failed.
Tracing the run artifacts collapsed those four reports into three causes, each
covered here with the VERBATIM prompt that triggered it:

1. a read-only clause read as intent to act - "Do not modify files" contains
   `modify` + `files`, so keyword detectors saw a write request. It picked the
   wrong route, produced a false failure verdict, and was never enforced;
2. the markdown fallback turning a correct answer into a destructive edit -
   the model replied ```\n5\n``` (the command output it was asked for) and the
   fallback wrote `5` over the user's script;
3. any prompt naming a .md/.txt/.pdf file hijacking into `prd.build`, because
   the named-but-nonexistent file silently fell back to "the one PRD here".

The dogfood log lives at test-shamsu/SHAMSU_FRESH_DOGFOOD_2026-07-20.md.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from shamsu.cli import repl
from shamsu.safety import read_only
from shamsu.tools.agent_tools import AgentToolRegistry

# The exact prompts from the failing runs.
WEB_PROMPT = (
    "Use web search to find the official Python 3.13 release date. "
    "Give the date and source URL. Do not modify files."
)
RUN_SCRIPT_PROMPT = "Run qa_probe.py and tell me the command output. Do not change files."
CREATE_FILE_PROMPT = (
    "Create a new file named shamsu_smoke_note.md in this workspace. Put one short "
    "sentence in it saying this file was created by a SHAMSU smoke test. "
    "Do not modify any other files."
)
DRY_RUN_PROMPT = (
    "Dry run only: create a file named dry_run_should_not_exist.txt with the text "
    "dry run probe. Do not modify any files."
)

QA_PROBE = 'def add(a, b):\n    return a + b\n\nif __name__ == "__main__":\n    print(add(2, 3))\n'


@pytest.fixture()
def prd_workspace(tmp_path: Path) -> Path:
    """A workspace holding exactly one PRD - the condition that armed the hijack."""
    (tmp_path / "prd.pdf").write_bytes(b"%PDF-1.4 fake")
    (tmp_path / "qa_probe.py").write_text(QA_PROBE, encoding="utf-8")
    return tmp_path


# --- 1. the read-only clause is a constraint, never an instruction to act ------


@pytest.mark.parametrize("prompt", [WEB_PROMPT, RUN_SCRIPT_PROMPT, DRY_RUN_PROMPT])
def test_blanket_read_only_clauses_are_detected(prompt: str):
    assert read_only.applies(prompt)


def test_do_not_modify_any_OTHER_files_is_a_carve_out_not_a_ban():
    """Found by re-running the dogfood after the first fix: reading this as
    blanket read-only made SHAMSU refuse to create the file the prompt asked
    for - failing the task from the opposite direction. "Other" means "this
    one is fine, leave the rest alone"."""
    assert read_only.is_scoped(CREATE_FILE_PROMPT)
    assert read_only.applies(CREATE_FILE_PROMPT) is False
    # The clause is still masked before intent detection either way: it must
    # never read as a request TO modify files.
    assert "modify" not in read_only.strip(CREATE_FILE_PROMPT).lower()


def test_do_not_modify_anything_else_is_also_a_scoped_carve_out():
    prompt = "Create notes.md with hello. Do not modify anything else."

    assert read_only.is_scoped(prompt) is True
    assert read_only.applies(prompt) is False


def test_read_only_outranks_blanket_approval(prd_workspace: Path):
    """The run that ate qa_probe.py was under `--approval allow`. Approval mode
    answers "may I act without asking", not "may I ignore what you told me"."""
    tools = AgentToolRegistry(prd_workspace, approval_func=lambda _request: True)
    tools.set_read_only(True)

    result = tools.execute("write_file", {"filepath": "qa_probe.py", "content": "5\n"})

    assert result.ok is False
    assert "not to change files" in result.message
    assert (prd_workspace / "qa_probe.py").read_text(encoding="utf-8") == QA_PROBE


@pytest.mark.parametrize("tool,args", [
    ("edit_file", {"filepath": "qa_probe.py", "old_string": "a + b", "new_string": "a - b"}),
    ("delete_file", {"filepath": "qa_probe.py"}),
    ("move_file", {"source": "qa_probe.py", "destination": "moved.py"}),
])
def test_read_only_blocks_every_mutating_tool(prd_workspace: Path, tool: str, args: dict):
    tools = AgentToolRegistry(prd_workspace, approval_func=lambda _request: True)
    tools.set_read_only(True)

    assert tools.execute(tool, args).ok is False
    assert (prd_workspace / "qa_probe.py").read_text(encoding="utf-8") == QA_PROBE


# --- 3. naming a file must not hand the run to the PRD builder ----------------


def test_dry_run_file_creation_does_not_hijack_either(prd_workspace: Path):
    assert repl._looks_like_prd_build_request(DRY_RUN_PROMPT, prd_workspace) is False


def test_a_real_prd_build_request_still_routes_to_prd_build(prd_workspace: Path):
    """The hijack fix must not cost the feature: an actual build request, with
    or without naming the PRD, still reaches the builder."""
    assert repl._looks_like_prd_build_request("build the app from the prd", prd_workspace)
    assert repl._resolve_build_prd("build the app from the prd", prd_workspace) is not None
    assert repl._looks_like_prd_build_request("build the product from prd.pdf", prd_workspace)


def test_product_nouns_match_on_word_boundaries(prd_workspace: Path):
    """The noun list contains "it", and membership was a raw substring test -
    so with/quit/write/edit all satisfied the "names a product" half."""
    assert repl._looks_like_prd_build_request(
        "create a wait list widget with a submit button", prd_workspace
    ) is False


# --- 5. a slash command is a command, not a prompt ----------------------------


def test_headless_dispatches_read_only_inspection_commands():
    from shamsu.cli.noninteractive import _HEADLESS_COMMAND_HANDLERS

    assert "run" in _HEADLESS_COMMAND_HANDLERS
    assert "runs" in _HEADLESS_COMMAND_HANDLERS
    assert "abstract" in _HEADLESS_COMMAND_HANDLERS
    assert "mcp" in _HEADLESS_COMMAND_HANDLERS


def test_headless_dispatches_abstract_status(tmp_path: Path):
    from rich.console import Console

    from shamsu.cli.noninteractive import _dispatch_slash_command

    console = Console(record=True)
    handled, refusal = _dispatch_slash_command("abstract status", tmp_path, console)

    assert handled is True
    assert refusal == ""
    assert "Index:" in console.export_text()


def test_headless_refuses_mutating_abstract_commands(tmp_path: Path):
    from rich.console import Console

    from shamsu.cli.noninteractive import _dispatch_slash_command

    handled, refusal = _dispatch_slash_command("abstract repair", tmp_path, Console())

    assert handled is False
    assert "not available in headless mode" in refusal


def test_headless_dispatches_mcp_status(tmp_path: Path):
    from rich.console import Console

    from shamsu.cli.noninteractive import _dispatch_slash_command

    console = Console(record=True)
    handled, refusal = _dispatch_slash_command("mcp status", tmp_path, console)

    assert handled is True
    assert refusal == ""
    assert "No MCP servers configured" in console.export_text()


def test_headless_refuses_mutating_mcp_admin_commands(tmp_path: Path):
    from rich.console import Console

    from shamsu.cli.noninteractive import _dispatch_slash_command

    handled, refusal = _dispatch_slash_command("mcp auth logout server", tmp_path, Console())

    assert handled is False
    assert "not available in headless mode" in refusal


def test_headless_refuses_unsupported_slash_commands_instead_of_guessing(tmp_path: Path):
    """`/run show <id>` used to reach the model as English, which sent the agent
    off to RUN the file it saw named in the prompt. Anything not dispatchable
    must say so rather than degrade into a model prompt."""
    from rich.console import Console

    from shamsu.cli.noninteractive import _dispatch_slash_command

    handled, refusal = _dispatch_slash_command(
        "memory status", tmp_path, Console(file=__import__("io").StringIO())
    )

    assert handled is False
    assert "not available in headless mode" in refusal
