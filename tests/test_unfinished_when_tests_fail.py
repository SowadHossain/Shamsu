"""A turn that breaks the project's tests must not end as done.

It used to: the tests ran after the model's last word, the failure went into a
transcript nobody read again, and "Done. add() works." was shown as a success.
These run real pytest in a real folder; only the model is a stand-in.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from shamsu.action_ledger import ledger as ledger_module
from shamsu.agents import simple_chat
from shamsu.agents.simple_chat import NOT_FINISHED, SimpleChatLoop, SimpleChatResult
from shamsu.agents.simple_tests import read_suite_result
from shamsu.runtime import run_control
from shamsu.tools.agent_tools import AgentToolRegistry
from shamsu.types import RunStatus

# Different lengths on purpose: Python reuses its compiled copy of a file whose
# size and second of saving did not change, and a stand-in model is that fast.
GOOD = "def add(a, b):\n    return a + b\n"
BAD = "def add(a, b):\n    return a - b  # adds\n"
ALSO_BAD = "def add(a, b):\n    return a * b  # adds them\n"


class Model:
    """Says its lines in order, then repeats the last one."""

    def __init__(self, *turns):
        self.turns = list(turns)
        self.sent: list[list[dict]] = []

    async def chat(self, **kwargs):
        self.sent.append([dict(message) for message in kwargs["messages"]])
        return self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]


def says(text: str) -> dict:
    return {"message": {"content": text, "tool_calls": []}}


def writes(content: str, path: str = "calc.py") -> dict:
    call = {"function": {"name": "write_file", "arguments": {"filepath": path, "content": content}}}
    return {"message": {"content": "", "tool_calls": [call]}}


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8"
    )
    return tmp_path


def turn(project: Path, *turns, seconds: float | None = None, **kwargs):
    model = Model(*turns)
    events: list = []
    kwargs.setdefault("tools", AgentToolRegistry(project, approval_func=lambda _request: True))
    loop = SimpleChatLoop(
        project, client=model, emit=events.append, model_name="qwen3:8b", **kwargs
    )
    if seconds is not None:
        loop.turn_budget_seconds = seconds
    result = asyncio.run(loop.run("add an add function to calc.py"))
    return result, loop, model, events


def suite_runs(loop) -> list[dict]:
    return [
        json.loads(message.content)["data"]
        for message in loop.state.all_messages
        if message.name == "run_tests"
    ]


def ending(events):
    return next(event for event in events if event.kind == "turn.end")


def test_the_model_sees_the_failure_and_fixes_it(project):
    result, loop, model, events = turn(
        project, writes(BAD), says("Done. add() works."), writes(GOOD), says("Fixed the sign.")
    )

    assert result.final == "Fixed the sign."
    assert not result.tests_failed
    assert [run["tests"] for run in suite_runs(loop)] == ["failed", "passed"]
    assert ending(events).data["status"] == "done"
    assert "tests passed" in ending(events).text
    asked = "\n".join(str(message.get("content")) for message in model.sent[2])
    assert "test_calc.py::test_add" in asked, "it must be told WHICH test"
    assert "assert -1 == 5" in asked, "and shown why it failed"


def test_a_failure_that_never_goes_away_is_not_reported_as_done(project):
    result, loop, model, events = turn(
        project,
        writes(BAD), says("Done. add() works."),
        writes(ALSO_BAD), says("Now it works."),
        writes(BAD), says("It works now, promise."),
    )

    assert result.final.startswith(NOT_FINISHED)
    assert "test_calc.py::test_add" in result.final
    assert "It works now, promise." in result.final, "the model's account is kept"
    assert len(suite_runs(loop)) == 3, "the first run and two repairs"
    assert len(model.sent) == 6, "it must not be asked a third time"
    assert ending(events).data["status"] == "incomplete"
    assert ending(events).text.startswith("not finished after")
    assert "1 test failing" in ending(events).text


def test_a_model_that_changes_nothing_does_not_rerun_the_tests(project):
    result, loop, model, _ = turn(project, writes(BAD), says("Done."))

    assert result.final.startswith(NOT_FINISHED)
    assert len(suite_runs(loop)) == 1
    assert len(model.sent) == 4


def test_a_fix_in_the_second_try_counts(project):
    result, loop, _, _ = turn(
        project, writes(BAD), says("Done."), says("It is right."), writes(GOOD), says("Fixed.")
    )

    assert result.final == "Fixed."
    assert [run["tests"] for run in suite_runs(loop)] == ["failed", "passed"]


def test_no_steps_left_still_says_not_finished(project):
    result, _, model, events = turn(project, writes(BAD), says("Done."), max_rounds=2)

    assert result.final.startswith(NOT_FINISHED)
    assert len(model.sent) == 2
    assert ending(events).data["status"] == "incomplete"


def test_running_out_of_steps_while_repairing_names_the_failure(project):
    result, _, _, _ = turn(
        project, writes(BAD), says("Done."), writes(ALSO_BAD), max_rounds=3
    )

    assert result.stopped and result.tests_failed
    assert result.final.startswith("I stopped after 3 steps")
    assert "test_calc.py::test_add" in result.final


def test_the_time_limit_is_not_extended_for_repairs(project):
    slow = (project / "test_calc.py").read_text(encoding="utf-8").replace(
        "    assert", "    import time\n    time.sleep(4)\n    assert"
    )
    (project / "test_calc.py").write_text(slow, encoding="utf-8")
    result, _, model, _ = turn(project, writes(BAD), says("Done."), seconds=3)

    assert result.tests_failed or result.stopped
    assert len(model.sent) <= 2, "the tests used up the time; no repair may start"


def test_a_reasoning_only_answer_is_tested_too(project):
    thought = {"message": {"content": "", "thinking": "add() is written.", "tool_calls": []}}
    result, loop, _, _ = turn(project, writes(BAD), thought)

    assert suite_runs(loop)
    assert result.final.startswith(NOT_FINISHED)


def test_the_next_message_starts_clean(project):
    """One failed turn must not label the answer to an unrelated question."""
    _, loop, model, _ = turn(project, writes(BAD), says("Done."))
    model.turns = [says("It is a small calculator.")]

    result = asyncio.run(loop.run("what is this project?"))

    assert result.final == "It is a small calculator."
    assert not result.tests_failed


def test_a_project_without_tests_is_not_called_unfinished(tmp_path):
    result, _, _, events = turn(tmp_path, writes(BAD), says("Done."))

    assert result.final == "Done."
    assert ending(events).data["status"] == "done"
    assert "test" not in ending(events).text


def test_an_empty_suite_is_not_a_failing_one(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    result, _, model, events = turn(tmp_path, writes(BAD), says("Done."))

    assert result.final == "Done."
    assert len(model.sent) == 2, "nothing to repair"
    assert "tests not run: there are no tests to run yet" in ending(events).text


def test_the_setting_that_turns_it_off_still_does(project, monkeypatch):
    monkeypatch.setenv("SHAMSU_AUTO_TEST", "0")
    result, loop, _, _ = turn(project, writes(BAD), says("Done."))

    assert result.final == "Done."
    assert not suite_runs(loop)


# --- every surface agrees ----------------------------------------------------


def test_a_script_gets_a_failing_exit_code(project, monkeypatch, capsys):
    from shamsu.cli.noninteractive import run_cli
    from shamsu.cli.repl import parse_args

    model = Model(writes(BAD), says("Done. add() works."))
    monkeypatch.setattr("shamsu.agents.chat_loop._default_ollama_client", lambda *a, **k: model)
    code = run_cli(parse_args([
        "run", "--workspace", str(project), "--prompt", "add an add function to calc.py",
        "--output", "json", "--approval", "allow",
    ]))

    payload = json.loads(capsys.readouterr().out)
    assert code != 0
    assert "Not finished" in json.dumps(payload)


def test_a_later_good_command_does_not_hide_the_failure(project):
    """The run's outcome looked only at the LAST command, so any `echo` after a
    failing suite made it a success."""
    ledger = ledger_module.start_run(project, "add an add function")
    command = {"function": {"name": "run_command", "arguments": {"command": "python --version"}}}
    result, _, _, _ = turn(
        project,
        writes(BAD), says("Done."),
        {"message": {"content": "", "tool_calls": [command]}},
        says("Done."),
        max_rounds=3,
        tools=simple_chat.build_simple_tools(
            project, main_loop=None, console_approval=lambda _request: True, action_ledger=ledger
        ),
        action_ledger=ledger,
    )

    assert result.tests_failed
    assert ledger.evidence_outcome() == "failed"


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (SimpleChatResult(final="Done."), RunStatus.COMPLETED),
        (SimpleChatResult(final=f"{NOT_FINISHED}\n\n- t", tests_failed=True), RunStatus.FAILED),
    ],
)
def test_telegram_records_what_really_happened(tmp_path, monkeypatch, result, expected):
    from shamsu.integrations.telegram import sessions
    from shamsu.integrations.telegram.models import TelegramInboundMetadata

    class Loop:
        def __init__(self, *args, **kwargs):
            pass

        def cancel(self):
            return False

        async def run(self, text):
            return result

    recorded, progress = [], []
    monkeypatch.setattr(simple_chat, "SimpleChatLoop", Loop)
    monkeypatch.setattr(
        run_control, "complete_run", lambda _id, status, _message="": recorded.append(status)
    )
    monkeypatch.setattr(
        sessions.TelegramProgressReporter, "done", lambda _self, message: progress.append(message)
    )
    gateway = sessions.LocalShamsuSessionGateway(tmp_path)
    answer = asyncio.run(gateway.route_user_message(
        "add it",
        metadata=TelegramInboundMetadata(
            source="telegram", telegram_user_id=1, telegram_chat_id=1, telegram_message_id=1,
            session_id=gateway.ensure_default_session(), timestamp="2026-12-27T00:00:00Z",
        ),
    ))

    assert answer.text == result.final
    assert recorded == [expected]
    assert ("still fail" in progress[-1]) is result.tests_failed


# --- reading a runner's output ----------------------------------------------


@pytest.mark.parametrize(
    ("command", "output", "names"),
    [
        ("python -m pytest -q", "FAILED tests/test_a.py::test_x[1-2] - assert 1 == 2\n"
         "ERROR tests/test_b.py - ImportError", ("tests/test_a.py::test_x[1-2]", "tests/test_b.py")),
        ("cargo test", "test math::adds ... FAILED\ntest math::ok ... ok", ("math::adds",)),
        ("go test ./...", "--- FAIL: TestAdd (0.00s)\n    a_test.go:5: no", ("TestAdd",)),
        ("npm test", "  \x1b[1m\u25cf calc \u203a adds\x1b[22m\n", ("calc \u203a adds",)),
        ("npm test", " FAIL  src/a.test.ts > adds\n", ("src/a.test.ts > adds",)),
        ("npm test", "\u2716 adds (1.2ms)\n\u2716 failing tests:\n", ("adds",)),
        ("npm test", "not ok 2 - adds\nok 3 - other", ("adds",)),
        ("make test", "something broke", ()),
    ],
)
def test_failing_tests_are_named(command, output, names):
    report = read_suite_result(command, False, 1, output)

    assert (report.state, report.failing) == ("failed", names)


@pytest.mark.parametrize(
    ("command", "code", "stderr"),
    [
        ("python -m pytest -q", 1, "python.exe: No module named pytest"),
        ("npm test", 1, "'jest' is not recognized as an internal or external command,"),
        ("npm test", 1, "sh: 1: vitest: not found"),
        ("npm test", 1, "sh: vitest: command not found"),
        ("cargo test", 127, ""),
        ("npm test", 124, "Command timed out"),
        ("go test ./...", 125, "Command denied by user"),
        ("python -m pytest -q", 5, ""),
        ("npm test", None, ""),
    ],
)
def test_a_suite_that_could_not_run_says_nothing_about_the_code(command, code, stderr):
    report = read_suite_result(command, False, code, "", stderr)

    assert report.state == "not_run"
    assert report.reason


def test_a_missing_module_in_the_project_is_still_a_failure():
    report = read_suite_result(
        "python -m pytest -q", False, 2,
        "ERROR test_calc.py\nModuleNotFoundError: No module named 'calc'",
    )

    assert report.state == "failed"


def test_a_file_the_tests_could_not_find_is_a_failure_not_a_missing_runner():
    assert read_suite_result("make test", False, 2, "config.json: not found").state == "failed"


def test_long_output_keeps_the_end():
    report = read_suite_result("make test", False, 2, "noise\n" * 5000 + "the real reason")

    assert report.output.endswith("the real reason")
    assert len(report.output) < 3100
