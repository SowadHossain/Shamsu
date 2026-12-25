"""The side panel on the web page: changes, undo, commit, files, terminal, preview."""
from __future__ import annotations

import http.server
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

from shamsu.patch import rollback
from shamsu.safety.audit import AUDIT_LOG_NAME
from shamsu.tools.agent_tools import AgentToolRegistry
from shamsu.tools.executor import background_processes, pid_alive
from shamsu.webui import api, changes, files, terminal
from shamsu.webui.server import WebPortal


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("SHAMSU_HOME", str(tmp_path / "home"))
    folder = tmp_path / "shop"
    folder.mkdir()
    return folder


@pytest.fixture
def repo(project):
    _git(project, "init", "-q", "-b", "main")
    _git(project, "config", "user.name", "Test")
    _git(project, "config", "user.email", "test@example.com")
    (project / "cart.py").write_text("def total(items):\n    return sum(items)\n", encoding="utf-8")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "start")
    return project


@pytest.fixture
def portal(project):
    server = WebPortal(project, port=0)
    server.start()
    yield server
    server.stop()


def _git(project, *args):
    done = subprocess.run(["git", *args], cwd=project, capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0, done.stderr
    return done.stdout


def _agent(project):
    return AgentToolRegistry(project, approval_func=lambda _request: True)


def _write(project, path, content):
    result = _agent(project).execute("write_file", {"filepath": path, "content": content})
    assert result.ok, result.message


def _listed(project):
    return {item["path"]: item for item in changes.changes_payload(project)["files"]}


def _call(portal, path, body=None):
    request = urllib.request.Request(
        f"{portal.base_url}/api/workspaces/{api.workspace_id(portal.workspace)}/{path}",
        data=None if body is None else json.dumps(body).encode(),
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


# --- changes ---------------------------------------------------------------


def test_with_git_every_uncommitted_change_is_listed(repo):
    (repo / "cart.py").write_text("def total(items):\n    return max(sum(items), 0)\n", encoding="utf-8")
    (repo / "notes [old].md").write_text("one\ntwo\n", encoding="utf-8")
    (repo / "logo.bin").write_bytes(b"\0\1\2")
    payload = changes.changes_payload(repo)
    listed = {item["path"]: item for item in payload["files"]}

    assert payload["git"] and payload["branch"] == "main"
    assert (payload["added"], payload["removed"]) == (3, 1)
    assert listed["cart.py"]["status"] == "changed"
    assert "-    return sum(items)\n+    return max(sum(items), 0)" in listed["cart.py"]["diff"]
    assert listed["notes [old].md"]["status"] == "added"
    assert listed["notes [old].md"]["added"] == 2
    assert listed["logo.bin"]["note"] == "binary"
    # Shamsu edited none of them, so it offers to undo none of them.
    assert not any(item["undo"] for item in listed.values())


def test_a_project_inside_a_bigger_repository_shows_only_itself(repo):
    inner = repo / "client"
    inner.mkdir()
    (inner / "app.js").write_text("one\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "client")
    (inner / "app.js").write_text("two\n", encoding="utf-8")
    (repo / "cart.py").write_text("outside\n", encoding="utf-8")

    assert list(_listed(inner)) == ["app.js"]
    assert "+two" in _listed(inner)["app.js"]["diff"]


def test_a_repository_without_a_commit_yet_still_works(project):
    _git(project, "init", "-q")
    _write(project, "app.py", "print('hi')\n")
    item = _listed(project)["app.py"]
    assert (item["status"], item["added"], item["undo"]) == ("added", 1, True)


def test_a_secret_file_is_listed_but_never_shown(repo):
    (repo / ".env").write_text("DB_PASS=hunter2hunter2\n", encoding="utf-8")
    item = _listed(repo)[".env"]
    assert (item["note"], item["diff"]) == ("secret", "")
    with pytest.raises(ValueError, match="may hold passwords"):
        changes.commit(repo, "add settings", [".env"])
    assert "hunter2" not in json.dumps(files.read_file(repo, ".env"))


def test_a_new_files_blank_lines_count_as_new(repo):
    (repo / "a.py").write_text("one\n\n\ntwo\n", encoding="utf-8")
    item = _listed(repo)["a.py"]
    assert (item["added"], item["diff"]) == (4, "@@ -0,0 +1,4 @@\n+one\n+\n+\n+two")


# --- undo ------------------------------------------------------------------


@pytest.mark.parametrize("with_git", [True, False])
def test_undo_takes_back_all_of_shamsus_edits_and_can_be_reversed(with_git, repo, tmp_path):
    project = repo if with_git else tmp_path / "plain"
    project.mkdir(exist_ok=True)
    start = "def total(items):\n    return sum(items)\n"
    (project / "cart.py").write_text(start, encoding="utf-8")
    before = (project / "cart.py").read_bytes()
    _write(project, "cart.py", start + "\n\ndef one():\n    return 1\n")
    _write(project, "cart.py", start + "\n\ndef one():\n    return 1\n\n\ndef two():\n    return 2\n")
    edited = (project / "cart.py").read_bytes()
    assert _listed(project)["cart.py"]["undo"] is True

    done = changes.undo(project, "cart.py")
    assert (project / "cart.py").read_bytes() == before
    assert "cart.py" not in _listed(project)

    rollback.redo(project, done["undone"])
    assert (project / "cart.py").read_bytes() == edited
    assert _listed(project)["cart.py"]["undo"] is True


def test_undo_of_a_new_file_removes_it(repo):
    _write(repo, "pages/about.py", "TITLE = 'About'\n")
    changes.undo(repo, "pages/about.py")
    assert not (repo / "pages" / "about.py").exists()


def test_undo_never_loses_an_edit_made_by_hand(repo):
    """The hand edit on top blocks it; a hand edit underneath survives it."""
    mine = "def total(items):\n    return sum(items)\n\n\nMINE = True\n"
    (repo / "cart.py").write_text(mine, encoding="utf-8")
    _write(repo, "cart.py", mine + "SHAMSU = True\n")
    changes.undo(repo, "cart.py")
    assert (repo / "cart.py").read_text(encoding="utf-8") == mine

    _write(repo, "cart.py", mine + "SHAMSU = True\n")
    (repo / "cart.py").write_text(mine + "SHAMSU = True\nLATER = True\n", encoding="utf-8")
    item = _listed(repo)["cart.py"]
    assert (item["undo"], item["edited_since"]) == (False, True)
    with pytest.raises(ValueError, match="would lose that work"):
        changes.undo(repo, "cart.py")
    assert "LATER" in (repo / "cart.py").read_text(encoding="utf-8")


def test_undo_stops_at_the_last_commit(repo):
    start = (repo / "cart.py").read_text(encoding="utf-8")
    _write(repo, "cart.py", start + "FIRST = 1\n")
    _git(repo, "commit", "-q", "-am", "first")
    _write(repo, "cart.py", start + "FIRST = 1\nSECOND = 2\n")
    changes.undo(repo, "cart.py")
    assert (repo / "cart.py").read_text(encoding="utf-8") == start + "FIRST = 1\n"
    with pytest.raises(ValueError):
        # Already at the commit: one more press must not go behind it.
        changes.undo(repo, "cart.py")


def test_a_damaged_backup_is_never_written_over_good_work(repo):
    _write(repo, "cart.py", "A = 1\n")
    (backup,) = (repo / ".shamsu" / "mutations").glob("*/backups/cart.py")
    backup.write_text("rubbish", encoding="utf-8")
    assert _listed(repo)["cart.py"]["undo"] is False
    with pytest.raises(ValueError, match="no edit to undo"):
        changes.undo(repo, "cart.py")
    assert (repo / "cart.py").read_text(encoding="utf-8") == "A = 1\n"


def test_undo_stops_at_the_commit_whatever_line_endings_git_uses(repo):
    _git(repo, "config", "core.autocrlf", "true")
    _write(repo, "cart.py", "FIRST = 1\n")
    (repo / "cart.py").write_bytes(b"FIRST = 1\r\n")
    _git(repo, "commit", "-q", "-am", "first")
    _write(repo, "cart.py", "FIRST = 1\nSECOND = 2\n")
    _write(repo, "cart.py", "FIRST = 1\nSECOND = 2\nTHIRD = 3\n")
    changes.undo(repo, "cart.py")
    assert (repo / "cart.py").read_bytes() == b"FIRST = 1\r\n"


def test_undo_of_a_move_puts_both_ends_back(repo):
    result = _agent(repo).execute("move_file", {"source": "cart.py", "destination": "shop/cart.py"})
    assert result.ok, result.message
    changes.undo(repo, "shop/cart.py")
    assert (repo / "cart.py").is_file()
    assert not (repo / "shop" / "cart.py").exists()


def test_putting_an_edit_back_refuses_when_the_file_changed(repo):
    _write(repo, "cart.py", "A = 1\n")
    done = changes.undo(repo, "cart.py")
    (repo / "cart.py").write_text("by hand\n", encoding="utf-8")
    with pytest.raises(ValueError, match="changed since"):
        rollback.redo(repo, done["undone"])
    assert (repo / "cart.py").read_text(encoding="utf-8") == "by hand\n"


def test_the_terminal_undo_skips_what_the_page_already_undid(repo):
    _write(repo, "one.py", "ONE = 1\n")
    _write(repo, "two.py", "TWO = 2\n")
    changes.undo(repo, "two.py")
    _id, manifest = rollback.latest_undoable_transaction(repo)
    assert manifest["touched_files"] == ["one.py"]


def test_keep_all_clears_the_list_without_git(project):
    _write(project, "app.py", "A = 1\n")
    changes.keep_all(project)
    assert _listed(project) == {}
    _write(project, "app.py", "A = 2\n")
    assert _listed(project)["app.py"]["added"] == 1
    changes.undo(project, "app.py")


# --- commit ----------------------------------------------------------------


def test_commit_takes_only_the_files_it_was_given(repo):
    (repo / "new file.py").write_text("NEW = 1\n", encoding="utf-8")
    (repo / "other.py").write_text("OTHER = 1\n", encoding="utf-8")
    _git(repo, "add", "other.py")  # staged by hand, and not part of this commit
    (repo / "cart.py").unlink()
    changes.commit(repo, "Tidy up", ["new file.py", "cart.py"])

    assert _git(repo, "log", "-1", "--format=%s").strip() == "Tidy up"
    assert _git(repo, "show", "--name-status", "--format=", "HEAD").split("\n")[:2] == ["D\tcart.py", "A\tnew file.py"]
    assert list(_listed(repo)) == ["other.py"]


def test_a_commit_the_projects_checks_refuse_says_why_and_leaves_things_alone(repo):
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 'lint found a problem' >&2\nexit 1\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    (repo / "new.py").write_text("NEW = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="lint found a problem"):
        changes.commit(repo, "Add new", ["new.py"])
    assert _git(repo, "status", "--porcelain") == "?? new.py\n"
    assert (repo / "new.py").is_file()


def test_commit_refuses_a_list_that_is_out_of_date(repo):
    with pytest.raises(ValueError, match="different now"):
        changes.commit(repo, "x", ["cart.py"])
    with pytest.raises(ValueError, match="Say what changed"):
        changes.commit(repo, "  ", ["cart.py"])


def test_nothing_is_undone_or_committed_while_shamsu_works(project, tmp_path):
    from shamsu.control.runner import QueuedRunner
    from shamsu.control.store import ControlStore

    _write(project, "app.py", "A = 1\n")
    store = ControlStore(tmp_path / "control.db")
    assert store.acquire_lease(project, "some-chat", "cli")
    server = WebPortal(project, port=0, runner=QueuedRunner(store, surface="web"))
    server.start()
    try:
        status, payload = _call(server, "changes/undo", {"path": "app.py"})
    finally:
        server.stop()
    assert status == 400 and "working in this project" in payload["error"]
    assert (project / "app.py").is_file()


# --- files -----------------------------------------------------------------


def test_files_are_listed_and_read_but_never_outside_the_project(portal, project, tmp_path):
    (project / "src").mkdir()
    (project / "node_modules").mkdir()
    (project / "src" / "app.py").write_text("A = 1\n", encoding="utf-8")
    (project / "README.md").write_text("# Hi\n", encoding="utf-8")
    (tmp_path / "private.txt").write_text("not yours", encoding="utf-8")

    entries = _call(portal, "files")[1]["entries"]
    assert [(entry["name"], entry["folder"]) for entry in entries] == [("src", True), ("README.md", False)]
    assert _call(portal, "files?path=src")[1]["entries"][0]["path"] == "src/app.py"
    assert _call(portal, "file?path=src/app.py")[1]["text"] == "A = 1\n"
    for bad in ("../private.txt", str(tmp_path / "private.txt"), ".git/config", ".shamsu/audit.log", "src/../../private.txt"):
        status, payload = _call(portal, "file?path=" + urllib.parse.quote(bad))
        assert status == 400, bad
        assert "not yours" not in json.dumps(payload)


# --- terminal --------------------------------------------------------------


def _wait(condition, seconds=40):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        found = condition()
        if found:
            return found
        time.sleep(0.05)
    raise AssertionError("timed out")


def _python(code):
    return f'"{sys.executable}" -c "{code}"'


def test_a_command_runs_and_its_output_and_result_come_back(portal):
    _call(portal, "terminal", {"command": _python("print('hello there'); raise SystemExit(3)")})

    def finished():
        job = _call(portal, "terminal")[1]["jobs"][0]
        return None if job["running"] else job

    job = _wait(finished)
    assert job["output"].strip() == "hello there"
    assert job["exit_code"] == 3


def test_stop_ends_the_command_and_what_it_started(portal, project):
    child = "import subprocess,sys;subprocess.run([sys.executable,'-c','import time;print(1);time.sleep(300)'])"
    job_id = _call(portal, "terminal", {"command": _python(child)})[1]["id"]
    pids = [item["pid"] for item in _wait(lambda: background_processes(project))]
    _wait(lambda: "1" in _call(portal, "terminal")[1]["jobs"][0]["output"])
    assert _call(portal, "terminal/stop", {"id": job_id})[1]["stopped"] is True
    job = _wait(lambda: next((j for j in _call(portal, "terminal")[1]["jobs"] if not j["running"]), None))
    assert job["note"] == "Stopped."
    assert not any(pid_alive(pid) for pid in pids)
    assert background_processes(project) == []


def test_what_shamsu_refuses_for_everyone_is_refused_here_too(portal, project):
    (project / "app.py").write_text("A = 1\n", encoding="utf-8")
    assert _call(portal, "terminal", {"command": "sudo rm -rf /"})[0] == 400
    assert _call(portal, "terminal", {"command": "echo hi > app.py"})[0] == 400
    assert (project / "app.py").read_text(encoding="utf-8") == "A = 1\n"
    assert _call(portal, "terminal")[1]["jobs"] == []
    assert '"result": "blocked"' in (project / ".shamsu" / AUDIT_LOG_NAME).read_text(encoding="utf-8")


def test_cd_is_remembered_and_stays_inside_the_project(portal, project):
    (project / "src" / "deep").mkdir(parents=True)
    assert _call(portal, "terminal", {"command": "cd src/deep"})[1]["folder"] == "src/deep"
    assert _call(portal, "terminal", {"command": "cd ..", "folder": "src/deep"})[1]["folder"] == "src"
    assert _call(portal, "terminal", {"command": "cd", "folder": "src"})[1]["folder"] == ""
    assert _call(portal, "terminal", {"command": "cd ../.."})[0] == 400
    assert _call(portal, "terminal", {"command": "cd nowhere"})[0] == 400


def test_an_unknown_process_number_cannot_be_stopped(portal):
    victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert _call(portal, "terminal/stop", {"id": f"pid-{victim.pid}"})[1]["stopped"] is False
        assert victim.poll() is None
    finally:
        victim.kill()
        victim.wait()


def test_colour_codes_and_progress_bars_become_plain_text(tmp_path):
    log = tmp_path / "x.log"
    log.write_bytes(b"\x1b[32mok\x1b[0m\r\n10%\r50%\r100%\r\nLocal: http://0.0.0.0:5173/\r\n")
    assert terminal._output(log) == {
        "output": "ok\n100%\nLocal: http://0.0.0.0:5173/\n", "cut": False, "url": "http://127.0.0.1:5173/",
    }


# --- preview ---------------------------------------------------------------


@pytest.mark.parametrize(("name", "content", "expected"), [
    ("package.json", '{"scripts": {"dev": "vite"}}', "npm run dev"),
    ("package.json", '{"scripts": {"start": "node ."}}', "npm run start"),
    ("package.json", '{"scripts": {"test": "x"}}', ""),
    ("client/package.json", '{"scripts": {"dev": "vite"}}', "npm --prefix client run dev"),
    ("manage.py", "", "python manage.py runserver"),
    ("notes.txt", "", ""),
])
def test_the_start_command_is_read_from_the_project(project, name, content, expected):
    (project / name).parent.mkdir(exist_ok=True)
    (project / name).write_text(content, encoding="utf-8")
    assert terminal.start_command(project) == expected


def test_a_plain_web_page_can_be_started_and_previewed(portal, project):
    (project / "index.html").write_text("<h1>My shop</h1>", encoding="utf-8")
    command = _call(portal, "preview")[1]["command"]
    assert "http.server" in command
    _call(portal, "terminal", {"command": command})
    running = _wait(lambda: _call(portal, "preview")[1]["running"])
    address = running[0]["url"]
    assert address.startswith("http://127.0.0.1:")
    checked = _call(portal, "preview/check?url=" + urllib.parse.quote(address, safe=""))[1]
    assert checked == {"up": True, "refuses": False}


def test_an_app_that_refuses_to_be_shown_inside_a_page_is_reported(portal):
    class App(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(404)
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()

        def log_message(self, *_args):
            pass

    app = http.server.HTTPServer(("127.0.0.1", 0), App)
    threading.Thread(target=app.serve_forever, daemon=True).start()
    try:
        url = urllib.parse.quote(f"http://127.0.0.1:{app.server_port}/", safe="")
        assert _call(portal, f"preview/check?url={url}")[1] == {"up": True, "refuses": True}
    finally:
        app.shutdown()
        app.server_close()


@pytest.mark.parametrize("url", ["http://192.168.1.1/", "file:///etc/passwd", "http://example.com", "javascript:alert(1)"])
def test_preview_only_looks_at_this_computer(portal, url):
    assert _call(portal, "preview/check?url=" + urllib.parse.quote(url, safe=""))[0] == 400


def test_no_other_page_can_show_this_one_inside_it(portal):
    with urllib.request.urlopen(portal.base_url, timeout=10) as response:
        assert response.headers["X-Frame-Options"] == "DENY"
