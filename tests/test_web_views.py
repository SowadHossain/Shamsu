"""Models, Compare, Memory, Search and the suggestions on the web page."""
from __future__ import annotations

import functools
import json
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from playwright.sync_api import expect, sync_playwright

from shamsu.agents.simple_chat import NOT_FINISHED
from shamsu.control.store import MACHINE_LEASE_KEY, ControlStore
from shamsu.diagnostics.setup import DiagnosticsWorkspace
from shamsu.runtime import hardware
from shamsu.runtime.turn_stream import TurnEvent, TurnStream
from shamsu.session.manager import SessionManager
from shamsu.tools.agent_tools import AgentToolRegistry
from shamsu.webui import api, compare, files, notes
from shamsu.webui.server import WebPortal

GB = 10**9
GIB = 1024**3
SMALL, LARGE, MISSING = "qwen2.5-coder:3b-instruct", "qwen2.5-coder:7b-instruct", "gemma3:4b"
CARD = {"name": "RTX 4060", "kind": "graphics", "used": 3 * GIB, "total": 8 * GIB}


class FakeOllama:
    """Two pulled models. Records what it is asked, and can be told to misbehave."""

    def __init__(self) -> None:
        self.pulled = {SMALL: 1.9 * GB, LARGE: 4.7 * GB}
        self.asked: list[dict] = []
        self.answering = self.most_at_once = 0
        self.hold = threading.Event()
        self.hold.set()
        self.pull_steps: list[dict] = [
            {"status": "pulling manifest"},
            {"status": "pulling", "digest": "a", "total": 200, "completed": 50},
            {"status": "pulling", "digest": "a", "total": 200, "completed": 200},
            {"status": "success"},
        ]
        self.failing: dict[str, str] = {}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _send(self, payload, status=200):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/api/ps":
                    self._send({"models": [{"name": SMALL, "size": 3 * GIB}]})
                else:
                    self._send({"models": [{"name": name, "size": int(size)} for name, size in fake.pulled.items()]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/api/pull":
                    self.send_response(200)
                    self.end_headers()
                    for step in fake.pull_steps:
                        self._line(step)
                        if step.get("completed") == 50:
                            fake.hold.wait(20)
                    if fake.pull_steps[-1].get("status") == "success":
                        fake.pulled[body["name"]] = 3.3 * GB
                    return
                fake.asked.append(body)
                if body["model"] in fake.failing:
                    self._send({"error": fake.failing[body["model"]]}, 500)
                    return
                fake.answering += 1
                fake.most_at_once = max(fake.most_at_once, fake.answering)
                try:
                    self.send_response(200)
                    self.end_headers()
                    self._line({"message": {"content": "Answer "}})
                    fake.hold.wait(20)
                    self._line({"message": {"content": f"number {len(fake.asked)}."}})
                    self._line({"done": True, "load_duration": 0})
                except OSError:
                    pass  # the page pressed Stop
                finally:
                    fake.answering -= 1

            def _line(self, payload):
                self.wfile.write(json.dumps(payload).encode() + b"\n")
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def ollama(monkeypatch):
    fake = FakeOllama()
    monkeypatch.setattr("shamsu.llm.manager.OLLAMA_BASE_URL", fake.url)
    monkeypatch.setattr(compare, "OLLAMA_BASE_URL", fake.url)
    for name in ("is_ollama_running", "list_available_models", "list_loaded_models", "model_sizes"):
        real = getattr(__import__("shamsu.runtime.ollama", fromlist=[name]), name)
        monkeypatch.setattr(f"shamsu.runtime.ollama.{name}", functools.partial(real, fake.url))
    monkeypatch.setattr(hardware, "_last", (time.monotonic() + 3600, CARD))
    monkeypatch.delenv("SHAMSU_MODEL", raising=False)
    yield fake
    fake.hold.set()
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("SHAMSU_HOME", str(tmp_path / "home"))
    folder = tmp_path / "shop"
    folder.mkdir()
    return folder


@pytest.fixture
def portal(project, ollama):
    server = WebPortal(project, port=0)
    server.start()
    yield server
    server.stop()


def _call(portal, path, body=None):
    request = urllib.request.Request(
        f"{portal.base_url}/api/{path}", data=None if body is None else json.dumps(body).encode()
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _until(ready, what):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        found = ready()
        if found:
            return found
        time.sleep(0.02)
    raise AssertionError(f"never happened: {what}")


# --- the graphics card -----------------------------------------------------


def _smi(monkeypatch, output, code=0):
    monkeypatch.setattr(hardware, "_last", None)
    monkeypatch.setattr(hardware, "OLLAMA_BASE_URL", "http://localhost:11434")
    monkeypatch.setattr(
        hardware.subprocess, "run",
        lambda *_a, **_k: subprocess.CompletedProcess([], code, stdout=output, stderr=""),
    )


def test_the_biggest_card_is_the_one_reported(monkeypatch):
    _smi(monkeypatch, "NVIDIA T400, 100, 2048\nNVIDIA GeForce RTX 4060 Laptop GPU, 1136, 8188\n")
    assert hardware.model_memory() == {
        "name": "RTX 4060", "kind": "graphics", "used": 1136 * 1024**2, "total": 8188 * 1024**2,
    }


@pytest.mark.parametrize("output, code", [("", 9), ("NVIDIA Thor, [N/A], [N/A]\n", 0), ("", 0)])
def test_without_a_readable_card_the_computers_memory_is_used(monkeypatch, output, code):
    _smi(monkeypatch, output, code)
    memory = hardware.model_memory()
    assert memory["kind"] == "computer" and 0 < memory["used"] < memory["total"]


def test_nothing_is_claimed_about_another_computer(monkeypatch):
    _smi(monkeypatch, "NVIDIA GeForce RTX 4060, 1136, 8188\n")
    monkeypatch.setattr(hardware, "OLLAMA_BASE_URL", "http://192.168.1.20:11434")
    assert hardware.model_memory() is None


# --- models ----------------------------------------------------------------


def test_each_model_says_what_it_needs_and_whether_it_fits(portal):
    _, payload = _call(portal, "models")
    models = {item["name"]: item for item in payload["models"]}
    assert payload["computer"]["total"] == 8 * GIB
    # Loaded, so measured rather than worked out.
    assert (models[SMALL]["installed"], models[SMALL]["needs"], models[SMALL]["fit"]) == (True, 3 * GIB, "good")
    assert models[LARGE]["needs"] == int(4.7 * GB) + GIB
    # Not pulled, so from the size Ollama lists for it.
    assert (models[MISSING]["installed"], models[MISSING]["size"]) == (False, int(3.3 * GB))
    assert {models["mistral-nemo:12b"]["fit"], models["qwen2.5-coder:14b"]["fit"]} == {"tight", "none"}


def test_every_model_on_the_list_has_a_size_and_a_description():
    from shamsu.runtime.models import ALL_MODEL_SPECS

    assert [spec.name for spec in ALL_MODEL_SPECS if not spec.download_gb or not spec.about] == []


def test_a_download_reports_how_far_it_is(portal, ollama):
    ollama.hold.clear()
    status, started = _call(portal, "runtime/model", {"model": MISSING})
    assert (status, started["model"], started["status"]) == (202, MISSING, "downloading")
    state = lambda: _call(portal, "runtime")[1]["model_download"]  # noqa: E731
    _until(lambda: state()["percent"] == 25, "a quarter downloaded")
    # A second one would share the line and the disk with the first.
    assert "Wait until" in _call(portal, "runtime/model", {"model": "qwen2.5-coder:14b"})[1]["error"]
    ollama.hold.set()
    _until(lambda: state()["status"] == "ready", "the download to finish")
    assert MISSING in ollama.pulled


@pytest.mark.parametrize("last, expected", [
    ({"error": "no space left on device"}, "no space left"),
    ({"status": "pulling", "digest": "a", "total": 200, "completed": 60}, "stopped before"),
])
def test_a_download_that_broke_off_is_not_called_ready(portal, ollama, last, expected):
    ollama.pull_steps = [{"status": "pulling manifest"}, last]
    _call(portal, "runtime/model", {"model": MISSING})
    done = _until(
        lambda: next((d for d in [_call(portal, "runtime")[1]["model_download"]] if d["status"] != "downloading"), None),
        "the download to end",
    )
    assert done["status"] == "failed" and expected in done["error"]


def test_a_page_cannot_download_just_anything(portal, ollama):
    status, answer = _call(portal, "runtime/model", {"model": "someone/huge:latest"})
    assert status == 400 and "does not know that model" in answer["error"]


# --- compare ---------------------------------------------------------------


def _finished(portal):
    return _until(
        lambda: next((t for t in [_call(portal, "compare")[1]["test"]] if not t["running"]), None), "both answers"
    )


def test_two_models_answer_in_turn_and_stay_nameless_until_picked(portal, ollama):
    status, _ = _call(portal, "compare", {"question": "Is 7 prime?", "models": [SMALL, LARGE]})
    assert status == 202
    test = _finished(portal)
    assert [answer["state"] for answer in test["answers"]] == ["done", "done"]
    assert [answer["text"] for answer in test["answers"]] == ["Answer number 1.", "Answer number 2."]
    assert SMALL not in json.dumps(test) and LARGE not in json.dumps(test)
    assert ollama.most_at_once == 1
    assert all("tools" not in body and body["messages"][0]["content"] == "Is 7 prime?" for body in ollama.asked)

    _, picked = _call(portal, "compare/pick", {"choice": "B"})
    assert [answer["model"] for answer in picked["test"]["answers"]] == [body["model"] for body in ollama.asked]


def test_the_order_is_not_the_order_you_chose_them_in(ollama, project):
    first = set()
    store = ControlStore()
    for _ in range(40):
        test = compare.Compare()
        test.start(store, "Hi", [SMALL, LARGE])
        test._thread.join(20)
        test.pick("same")
        first.add(test.view()["test"]["answers"][0]["model"])
        if len(first) == 2:
            return
    raise AssertionError("the first model chosen always answered first")


def test_a_comparison_and_a_task_never_run_together(portal, ollama, project):
    store = portal.runner.store
    assert store.acquire_lease(MACHINE_LEASE_KEY, MACHINE_LEASE_KEY, "cli")
    status, answer = _call(portal, "compare", {"question": "Hi", "models": [SMALL, LARGE]})
    assert status == 400 and "working on a task" in answer["error"] and not ollama.asked
    store.release_lease(MACHINE_LEASE_KEY, MACHINE_LEASE_KEY)

    ollama.hold.clear()
    assert _call(portal, "compare", {"question": "Hi", "models": [SMALL, LARGE]})[0] == 202
    session = SessionManager(project).create_session().session_id
    outcome = portal.runner.submit(project, session, "do something")
    assert outcome.queued
    store.cancel_queued(outcome.queue_id)
    ollama.hold.set()
    _finished(portal)
    assert store.lease_holder(MACHINE_LEASE_KEY, MACHINE_LEASE_KEY) is None


def test_stop_ends_it_and_the_second_model_is_never_asked(portal, ollama):
    ollama.hold.clear()
    _call(portal, "compare", {"question": "Hi", "models": [SMALL, LARGE]})
    _until(lambda: _call(portal, "compare")[1]["test"]["answers"][0]["text"], "the first words")
    _call(portal, "compare/stop", {})
    ollama.hold.set()
    test = _finished(portal)
    assert [answer["state"] for answer in test["answers"]] == ["stopped", "stopped"]
    assert len(ollama.asked) == 1


def test_one_model_failing_is_shown_and_the_other_still_answers(portal, ollama):
    ollama.failing[LARGE] = "model requires more system memory"
    _call(portal, "compare", {"question": "Hi", "models": [SMALL, LARGE]})
    test = _finished(portal)
    assert sorted(answer["state"] for answer in test["answers"]) == ["done", "failed"]
    assert "model requires more system memory" in [answer["error"] for answer in test["answers"]]


@pytest.mark.parametrize("body, expected", [
    ({"question": " ", "models": [SMALL, LARGE]}, "Write something"),
    ({"question": "Hi", "models": [SMALL, SMALL]}, "two different"),
    ({"question": "Hi", "models": [SMALL]}, "two different"),
    ({"question": "x" * 9000, "models": [SMALL, LARGE]}, "too long"),
    ({"question": "Hi", "models": "both"}, "list of names"),
])
def test_a_comparison_that_makes_no_sense_is_refused(portal, ollama, body, expected):
    status, answer = _call(portal, "compare", body)
    assert status == 400 and expected in answer["error"] and not ollama.asked


# --- memory ----------------------------------------------------------------


def test_a_note_is_added_forgotten_and_put_back(project):
    AgentToolRegistry(project)  # what the agent stores, the page shows
    from shamsu.agents.simple_memory import MemoryStore

    MemoryStore(project).remember("decision", "Money format", "Prices are stored in cents")
    listed = notes.add_note(project, "Tests run   with pytest")["notes"]
    assert [(note["title"], note["text"]) for note in listed] == [
        ("", "Tests run with pytest"), ("Money format", "Prices are stored in cents"),
    ]
    old = listed[1]
    assert [note["text"] for note in notes.forget_note(project, old["id"])["notes"]] == ["Tests run with pytest"]
    back = notes.add_note(project, old["text"], old["title"], old["type"])["notes"]
    assert {(note["type"], note["title"]) for note in back} >= {("decision", "Money format")}
    with pytest.raises(ValueError, match="No memory with id"):
        notes.forget_note(project, "nope")


def test_a_note_that_cannot_be_kept_says_why(project):
    with pytest.raises(ValueError, match="too long"):
        notes.add_note(project, "x" * 401)
    with pytest.raises(ValueError, match="Write what"):
        notes.add_note(project, "  ")
    with pytest.raises(ValueError, match="password or a key"):
        notes.add_note(project, "the key is api_key=sk-abcdefghijklmnopqrstuvwxyz123456")
    notes.add_note(project, "The shop sells mugs and shirts and hats in Dhaka")
    # The store would otherwise replace the first one without a word.
    with pytest.raises(ValueError, match="starts with the same words"):
        notes.add_note(project, "The shop sells mugs and shirts and hats in London")
    assert len(notes.notes_payload(project)["notes"]) == 1


# --- what to do next -------------------------------------------------------


def _failure(project, **changes):
    packet = {
        "command": "python -m pytest test_cart.py", "exit_code": 1, "tool": "pytest",
        "created_at": datetime.now(timezone.utc).isoformat(), "target_files": ["test_cart.py"],
        "target_symbols": ["test_empty_cart"],
        "root_diagnostics": [{"category": "test_failure", "symbol": "test_empty_cart", "file": "test_cart.py"}],
    }
    DiagnosticsWorkspace(project).save_packet({**packet, **changes})


def test_a_test_that_fails_is_suggested_until_it_passes(project):
    (project / "test_cart.py").write_text("def test_empty_cart():\n    assert 1 == 2\n", encoding="utf-8")
    agent = AgentToolRegistry(project, approval_func=lambda _request: True)
    command = {"command": "python -m pytest test_cart.py"}
    agent.execute("run_command", command)
    failed = api.next_payload(ControlStore(), project)["failed"]
    assert (failed["test"], failed["file"], failed["command"]) == ("test_empty_cart", "test_cart.py", command["command"])

    (project / "test_cart.py").write_text("def test_empty_cart():\n    assert 1 == 1\n", encoding="utf-8")
    agent.execute("run_command", command)
    assert api.next_payload(ControlStore(), project)["failed"] is None


@pytest.mark.parametrize("command, fixed", [
    ("pytest", True),
    ("python -m pytest -q", True),
    ("pytest -q test_cart.py", True),
    ("pytest test_login.py", False),
    ("pytest test_cart.py::test_other", False),
    ("pytest -k login", False),
    ("python app.py", False),
])
def test_only_a_run_that_covers_the_failure_clears_it(project, command, fixed):
    _failure(project)
    DiagnosticsWorkspace(project).note_success(command)
    assert (api.next_payload(ControlStore(), project)["failed"] is None) is fixed


def test_an_old_failure_and_a_plain_error_are_not_suggested(project):
    _failure(project, created_at=(datetime.now(timezone.utc) - timedelta(days=2)).isoformat())
    assert api.next_payload(ControlStore(), project)["failed"] is None
    _failure(project, root_diagnostics=[{"category": "generic", "symbol": "main"}])
    assert api.next_payload(ControlStore(), project) == {"failed": None, "chat": None}


def test_the_chat_waiting_for_you_comes_before_the_latest(project):
    manager = SessionManager(project)
    ids = []
    for text in ("Fix the cart", "Add a login page"):
        logger = manager.create_session()
        logger.log("user.prompt", {"prompt": text})
        ids.append(logger.session_id)
    manager.create_session()  # opened and never used
    store = ControlStore()
    latest = api.next_payload(store, project)["chat"]
    assert latest["session_id"] in ids and latest["waiting"] is False
    other = next(item for item in ids if item != latest["session_id"])
    store.raise_approval(workspace=project, session_id=other, description="pytest")
    chat = api.next_payload(store, project)["chat"]
    assert (chat["session_id"], chat["waiting"]) == (other, True)


# --- search ----------------------------------------------------------------


def test_files_are_found_by_name_first_and_never_in_ignored_folders(project):
    for name in ("shop/cart.py", "cart/index.html", "docs/old cart notes.md", "node_modules/cart/cart.js", ".shamsu/cart.json"):
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    assert files.find_files(project, "cart")["files"] == ["shop/cart.py", "docs/old cart notes.md", "cart/index.html"]
    assert files.find_files(project, "SHOP cart")["files"] == ["shop/cart.py"]
    assert files.find_files(project, " ")["files"] == []


# --- in the browser --------------------------------------------------------


@pytest.fixture
def page(portal, project):
    (project / "shop").mkdir()
    (project / "shop" / "cart.py").write_text("def total():\n    return 0\n", encoding="utf-8")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1300, "height": 800})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(portal.base_url)
        page.locator("#prompt:enabled").wait_for()
        yield page
        browser.close()
    assert errors == []


def test_models_are_changed_and_downloaded_from_their_page(page, ollama):
    page.locator("[data-view=models]").click()
    expect(page.locator("#view-side")).to_have_text("RTX 4060, 8 GB")
    expect(page.locator(".rows li", has_text="qwen2.5-coder:14b").get_by_role("button")).to_be_disabled()
    page.get_by_role("button", name=f"Use {LARGE}").click()
    expect(page.locator(".rows li").first).to_contain_text(LARGE)
    expect(page.locator(".rows li").first.get_by_role("button")).to_have_text("In use")

    ollama.hold.clear()
    page.get_by_role("button", name=f"Download {MISSING}").click()
    expect(page.get_by_role("button", name=f"Downloading {MISSING}, 25%")).to_be_visible(timeout=10_000)
    ollama.hold.set()
    expect(page.get_by_role("button", name=f"Use {MISSING}")).to_be_visible(timeout=10_000)


def test_the_names_are_not_on_the_page_until_an_answer_is_picked(page, ollama):
    page.locator("[data-view=compare]").click()
    page.locator("#compare-question").fill("Is 7 prime?")
    page.get_by_role("button", name="Start").click()
    page.get_by_role("button", name="Choose B").wait_for()
    assert not any(name in page.locator("#view").inner_html() for name in (SMALL, LARGE))
    page.get_by_role("button", name="Choose B").click()
    second = ollama.asked[1]["model"]
    expect(page.locator(".answer.chosen h2")).to_have_text(f"B: {second}")
    page.get_by_role("button", name="Use it from now on").click()
    expect(page.locator("#toast-text")).to_have_text(f"Now using {second}")
    page.get_by_role("button", name="New test").click()
    expect(page.locator("#compare-question")).to_have_value("")


def test_a_note_can_be_put_back_on_the_page(page, project):
    page.locator("[data-view=memory]").click()
    page.get_by_role("button", name="Add", exact=True).click()
    page.get_by_label("What should Shamsu remember").fill("<b>Tests</b> run with pytest")
    page.get_by_role("button", name="Save").click()
    expect(page.locator(".rows.notes li .main")).to_have_text(["<b>Tests</b> run with pytest"])
    page.get_by_role("button", name="Forget: <b>Tests").click()
    expect(page.get_by_text("Nothing remembered yet.")).to_be_visible()
    page.get_by_role("button", name="Put back").click()
    expect(page.locator(".rows.notes li")).to_have_count(1)
    assert len(notes.notes_payload(project)["notes"]) == 1


def test_search_opens_a_file_from_the_keyboard_and_back_returns(page):
    page.locator("[data-view=memory]").click()
    page.keyboard.press("Control+k")
    page.keyboard.type("cart")
    expect(page.locator(".hit[aria-selected=true]")).to_have_text("shop/cart.py")
    page.keyboard.press("Enter")
    expect(page.locator("#file-title")).to_have_text("shop/cart.py")
    expect(page.locator("#view")).to_be_hidden()
    page.go_back()
    expect(page.locator("#view-title")).to_have_text("Memory")
    page.keyboard.press("Control+k")
    page.keyboard.type("no such thing")
    expect(page.locator("#search-results")).to_have_text("Nothing found.")
    page.keyboard.press("Escape")
    expect(page.locator("#search-dialog")).to_be_hidden()


def test_search_finds_chats_in_other_projects(portal, tmp_path, page):
    other = tmp_path / "notes-app"
    other.mkdir()
    logger = SessionManager(other).create_session()
    logger.log("user.prompt", {"prompt": "Write the export button"})
    api.add_workspace(str(other))
    page.reload()
    page.locator("#prompt:enabled").wait_for()
    page.locator("#open-search").click()
    page.locator("#search-box").fill("export notes-app")
    page.locator(".hit", has_text="Write the export button").click()
    expect(page.locator("#thread-sub")).to_have_text("notes-app")


def test_suggestions_fill_the_message_and_send_nothing(page, project):
    expect(page.locator("#next")).to_be_hidden()
    _failure(project)
    page.locator("#new-thread").click()
    page.get_by_role("button", name="Fix the failing test test_empty_cart").click()
    expect(page.locator("#prompt")).to_have_value(
        "Fix the failing test test_empty_cart in test_cart.py, then run: python -m pytest test_cart.py"
    )
    assert SessionManager(project).list_sessions() == []


def test_on_a_phone_the_message_box_keeps_its_height(page):
    page.set_viewport_size({"width": 390, "height": 800})
    page.reload()
    page.locator("#prompt:enabled").wait_for()
    tall = page.locator("#prompt").bounding_box()["height"]
    page.locator("#panel-open").click()
    page.keyboard.press("Control+k")
    page.keyboard.type("change model")
    page.keyboard.press("Enter")
    page.locator("#view-menu").click()
    page.locator("#new-thread").click()
    expect(page.locator("#prompt")).to_be_visible()
    assert page.locator("#prompt").bounding_box()["height"] == tall
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_a_turn_whose_tests_fail_does_not_look_like_a_success(page, project):
    session_id = SessionManager(project).create_session("Add totals").session_id
    stream = TurnStream(project, session_id)
    for seq, (kind, text) in enumerate(
        [
            ("turn.start", "add the total"),
            ("tool.call", "write_file shop/cart.py"),
            ("assistant", f"{NOT_FINISHED}\n\n- test_cart.py::test_total"),
            ("turn.end", "not finished after 5s - 1 file changed - 1 test failing - steered 2 times"),
        ],
        start=1,
    ):
        stream.publish(
            TurnEvent(seq=seq, kind=kind, text=text, turn_id="t1", session_id=session_id,
                      workspace=str(project), source="web")
        )
    page.reload()
    page.get_by_text("Add totals").first.click()

    expect(page.locator(".sum")).to_have_text("Not finished after 5s, 1 file changed, 1 test failing")
    expect(page.locator(".steps.bad")).to_have_count(1)
    expect(page.locator("#conversation strong")).to_have_text(
        "Not finished: the project's tests still fail."
    )
