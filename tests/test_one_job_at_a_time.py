"""One job at a time on this computer, whichever screen started it.

Only the web page used to wait. A message from the terminal, Telegram or a
script started at once, next to whatever was running, in the same files.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from rich.console import Console

from shamsu.control import slot as slot_module
from shamsu.control.slot import JobSlot, job_slot
from shamsu.control.store import MACHINE_LEASE_KEY, ControlStore
from shamsu.integrations.telegram.models import TelegramInboundMetadata
from shamsu.integrations.telegram.sessions import LocalShamsuSessionGateway
from shamsu.session.manager import SessionManager

REPO = Path(__file__).resolve().parents[1]


def _until(ready, what: str, seconds: float = 60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        found = ready()
        if found:
            return found
        time.sleep(0.05)
    raise AssertionError(f"never happened: {what}")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "shop"
    folder.mkdir()
    return folder


@pytest.fixture(autouse=True)
def quick_polls(monkeypatch):
    monkeypatch.setattr(slot_module, "POLL_SECONDS", 0.02)


# --- real processes ----------------------------------------------------------


class ModelServer:
    """Speaks enough Ollama to answer, and counts who is asking at once."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.answering = self.most_at_once = 0
        self.hold = threading.Event()
        lock, server = threading.Lock(), self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _send(self, payload):
                body = json.dumps(payload).encode() + b"\n"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._send({"models": [], "version": "0"})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                if self.path != "/api/chat":
                    self._send({})
                    return
                with lock:
                    server.asked.append(body["messages"][-1]["content"])
                    server.answering += 1
                    server.most_at_once = max(server.most_at_once, server.answering)
                server.hold.wait(60)
                with lock:
                    server.answering -= 1
                try:
                    self._send({"message": {"role": "assistant", "content": "All good."}, "done": True,
                                "done_reason": "stop"})
                except OSError:
                    pass  # that Shamsu was killed

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()


@pytest.fixture
def model():
    server = ModelServer()
    yield server
    server.hold.set()
    server.http.shutdown()
    server.http.server_close()


@pytest.fixture
def shamsu(model, tmp_path):
    started = []

    def run(folder: Path, prompt: str, timeout: int = 90) -> subprocess.Popen:
        said = tmp_path / f"said-{len(started)}.txt"
        env = {**os.environ, "SHAMSU_OLLAMA_BASE_URL": model.url, "PYTHONPATH": str(REPO),
               "PYTHONUTF8": "1"}
        with said.open("w", encoding="utf-8") as stream:
            process = subprocess.Popen(
                [sys.executable, "-m", "shamsu.cli.repl", "run", "--workspace", str(folder),
                 "--prompt", prompt, "--output", "json", "--timeout", str(timeout)],
                stdout=subprocess.PIPE, stderr=stream, stdin=subprocess.DEVNULL, env=env, text=True,
                encoding="utf-8",
            )
        process.said = lambda: said.read_text(encoding="utf-8")
        started.append(process)
        return process

    yield run
    for process in started:
        if process.poll() is None:
            process.kill()
        process.communicate()


def test_two_shamsus_take_turns(shamsu, model, project, tmp_path):
    """In different projects too: there is one model for both."""
    other = tmp_path / "blog"
    other.mkdir()
    first = shamsu(project, "first job")
    _until(lambda: model.asked, "the first job reached the model")
    second = shamsu(other, "second job")
    _until(lambda: "Waiting: a script is running a job." in second.said(), "the second waits")
    assert model.most_at_once == 1 and len(model.asked) == 1

    model.hold.set()
    results = [json.loads(process.communicate(timeout=60)[0]) for process in (first, second)]

    assert [result["final_response"] for result in results] == ["All good.", "All good."]
    assert model.most_at_once == 1


