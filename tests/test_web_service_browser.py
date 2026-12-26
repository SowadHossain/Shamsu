"""Browser-to-worker integration against a separate service and scripted Ollama."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from playwright.sync_api import sync_playwright


# The first task imports the agent and opens its databases. That is seconds on an
# idle machine and much longer on a busy one, and it is not what is tested here.
SLOW_START_SECONDS = 90


@pytest.fixture
def standalone(tmp_path):
    entered = threading.Event()
    release = threading.Event()
    calls = []

    class Ollama(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, payload):
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.reply({"models": [{"name": "qwen2.5-coder:3b-instruct"}]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if self.path == "/api/show":
                self.reply({"capabilities": ["completion", "tools"], "model_info": {"qwen2.context_length": 8192}})
                return
            if self.path != "/api/chat":
                self.reply({})
                return
            calls.append(body)
            if len(calls) == 1:
                entered.set()
                assert release.wait(SLOW_START_SECONDS)
                message = {"role": "assistant", "content": "", "tool_calls": [{"function": {
                    "name": "write_file", "arguments": {"filepath": "verified.txt", "content": "The standalone worker finished.\n"},
                }}]}
            else:
                message = {"role": "assistant", "content": "Created verified.txt in this project. The task is complete."}
            self.reply({"model": "qwen2.5-coder:3b-instruct", "message": message, "done": True,
                        "done_reason": "stop", "prompt_eval_count": 200, "eval_count": 30})

    model_server = ThreadingHTTPServer(("127.0.0.1", 0), Ollama)
    threading.Thread(target=model_server.serve_forever, daemon=True).start()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    projects = tmp_path / "projects"
    projects.mkdir()
    env = {**os.environ, "SHAMSU_HOME": str(tmp_path / "home"), "SHAMSU_WORKSPACE_ROOT": str(projects),
           "SHAMSU_OLLAMA_BASE_URL": f"http://127.0.0.1:{model_server.server_port}",
           "SHAMSU_MODEL": "qwen2.5-coder:3b-instruct", "PYTHONUTF8": "1"}
    log = (tmp_path / "service.log").open("w", encoding="utf-8")
    process = subprocess.Popen(
        [sys.executable, "-m", "shamsu.webui", "--port", str(port)], env=env,
        stdout=log, stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + SLOW_START_SECONDS
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(url + "/healthz", timeout=.5).close()
            break
        except OSError:
            if process.poll() is not None:
                pytest.fail((tmp_path / "service.log").read_text(encoding="utf-8"))
            time.sleep(.1)
    else:
        pytest.fail("Standalone service did not become ready")
    try:
        yield url, projects, entered, release, tmp_path
    finally:
        release.set()
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)
        log.close()
        model_server.shutdown()
        model_server.server_close()


def _send_first_task(page, url):
    page.goto(url)
    page.get_by_role("button", name="Add a project", exact=True).click()
    page.get_by_label("Folder path", exact=True).fill("browser-project")
    page.get_by_label("Create this folder if it does not exist").check()
    page.get_by_role("button", name="Add project", exact=True).click()
    page.get_by_role("button", name="New chat", exact=True).click()
    page.get_by_label("Message", exact=True).fill("Create verified.txt containing a note that the standalone worker finished.")
    page.get_by_role("button", name="Send", exact=True).click()


def test_browser_task_finishes_after_tab_closes_and_restores_history(standalone):
    url, projects, entered, release, artifacts = standalone
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        _send_first_task(page, url)
        assert entered.wait(SLOW_START_SECONDS), page.locator("body").inner_text()
        location = page.evaluate("location.href")
        assert "session=" in location
        page.close()
        release.set()
        target = projects / "browser-project" / "verified.txt"
        deadline = time.monotonic() + SLOW_START_SECONDS
        while not target.exists() and time.monotonic() < deadline:
            time.sleep(.1)
        assert target.read_text() == "The standalone worker finished.\n"
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        page.goto(location)
        try:
            page.get_by_text("The task is complete.", exact=False).wait_for(timeout=SLOW_START_SECONDS * 1000)
        except Exception:
            pytest.fail(f"{page.url}\n{page.locator('body').inner_text()}")
        assert page.locator(".msg.user").count() == 1
        assert page.locator(".msg.assistant").count() == 1
        assert page.locator("#composer").is_visible()
        # Named from its first message, and what it did is said in plain words.
        assert "Untitled" not in page.locator("body").inner_text()
        assert page.locator("#thread-title").inner_text().startswith("Create")
        page.locator(".steps > summary").click()
        assert "Wrote verified.txt" in page.locator(".step-list").inner_text()
        assert not errors
        browser.close()


def test_ui_ignores_stale_session_responses_and_composing_enter(standalone):
    url, _, _, release, _ = standalone
    release.set()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(url)
        page.wait_for_function("typeof openSession === 'function'")
        result = page.evaluate("""async () => {
          subscribe = () => {}; refreshQueue = () => {};
          let finishA;
          api = (path) => path.includes('/A/') ? new Promise(resolve => finishA = resolve) : Promise.resolve({messages:[{role:'assistant',content:'Answer B'}]});
          const workspace={id:'test-project',name:'Project',path:'/project'};
          const first=openSession({session_id:'A',title:'Thread A'},workspace);
          await openSession({session_id:'B',title:'Thread B'},workspace);
          finishA({messages:[{role:'assistant',content:'Answer A'}]}); await first;
          let submits=0; el('composer').requestSubmit=()=>submits++;
          onComposerKey({key:'Enter',isComposing:true,preventDefault(){}});
          const card=approvalCard({approval_id:'preview',description:'Change a file',preview:'Review this exact diff'});
          return {title:el('thread-title').textContent,body:el('conversation').textContent,submits,preview:card.textContent};
        }""")
        assert result["title"] == "Thread B"
        assert "Answer B" in result["body"] and "Answer A" not in result["body"]
        assert result["submits"] == 0
        assert "Review this exact diff" in result["preview"]
        browser.close()


def test_the_stop_button_ends_the_run(standalone):
    url, projects, entered, _release, _ = standalone
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        _send_first_task(page, url)
        assert entered.wait(SLOW_START_SECONDS), page.locator("body").inner_text()

        page.get_by_role("button", name="Stop", exact=True).click(timeout=20000)

        page.get_by_text("stopped after", exact=False).first.wait_for(timeout=20000)
        page.get_by_role("button", name="Stop", exact=True).wait_for(
            state="hidden", timeout=20000
        )
        assert not (projects / "browser-project" / "verified.txt").exists()
        browser.close()


def test_a_permission_is_answered_in_the_chat_and_covers_nothing(standalone):
    """It used to sit in a side panel, over Send at 1280px and most of a phone."""
    from shamsu.control.store import ALLOW, DENY, ControlStore
    from shamsu.tools.executor import COMMAND_REACH

    url, projects, _, release, tmp_path = standalone
    release.set()
    store = ControlStore(tmp_path / "home" / "control.db")

    def ask(command):
        return store.raise_approval(
            workspace=projects / "browser-project", session_id="another-chat",
            action_type="run_command", description=f"Run command: {command}\n{COMMAND_REACH}",
            risk_level="medium", preview=command, timeout_seconds=120,
        )

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        _send_first_task(page, url)
        page.get_by_text("The task is complete.").wait_for(timeout=SLOW_START_SECONDS * 1000)

        asked = ask("pytest tests/test_cart.py")
        card = page.locator(".approval")
        card.wait_for(timeout=20000)
        text = card.inner_text()
        assert "Allow this command?" in text and "Medium risk" in text
        assert text.count("pytest tests/test_cart.py") == 1
        assert COMMAND_REACH in text and "Run command:" not in text
        assert "another chat in browser-project" in text
        page.get_by_label("Message", exact=True).fill("a reply")
        for width in (380, 759, 760, 1100, 1440, 1900):
            page.set_viewport_size({"width": width, "height": 700})
            seen = page.evaluate("""() => {
              const top = (node) => { const b = node.getBoundingClientRect();
                return node.contains(document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2)); };
              return {buttons: [...document.querySelectorAll('.approval .btn')].every(top), send: top(el('send')),
                      overflow: document.documentElement.scrollWidth - innerWidth};
            }""")
            assert seen == {"buttons": True, "send": True, "overflow": 0}, width

        page.get_by_role("button", name="Allow once", exact=True).click()
        card.wait_for(state="detached", timeout=20000)
        assert store.approval(asked).decision == ALLOW

        asked = ask("npm install left-pad")
        page.get_by_role("button", name="Deny", exact=True).click(timeout=20000)
        card.wait_for(state="detached", timeout=20000)
        assert store.approval(asked).decision == DENY
        browser.close()


def test_changes_are_coloured_and_model_text_is_never_markup(standalone):
    url, _, _, release, _ = standalone
    release.set()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(url)
        page.wait_for_function("typeof stepRow === 'function'")
        seen = page.evaluate("""() => {
          const evil = '<img src=x onerror="window.hit=1">';
          const diff = ['--- a (before)', '+++ a (after)', '@@ -40,3 +40,3 @@', ' keep',
                        '-    return subtotal - discount - discount', '+    return subtotal - discount', '+' + evil].join('\\n');
          const row = stepRow({tool:'patch_file', target:evil, state:'done', diff});
          const body = document.createElement('div');
          renderMarkdown(body, '1. one\\n2. ' + evil + '\\n\\n```\\n' + evil + '\\n```');
          document.body.append(row, body);
          return {add:[...row.querySelectorAll('.add')].map(n => n.textContent), del:row.querySelector('.del').textContent,
                  side:row.querySelector('.step-side').textContent, images:document.images.length,
                  items:body.querySelectorAll('ol li').length, same:row.querySelector('.same .num').textContent};
        }""")
        assert seen["same"] == "40" and seen["side"] == "+2 -1"
        assert seen["del"] == "41-     return subtotal - discount - discount"
        assert seen["add"][0] == "41+     return subtotal - discount"
        assert seen["items"] == 2
        page.wait_for_timeout(200)
        assert seen["images"] == 0 and page.evaluate("window.hit") is None
        browser.close()


def test_the_chosen_look_is_kept(standalone):
    url, _, _, release, _ = standalone
    release.set()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(color_scheme="dark")
        background = "getComputedStyle(document.body).backgroundColor"
        page.goto(url)
        page.get_by_role("button", name="Settings", exact=True).click()
        dark = page.evaluate(background)
        page.get_by_role("button", name="Light", exact=True).click()
        light = page.evaluate(background)
        assert light != dark
        page.reload()
        assert page.evaluate(background) == light
        page.get_by_role("button", name="Settings", exact=True).click()
        page.get_by_role("button", name="Same as computer", exact=True).click()
        assert page.evaluate(background) == dark
        browser.close()


def test_the_side_panel_shows_undoes_and_runs_things(standalone):
    url, projects, _, release, _ = standalone
    release.set()
    made = projects / "browser-project" / "verified.txt"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1400, "height": 800})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        _send_first_task(page, url)
        page.get_by_text("The task is complete.").wait_for(timeout=SLOW_START_SECONDS * 1000)

        page.get_by_role("button", name="1 file +1").click(timeout=20000)
        assert "The standalone worker finished." in page.locator(".changed .add").inner_text()
        # The answer shows a moment before the task has ended, and Undo waits for that.
        page.wait_for_function("!state.running && !state.runningChats.size", timeout=SLOW_START_SECONDS * 1000)
        page.evaluate("noteRunning([{session_id: 'x', workspace_id: state.workspace.id}])")
        undo = page.get_by_role("button", name="Undo Shamsu's changes to verified.txt")
        assert undo.is_disabled()
        page.evaluate("noteRunning([])")
        undo.click()
        page.get_by_text("Nothing to review", exact=False).wait_for(timeout=20000)
        assert not made.exists()
        page.get_by_role("button", name="Put back", exact=True).click()
        page.locator(".changed").wait_for(timeout=20000)
        assert made.read_text() == "The standalone worker finished.\n"

        page.get_by_role("tab", name="Files").click()
        page.locator("#files-tree").get_by_role("button", name="verified.txt").click()
        page.get_by_role("button", name="Add to message").click()
        assert page.get_by_label("Message", exact=True).input_value() == "verified.txt "

        page.get_by_role("tab", name="Terminal").click()
        page.get_by_label("Command", exact=True).fill("echo from the page")
        page.keyboard.press("Enter")
        page.locator(".job pre", has_text="from the page").wait_for(timeout=20000)
        page.locator(".job-state", has_text="Done").wait_for(timeout=20000)

        # Too narrow for both: the panel takes over, and gives the chat back.
        page.set_viewport_size({"width": 390, "height": 800})
        assert not page.get_by_label("Message", exact=True).is_visible()
        assert page.evaluate("document.documentElement.scrollWidth - innerWidth") == 0
        page.get_by_role("button", name="Back to chat").click()
        assert page.get_by_label("Message", exact=True).is_visible()
        assert errors == []
        browser.close()


def test_a_permission_is_announced_while_the_panel_covers_the_chat(standalone):
    from shamsu.control.store import ControlStore

    url, projects, _, release, tmp_path = standalone
    release.set()
    store = ControlStore(tmp_path / "home" / "control.db")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 390, "height": 800})
        page.goto(url)
        page.get_by_role("button", name="Add your first project").click()
        page.get_by_label("Folder path", exact=True).fill("browser-project")
        page.get_by_label("Create this folder if it does not exist").check()
        page.get_by_role("button", name="Add project", exact=True).click()
        page.get_by_role("button", name="Changes", exact=True).click()
        store.raise_approval(
            workspace=projects / "browser-project", session_id="chat", action_type="run_command",
            description="Run command: npm test", risk_level="medium", preview="npm test", timeout_seconds=120,
        )
        page.get_by_role("button", name="Open chat").click(timeout=20000)
        page.get_by_role("button", name="Allow once", exact=True).click(timeout=20000)
        browser.close()


def test_code_colours_never_change_the_text(standalone):
    url, _, _, release, _ = standalone
    release.set()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(url)
        page.wait_for_function("typeof diffView === 'function'")
        lines = [
            'def total(a, b=1.5):  # "sum"', "x = 'it\\'s' + \"<b>\"", "return subtotal - 10", "\tif (a) { b() } // no",
            'un"closed string', "`a${b}`", "", "/* one */ const y = 0x1F;",
        ]
        seen = page.evaluate("""(lines) => {
          const text = (nodes) => { const box = document.createElement('div'); box.append(...nodes); return box; };
          const same = lines.every((line) => ['a.py', 'a.js', 'a.sql', 'a.html', 'a.md', ''].every((path) => text(colourCode(line, path)).textContent === line));
          const words = [...text(colourCode(lines[0], 'a.py')).querySelectorAll('span')].map((n) => `${n.className}:${n.textContent}`);
          const view = diffView([{kind:'del', num:1, text:'return price - off - off', mark:[12, 18]}], 'a.py');
          return {same, words, marked:[...view.querySelectorAll('mark')].map((n) => n.textContent).join(''), line:view.textContent};
        }""", lines)
        assert seen["same"] is True
        assert seen["words"] == ["c-word:def", "c-call:total", "c-num:1.5", 'c-note:# "sum"']
        assert seen["marked"] == " - off"
        assert seen["line"] == "1- return price - off - off"
        browser.close()
