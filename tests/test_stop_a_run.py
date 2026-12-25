"""Stop really stops a run, from every surface, and a refusal is not a success.

Before 2026-12-25 Ctrl+C was swallowed by the live prompt, the web page had no
Stop, and Telegram answered "Task cancelled." while the run carried on.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from shamsu.control.console import _read_choice, run_coroutine_blocking
from shamsu.control.runner import QueuedRunner
from shamsu.control.store import DENY, ControlStore
from shamsu.session.manager import SessionManager
from shamsu.tools.agent_tools import AgentToolRegistry
from tests.test_simple_chat import FakeClient, _loop, _text, _tool

SLOW = """import time
for n in range(300):
    with open("ticks.txt", "a") as out:
        out.write("x")
    time.sleep(0.1)
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("SHAMSU_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("SHAMSU_LEGACY_ROUTING", raising=False)
    root = tmp_path / "project"
    root.mkdir()
    (root / "slow.py").write_text(SLOW, encoding="utf-8")
    return root


def _wait(predicate, seconds: float = 60.0) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting"
        time.sleep(0.05)


def _assert_no_longer_ticking(project: Path) -> None:
    time.sleep(0.5)  # a write already under way may land
    before = (project / "ticks.txt").stat().st_size
    time.sleep(1.0)
    assert (project / "ticks.txt").stat().st_size == before
    assert before < 300


def _slow_turn():
    return [_tool("run_command", command="python slow.py"), _text("finished")]


def test_cancel_ends_the_turn_and_the_command_it_was_running(project: Path):
    loop = _loop(project, _slow_turn())
    events: list = []
    loop.emit = events.append

    def stop_when_running() -> None:
        _wait((project / "ticks.txt").exists)
        assert loop.cancel() is True

    stopper = threading.Thread(target=stop_when_running)
    stopper.start()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(loop.run("run the slow script"))
    stopper.join()

    _assert_no_longer_ticking(project)
    assert events[-1].kind == "turn.end"
    assert events[-1].data["status"] == "cancelled"
    assert not [event for event in events if event.kind == "error"]
    assert loop.cancel() is False


class _AllowAll:
    def approval_func(self, **_kwargs):
        return lambda _request: True


@pytest.fixture
def web(project: Path, tmp_path: Path):
    """The web runner on a real queue, with a scripted model."""
    store = ControlStore(tmp_path / "control.db")
    runner = QueuedRunner(store, broker=_AllowAll())  # type: ignore[arg-type]
    session = SessionManager(project).create_session("stop me").session_id
    yield runner, store, session
    runner.stop()


def _status(store: ControlStore, queue_id: int) -> str:
    with store._connect() as conn:
        row = conn.execute("SELECT status FROM queue WHERE queue_id = ?", (queue_id,)).fetchone()
    return str(row[0])


def test_stopping_a_web_run_leaves_the_queue_working(project: Path, web, monkeypatch):
    runner, store, session = web
    clients = iter([FakeClient(_slow_turn()), FakeClient([_text("second answer")])])
    monkeypatch.setattr(
        "shamsu.agents.chat_loop._default_ollama_client", lambda *_a, **_k: next(clients)
    )

    first = runner.submit(project, session, "run the slow script")
    second = runner.submit(project, session, "say hello")
    _wait((project / "ticks.txt").exists)

    assert runner.cancel(project, session) is True
    _wait(lambda: _status(store, second.queue_id) == "done")

    assert _status(store, first.queue_id) == "cancelled"
    assert runner.cancel(project, session) is False
    _assert_no_longer_ticking(project)


def test_a_web_run_that_stops_early_is_partial_not_an_error(project: Path, web, monkeypatch):
    """`stopped` and `incomplete` are not ledger outcomes, so recording one raised."""
    from shamsu.action_ledger.store import load_manifest

    runner, store, session = web
    monkeypatch.setattr(
        "shamsu.agents.chat_loop._default_ollama_client",
        lambda *_a, **_k: FakeClient([_text("half an ans")]),
    )
    monkeypatch.setattr(
        "shamsu.agents.simple_chat.SimpleChatLoop._hit_the_length_limit", lambda _self: True
    )

    queued = runner.submit(project, session, "write a plan")
    _wait(lambda: _status(store, queued.queue_id) in {"done", "cancelled"})

    assert _status(store, queued.queue_id) == "done"
    run_id = next((project / ".shamsu" / "runs").iterdir()).name
    assert load_manifest(project, run_id)["status"] == "partial"


def test_the_web_page_can_ask_for_a_stop(project: Path, monkeypatch):
    from shamsu.webui import api
    from shamsu.webui.server import WebPortal

    workspace = api.add_workspace(str(project))
    session = SessionManager(project).create_session("stop me").session_id
    portal = WebPortal(port=0)
    asked: list = []
    monkeypatch.setattr(
        portal.runner, "cancel", lambda path, name: asked.append((Path(path), name)) or True
    )
    portal.start()
    try:
        request = urllib.request.Request(
            f"{portal.base_url}/api/workspaces/{workspace['id']}/sessions/{session}/stop",
            data=b"{}",
            headers={"Content-Type": "application/json", "X-Shamsu-Token": portal.token},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            assert json.load(response) == {"stopped": True}
    finally:
        portal.stop()

    assert asked == [(project.resolve(), session)]


def test_cancel_from_telegram_stops_the_run(project: Path, monkeypatch):
    from shamsu.integrations.telegram import sessions

    monkeypatch.setattr(
        "shamsu.agents.chat_loop._default_ollama_client",
        lambda *_a, **_k: FakeClient(_slow_turn()),
    )
    logger = SessionManager(project).create_session("phone")
    gateway = sessions.LocalShamsuSessionGateway(project)
    progress = sessions.TelegramProgressReporter(
        notify=lambda _message: None, telegram_chat_id=1, session_logger=logger
    )
    answers: list[str] = []
    tools = AgentToolRegistry(project, approval_func=lambda _request: True)
    turn = threading.Thread(
        target=lambda: answers.append(
            gateway._run_simple("run the slow script", logger, tools, None, progress)
        )
    )
    turn.start()
    _wait((project / "ticks.txt").exists)

    assert gateway.cancel_current_run(logger.session_id) is True
    turn.join(timeout=30)

    assert answers and answers[0].startswith("Stopped.")
    assert gateway.cancel_current_run(logger.session_id) is False
    _assert_no_longer_ticking(project)


@pytest.mark.asyncio
async def test_ctrl_c_at_the_live_prompt_reaches_the_turn():
    from shamsu.agents.simple_feedback import FeedbackQueue, TaskQueue
    from shamsu.cli.live_console import LiveConsole

    interrupted = asyncio.Event()

    class Session:
        async def prompt_async(self, *_args, **_kwargs):
            raise KeyboardInterrupt

    live = LiveConsole(
        session_factory=lambda _toolbar: Session(),
        feedback=FeedbackQueue(),
        tasks=TaskQueue(),
        on_command=lambda _text: None,
        notify=lambda _text: None,
        prompt_is_active=lambda: False,
        on_interrupt=interrupted.set,
    )
    reader = asyncio.ensure_future(live.input_loop())
    try:
        await asyncio.wait_for(interrupted.wait(), timeout=5)
    finally:
        reader.cancel()


def test_ctrl_c_at_an_approval_means_no_and_stop():
    interrupted: list[bool] = []

    async def pressed() -> str:
        raise KeyboardInterrupt

    answer = asyncio.run(_read_choice(pressed, lambda: interrupted.append(True)))

    assert answer == DENY
    assert interrupted == [True]


def test_a_question_does_not_wait_for_a_reader_left_in_the_thread_pool():
    """prompt_toolkit leaves a thread waiting for the next key on Windows."""
    release = threading.Event()

    async def ask() -> str:
        asyncio.get_running_loop().run_in_executor(None, release.wait, 20)
        return "answered"

    started = time.monotonic()
    try:
        assert run_coroutine_blocking(ask) == "answered"
        assert time.monotonic() - started < 10
    finally:
        release.set()


def test_a_refused_step_is_not_reported_as_success(project: Path):
    tools = AgentToolRegistry(project, approval_func=lambda _request: False)
    loop = _loop(project, _slow_turn())
    loop.tools = tools
    loop._watch_approvals()
    events: list = []
    loop.emit = events.append

    asyncio.run(loop.run("run the slow script"))

    reply = next(m.content for m in loop.state.all_messages if m.role == "tool")
    assert "Not run: this command was not allowed." in reply
    assert events[-1].data["status"] == "incomplete"
    assert "1 step not allowed" in events[-1].text
    assert not (project / "ticks.txt").exists()