def test_a_killed_shamsu_does_not_block_the_next_one(shamsu, model, project):
    first = shamsu(project, "first job")
    _until(lambda: model.asked, "the first job reached the model")
    second = shamsu(project, "second job")
    _until(lambda: "Waiting" in second.said(), "the second waits")

    first.kill()
    first.wait()
    _until(lambda: len(model.asked) == 2, "the second job started", seconds=20)
    model.hold.set()

    assert json.loads(second.communicate(timeout=60)[0])["final_response"] == "All good."


def test_a_script_that_waited_too_long_says_what_it_waited_for(shamsu, model, project):
    shamsu(project, "first job")
    _until(lambda: model.asked, "the first job reached the model")
    second = shamsu(project, "second job", timeout=3)

    result = json.loads(second.communicate(timeout=60)[0])

    assert result["status"] == "timed_out"
    assert "Waiting: a script is running a job." in result["error"]
    assert len(model.asked) == 1


# --- one process ---------------------------------------------------------------


def _machine(store: ControlStore):
    return store.lease_holder(MACHINE_LEASE_KEY, MACHINE_LEASE_KEY)


def test_two_threads_of_one_process_do_not_share_the_slot(project):
    """The leases go by process, and the terminal can host Telegram."""
    first, second = JobSlot("cli", project, "a"), JobSlot("telegram", project, "a")

    assert first.take() and not second.take()
    second.release()
    assert _machine(first.store), "letting go of nothing must not free the other job"
    first.release()
    assert second.take()
    second.release()


def test_a_chat_that_is_busy_does_not_leave_the_computer_locked(project):
    store = ControlStore()
    with store._connect(write=True) as conn:
        conn.execute(
            "INSERT INTO leases VALUES (?, 'a', ?, 'web', ?)",
            (str(project.resolve()), os.getppid(), "2999-01-01T00:00:00+00:00"),
        )
    slot = JobSlot("cli", project, "a")

    assert not slot.take()
    assert slot.holder() == "the web page"
    assert _machine(store) is None


def _taken_by_another_process(store: ControlStore) -> None:
    with store._connect(write=True) as conn:
        conn.execute("UPDATE leases SET owner_pid = ?", (os.getppid(),))


def test_a_job_that_lost_its_place_is_stopped(project, monkeypatch):
    """A laptop that sleeps misses its heartbeats, and another Shamsu starts."""
    monkeypatch.setattr(slot_module, "LEASE_HEARTBEAT_SECONDS", 0.05)
    said: list[str] = []

    async def job():
        async with job_slot("cli", project, "a", said.append):
            _taken_by_another_process(ControlStore())
            await asyncio.sleep(10)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(job())
    assert said == [slot_module.LOST]
    assert _machine(ControlStore()), "the job that took over keeps its place"


def test_a_missed_heartbeat_alone_stops_nothing(project, monkeypatch):
    monkeypatch.setattr(slot_module, "LEASE_HEARTBEAT_SECONDS", 0.05)
    slot = JobSlot("cli", project, "a")
    assert slot.take()
    slot.store.release_lease(MACHINE_LEASE_KEY, MACHINE_LEASE_KEY)

    _until(lambda: _machine(slot.store), "it took its place back", seconds=5)
    assert not slot.lost
    slot.release()


def test_a_job_inside_a_job_does_not_wait_for_itself(project):
    async def job():
        async with job_slot("cli", project, "a", print):
            async with job_slot("cli", project, "a", print):
                pass
            assert _machine(ControlStore()), "the inner one must not let go"

    asyncio.run(asyncio.wait_for(job(), 5))
    assert _machine(ControlStore()) is None


# --- terminal and Telegram -------------------------------------------------------


class Talker:
    async def chat(self, **_kwargs):
        return {"message": {"content": "All good.", "tool_calls": []}}


@pytest.fixture
def talker(monkeypatch):
    monkeypatch.setattr("shamsu.agents.chat_loop._default_ollama_client", lambda *_a, **_k: Talker())


def _terminal(project: Path, console: Console, session) -> None:
    from shamsu.cli.repl import _run_simple_chat

    asyncio.run(_run_simple_chat("hello there", project, console, session))


