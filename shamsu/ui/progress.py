"""Safe visible progress reporting for CLI workflows."""
from __future__ import annotations

import time
from typing import Any

from rich.console import Console

from shamsu.safety.commands import redact
from shamsu.session.manager import SessionLogger


class ProgressReporter:
    def __init__(
        self,
        console: Console | None = None,
        session_logger: SessionLogger | None = None,
        title: str = "Agent",
        max_steps: int | None = None,
        verbose: bool = False,
    ) -> None:
        self.console = console
        self.session_logger = session_logger
        self.title = title
        self.max_steps = max_steps
        self.verbose = verbose
        self.step_index = 0
        self.started = time.monotonic()
        self.last_message = ""

    def start_task(self, title: str | None = None, max_steps: int | None = None) -> None:
        if title:
            self.title = title
        if max_steps is not None:
            self.max_steps = max_steps
        self.step(f"{self.title} started")

    def step(self, message: str, **payload: Any) -> None:
        self._emit("progress.step", message, payload)

    def tool_start(self, tool_name: str, args_summary: str = "") -> None:
        message = f"Using tool: {tool_name}"
        if args_summary:
            message = f"{message} ({args_summary})"
        self._emit("progress.tool_start", message, {"tool_name": tool_name, "args": args_summary})

    def tool_result(self, tool_name: str, result_summary: str, ok: bool = True) -> None:
        status = "ok" if ok else "failed"
        self._emit(
            "progress.tool_result",
            f"Tool result: {tool_name} {status} - {result_summary}",
            {"tool_name": tool_name, "ok": ok, "result": result_summary},
        )

    def command_start(self, command: str) -> None:
        self._emit("progress.command_start", f"Running command: {command}", {"command": command})

    def command_result(self, ok: bool, exit_code: int | None, summary: str) -> None:
        status = "succeeded" if ok else "failed"
        self._emit(
            "progress.command_result",
            f"Command {status}: {summary}",
            {"ok": ok, "exit_code": exit_code, "summary": summary},
        )

    def warning(self, message: str) -> None:
        self._emit("progress.warning", message, {})

    def done(self, message: str) -> None:
        self._emit("progress.done", message, {})

    def failed(self, message: str) -> None:
        self._emit("progress.failed", message, {})

    def heartbeat(self, phase: str = "working") -> None:
        elapsed = int(time.monotonic() - self.started)
        self._emit(
            "progress.heartbeat",
            f"Still working... phase={phase}, elapsed={elapsed}s, last={self.last_message or 'starting'}",
            {"phase": phase, "elapsed_seconds": elapsed, "last_action": self.last_message},
        )

    def _emit(self, kind: str, message: str, payload: dict[str, Any]) -> None:
        self.step_index += 1
        safe_message = redact(_truncate(message, 600))
        self.last_message = safe_message
        prefix = f"[{self.step_index}"
        if self.max_steps:
            prefix += f"/{self.max_steps}"
        prefix += "]"
        if self.console:
            style = "dim"
            if kind.endswith("failed") or payload.get("ok") is False:
                style = "yellow"
            self.console.print(f"[{style}]{prefix} {safe_message}[/{style}]")
        if self.session_logger:
            self.session_logger.log(
                "progress.event",
                {"kind": kind, **_compact_payload(payload)},
                safe_message,
                workflow_id="progress",
            )


def _compact_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {str(key): _truncate(redact(str(value)), 1000) for key, value in payload.items()}


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}... [truncated {len(text) - limit} chars]"
