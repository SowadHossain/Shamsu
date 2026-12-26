"""A shell line is only as safe as its most dangerous part.

Both allowlists used to test how the line STARTED, so `git status & del x`
deleted a file with no question asked.
"""

from __future__ import annotations

import io

import pytest
from rich.console import Console

from shamsu.agents.simple_chat import command_needs_approval
from shamsu.safety.commands import (
    classify_command,
    command_may_write_workspace,
    split_shell_command,
)
from shamsu.tools.executor import DENIED_EXIT_CODE, CommandRunner
from shamsu.types import CommandRisk

MUST_ASK = [
    "git status & del keep.py",
    "git status && rm keep.py",
    "git status; rm keep.py",
    "git status || rm keep.py",
    "git status\ndel keep.py",
    "git status | xargs rm",
    "pytest --version & del keep.py",
    "npm run build & del keep.py",
    "python -m pytest -q && git push",
    "echo hi > keep.py",
    "echo hi >> keep.py",
    "type a.txt > keep.py",
    "cat < in.txt",
    "echo $(rm keep.py)",
    "echo `rm keep.py`",
    'echo "$(rm keep.py)"',
    'echo "unbalanced & del keep.py',
    "find . -name '*.py' -delete",
    "find . -exec rm {} +",
    "git diff --output=keep.py",
    "pytest-but-not-really",
    "npm run build:deploy",
    "git status 2>&1 & del keep.py",
]

MAY_RUN = [
    "git status",
    "git status --short",
    "git status && git diff",
    "pytest",
    "pytest tests/ -q",
    "python -m pytest -q 2>&1",
    "pytest -q 2>&1 | tail -20",
    'pytest -k "a and b"',
    'git log --format="%h | %s"',
    "npm run build",
]


@pytest.mark.parametrize("command", MUST_ASK)
def test_a_line_with_anything_unknown_in_it_asks(command):
    assert command_needs_approval(command)
    assert classify_command(command) != CommandRisk.SAFE


@pytest.mark.parametrize("command", MAY_RUN)
def test_harmless_lines_still_run_without_a_question(command):
    assert not command_needs_approval(command)


def test_a_blocked_command_stays_blocked_after_a_safe_one():
    assert classify_command("git status && sudo reboot") == CommandRisk.BLOCKED
    assert command_needs_approval("git status && sudo reboot")


def test_single_quotes_do_not_hide_an_operator_from_cmd_exe():
    """cmd.exe has no single-quoted strings, so the `&` really does separate."""
    line = "echo 'a & del keep.py'"
    assert len(split_shell_command(line, windows=True)) == 2
    assert len(split_shell_command(line, windows=False)) == 1
    assert split_shell_command("echo ^& del keep.py", windows=True) is None


@pytest.mark.parametrize(
    "command",
    [
        "python -c \"open('new.py','w').write('1')\"",
        "echo ok && python -c \"open('new.py','w').write('1')\"",
        "python3 -Bc \"open('new.py','w')\"",
        "py -3 -c \"open('new.py','w')\"",
        '".venv/Scripts/python.exe" -c "x"',
        "node -e \"require('fs').writeFileSync('a','b')\"",
        "node --eval \"1\"",
        "powershell -Command \"Set-Content a b\"",
        "echo code | python",
        "bash -c 'x > y'",
    ],
)
def test_a_read_only_request_refuses_inline_code(command):
    assert command_may_write_workspace(command)


@pytest.mark.parametrize(
    "command",
    [
        "python main.py",
        "python -m pytest -q",
        "python -m compileall --help",
        "node --check game.js",
        "node game.js",
        "npm test",
        "git status",
        "python --version",
    ],
)
def test_a_read_only_request_may_still_run_programs_and_tests(command):
    assert not command_may_write_workspace(command)


@pytest.fixture
def question(tmp_path):
    """What a person is asked before an unknown command runs."""
    asked = []
    runner = CommandRunner(tmp_path, approval_func=lambda request: asked.append(request) or False)
    code, _, _ = runner.run("git push origin main", tmp_path)
    assert code == DENIED_EXIT_CODE
    return asked[0]


def _in_the_terminal(record):
    from shamsu.control.console import render_request

    out = io.StringIO()
    render_request(record, Console(file=out, width=120))
    return out.getvalue()


def _in_the_plain_prompt(request):
    from shamsu.safety.approval import _render_request

    out = io.StringIO()
    _render_request(request, Console(file=out, width=120))
    return out.getvalue()


def _in_the_framed_terminal(record):
    from shamsu.cli.tui import approval_lines

    return approval_lines(record)


def _on_telegram(request):
    from shamsu.integrations.telegram.formatter import TelegramFormatter
    from shamsu.integrations.telegram.models import PendingApproval

    return TelegramFormatter().approval(PendingApproval(
        "a", "r", "s", 1, 1, request.action_type, request.description, request.risk_level,
        preview=request.preview,
    ))


@pytest.mark.parametrize(
    "screen", [_in_the_terminal, _in_the_plain_prompt, _in_the_framed_terminal, _on_telegram]
)
def test_every_screen_says_what_the_command_can_reach(screen, question):
    """The web page is checked in tests/test_web_service_browser.py."""
    text = screen(question)

    assert "git push origin main" in text
    assert "This command can reach files outside your project." in text