def test_the_terminal_says_what_it_waits_for_then_answers(project, talker):
    session = SessionManager(project).create_session()
    out = io.StringIO()
    web = JobSlot("web")
    assert web.take()
    turn = threading.Thread(target=_terminal, args=(project, Console(file=out, width=100), session))
    turn.start()
    _until(lambda: "Waiting: the web page is running a job." in out.getvalue(), "it says so")
    assert "Ctrl+C" in out.getvalue() and "All good." not in out.getvalue()

    web.release()
    turn.join(30)

    assert "All good." in out.getvalue()
    assert _machine(web.store) is None


def test_cancelling_while_waiting_leaves_nothing_behind(project, talker):
    from shamsu.cli.repl import _run_simple_chat

    session = SessionManager(project).create_session()
    out = io.StringIO()
    web = JobSlot("web")
    assert web.take()

    async def cancelled():
        turn = asyncio.ensure_future(
            _run_simple_chat("hello there", project, Console(file=out), session)
        )
        while "Waiting" not in out.getvalue():
            await asyncio.sleep(0.02)
        turn.cancel()
        await turn

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cancelled())
    assert _machine(web.store).owner_surface == "web"
    web.release()
    _terminal(project, Console(file=out), session)
    assert "All good." in out.getvalue()


def _metadata(session_id: str, message_id: int = 1) -> TelegramInboundMetadata:
    return TelegramInboundMetadata(
        source="telegram", telegram_user_id=1, telegram_chat_id=7, telegram_message_id=message_id,
        session_id=session_id, timestamp="2026-12-27T00:00:00Z",
    )


@pytest.fixture
def phone(project, talker):
    """A gateway, what it sent, and a way to send it a message in the background."""
    sent: list[str] = []
    gateway = LocalShamsuSessionGateway(
        project, send_message=lambda message: sent.append(message.text) or 1
    )
    session_id = gateway.ensure_default_session()
    answers: list[str] = []

    def write(text: str) -> threading.Thread:
        turn = threading.Thread(target=lambda: answers.append(
            asyncio.run(gateway.route_user_message(text, metadata=_metadata(session_id))).text
        ))
        turn.start()
        return turn

    return gateway, session_id, sent, answers, write


def test_telegram_waits_for_the_terminal_and_says_so(phone):
    _, _, sent, answers, write = phone
    terminal = JobSlot("cli")
    assert terminal.take()
    turn = write("hello")
    _until(lambda: any("Waiting: a terminal is running a job." in text for text in sent), "it says so")
    assert not answers

    terminal.release()
    turn.join(30)

    assert answers == ["All good."]
    assert _machine(terminal.store) is None


def test_a_waiting_telegram_message_can_be_cancelled(phone):
    gateway, session_id, sent, answers, write = phone
    terminal = JobSlot("cli")
    assert terminal.take()
    turn = write("hello")
    _until(lambda: sent, "it waits")

    assert gateway.cancel_current_run(session_id)
    turn.join(30)

    assert answers[0].startswith("Stopped.")
    assert _machine(terminal.store).owner_surface == "cli"
    terminal.release()


def test_the_web_page_waits_for_the_terminal(project, talker):
    from shamsu.control.runner import QueuedRunner

    session = SessionManager(project).create_session().session_id
    runner = QueuedRunner(surface="web")
    terminal = JobSlot("cli")
    assert terminal.take()
    try:
        runner.start()
        outcome = runner.submit(project, session, "hello")
        assert outcome.queued and "a terminal is using the model" in outcome.reason
        time.sleep(0.7)
        assert not runner.busy()

        terminal.release()
        _until(lambda: not runner.store.pending(project, session) and not runner.busy(), "it ran")
        rows = SessionManager(project).logger_for(session).read_messages()
        assert rows[-1]["content"] == "All good."
    finally:
        runner.stop()
