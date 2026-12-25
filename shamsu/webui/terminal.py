"""Commands you type on the web page, and the app they start.

Typing a command here IS the permission for it, so nothing asks again. What
Shamsu refuses for everyone (`BLOCKED_PATTERNS`) is still refused, and every
command goes in the project's audit log.

Each command runs in its own shell with its output going to a file, and keeps
running when the page closes. Programs the agent left running are listed too,
so there is one place to see and stop them.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from shamsu.safety.audit import AuditLogger
from shamsu.safety.commands import classify_command, redact
from shamsu.safety.sandbox import Sandbox, SecurityError
from shamsu.tools import executor
from shamsu.tools.project_env import ProjectEnvironmentResolver
from shamsu.types import CommandRisk

#: What the page is sent: the end of the output, which is the part you read.
TAIL_BYTES = 100_000
#: A command stuck in a loop must not fill the disk.
MAX_LOG_BYTES = 50_000_000
KEEP_FINISHED = 15

_ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_LOCAL_URL = re.compile(r"https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1?\]):\d{2,5}[^\s'\"<>)\]]*")


@dataclass
class Job:
    job_id: str
    workspace: Path
    command: str
    folder: str
    log: Path
    process: subprocess.Popen
    started: float
    exit_code: int | None = None
    stopped: str = ""


class Terminal:
    """Every command started from this page, across projects."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def run(self, workspace: Path, command: str, folder: str = "") -> dict[str, Any]:
        workspace = Path(workspace).resolve()
        command = command.strip()
        if not command or "\n" in command or "\0" in command:
            raise ValueError("Type one command.")
        try:
            cwd = Sandbox(workspace).validate(folder or ".")
        except SecurityError as exc:
            raise ValueError("That folder is outside this project.") from exc
        if not cwd.is_dir():
            raise ValueError("That folder is not there any more.")

        # Every command is a new shell, so `cd` alone has to be remembered here.
        moved = re.fullmatch(r"cd(?:\s+(?:/d\s+)?(.+))?", command, re.IGNORECASE)
        if moved and not re.search(r"[&|;<>]", command):
            return {"folder": self._change_folder(workspace, cwd, (moved[1] or "").strip("\"' "))}

        audit = AuditLogger(workspace)
        details = {"command": command, "source": "web terminal"}
        if classify_command(command) == CommandRisk.BLOCKED:
            audit.log("command_run", "blocked", details=details)
            raise ValueError("Shamsu never runs this kind of command. Use your own terminal if you mean it.")
        doomed = executor.redirect_would_truncate(command, cwd, workspace)
        if doomed:
            audit.log("command_run", "blocked", details=details)
            raise ValueError(f"This would empty {doomed} with no way to undo it. Use >> to add to it.")
        audit.log("command_run", "approved", details=details)

        shell_line = executor._platform_command(
            ProjectEnvironmentResolver(workspace).resolve(command, cwd).command
        )
        job_id = uuid.uuid4().hex[:12]
        log = workspace / executor.PROCESS_DIR / f"web-{job_id}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        options: dict[str, Any] = (
            {"creationflags": subprocess.CREATE_NO_WINDOW}
            if sys.platform == "win32"
            else {"start_new_session": True}
        )
        with log.open("wb") as output:
            process = subprocess.Popen(  # noqa: S602 - a shell line is what was typed
                shell_line, shell=True, cwd=str(cwd), stdin=subprocess.DEVNULL,
                stdout=output, stderr=subprocess.STDOUT,
                # Without the first, Python keeps its output back until it exits.
                env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1"},
                **options,
            )
        job = Job(job_id, workspace, command, folder, log, process, time.time())
        # The same two registries the agent's background programs use: they are
        # what ends a program when Shamsu closes, and finds one after a crash.
        executor._DETACHED[process.pid] = (process, str(log))
        executor._DETACHED_WORKSPACES.add(str(workspace))
        executor._write_record(workspace, process.pid, command, cwd, log)
        with self._lock:
            self._jobs[job_id] = job
            finished = [item for item in self._jobs.values() if item.exit_code is not None]
            for old in finished[:-KEEP_FINISHED]:
                self._jobs.pop(old.job_id)
                with contextlib.suppress(OSError):
                    old.log.unlink(missing_ok=True)
        threading.Thread(target=self._watch, args=(job,), name="shamsu-web-command", daemon=True).start()
        return {"id": job_id, "folder": folder}

    @staticmethod
    def _change_folder(workspace: Path, cwd: Path, wanted: str) -> str:
        try:
            target = Sandbox(workspace).validate(cwd / wanted if wanted else workspace)
        except SecurityError as exc:
            raise ValueError("The terminal stays inside this project.") from exc
        if not target.is_dir():
            raise ValueError(f"There is no folder called {wanted}.")
        relative = os.path.relpath(target, workspace).replace("\\", "/")
        return "" if relative == "." else relative

    def _watch(self, job: Job) -> None:
        while True:
            try:
                code = job.process.wait(timeout=1)
                break
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    if job.log.stat().st_size > MAX_LOG_BYTES:
                        job.stopped = "Stopped: it printed more than 50 MB."
                        executor._kill_process_tree(job.process)
        executor._DETACHED.pop(job.process.pid, None)
        executor._forget_record(job.workspace, job.process.pid)
        job.exit_code = code

    def stop(self, workspace: Path, job_id: str) -> bool:
        workspace = Path(workspace).resolve()
        job = self._jobs.get(job_id)
        if job is not None and job.workspace == workspace:
            if job.exit_code is not None:
                return False
            job.stopped = "Stopped."
            executor._kill_process_tree(job.process)
            return True
        # Only a program on this project's own list, never any number sent in.
        for record in executor.background_processes(workspace):
            if job_id == f"pid-{record.get('pid')}":
                return executor.stop_background_process(workspace, int(record["pid"]))
        return False

    def listing(self, workspace: Path) -> dict[str, Any]:
        workspace = Path(workspace).resolve()
        jobs = [job for job in self._jobs.values() if job.workspace == workspace]
        mine = {job.process.pid for job in jobs}
        found = [
            {
                "id": job.job_id, "command": redact(job.command), "folder": job.folder,
                "started": job.started, "running": job.exit_code is None,
                "exit_code": job.exit_code, "note": job.stopped, "by": "you",
                **_output(job.log),
            }
            for job in jobs
        ]
        if (workspace / executor.PROCESS_DIR).is_dir():
            for record in executor.background_processes(workspace):
                if record.get("pid") in mine:
                    continue
                log = Path(str(record.get("log") or ""))
                inside = log.parent == workspace / executor.PROCESS_DIR
                found.append({
                    "id": f"pid-{record['pid']}", "command": redact(str(record.get("command") or "")),
                    "folder": "", "started": record.get("started") or 0, "running": True,
                    "exit_code": None, "note": "", "by": "shamsu",
                    **(_output(log) if inside else {"output": "", "cut": False, "url": ""}),
                })
        return {"jobs": sorted(found, key=lambda item: item["started"])}

    def stop_all(self) -> None:
        for job in list(self._jobs.values()):
            if job.exit_code is None:
                executor._kill_process_tree(job.process)
            with contextlib.suppress(OSError):
                job.log.unlink(missing_ok=True)


def _output(log: Path) -> dict[str, Any]:
    try:
        with log.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - TAIL_BYTES))
            raw = handle.read()
    except OSError:
        return {"output": "", "cut": False, "url": ""}
    text = _ESCAPES.sub("", raw.decode("utf-8", "replace")).replace("\r\n", "\n")
    # A progress bar rewrites its line with \r. Keep what it ended up saying.
    text = "\n".join(line.rstrip("\r").rsplit("\r", 1)[-1] for line in text.split("\n"))
    url = _LOCAL_URL.search(text)
    return {
        "output": redact(text), "cut": size > TAIL_BYTES,
        "url": _openable(url.group(0).rstrip(".,;")) if url else "",
    }


# -- preview ----------------------------------------------------------------


def _openable(url: str) -> str:
    """`0.0.0.0` means "every address"; a browser needs one it can open."""
    return re.sub(r"//(?:0\.0\.0\.0|\[::\])", "//127.0.0.1", url)


def preview_payload(terminal: Terminal, workspace: Path) -> dict[str, Any]:
    running = [
        {"url": job["url"], "command": job["command"], "id": job["id"]}
        for job in terminal.listing(workspace)["jobs"]
        if job["running"] and job["url"]
    ]
    return {"running": running, "command": start_command(Path(workspace))}


def start_command(workspace: Path) -> str:
    """How this project is usually started, or "" when that is not clear."""
    for folder, prefix in ((workspace, "npm"), *((workspace / name, f"npm --prefix {name}") for name in ("client", "frontend"))):
        try:
            scripts = json.loads((folder / "package.json").read_text(encoding="utf-8")).get("scripts") or {}
        except (OSError, ValueError, AttributeError):
            continue
        for name in ("dev", "start"):
            if name in scripts:
                return f"{prefix} run {name}"
    if (workspace / "manage.py").is_file():
        return "python manage.py runserver"
    if (workspace / "index.html").is_file():
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        return f"python3 -m http.server {port} --bind 127.0.0.1"
    return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any) -> None:
        return None


def check_page(url: str) -> dict[str, Any]:
    """Is an app answering, and does it allow being shown inside this page?

    Only addresses on this computer: anything else would let a page here be
    used to look around the network.
    """
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or parts.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Preview only opens apps running on this computer, like http://localhost:3000")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(url, timeout=5) as response:
            headers = response.headers
    except urllib.error.HTTPError as exc:
        headers = exc.headers  # an error page is still an app that is running
    except (OSError, ValueError):
        return {"up": False, "refuses": False}
    policy = headers.get("Content-Security-Policy", "")
    return {"up": True, "refuses": bool(headers.get("X-Frame-Options")) or "frame-ancestors" in policy}
