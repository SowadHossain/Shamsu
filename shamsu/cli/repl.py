"""
Minimal REPL shell.

The selected workspace is the sandbox boundary for project reads and indexes.
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import contextlib
import difflib
import inspect
import json
import os
import re
import shlex
import signal
import threading
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx
from prompt_toolkit import PromptSession
from prompt_toolkit.completion import Completer, Completion, ThreadedCompleter
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.styles import Style
from rich.console import Console
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.table import Table
from rich.text import Text

from shamsu.abstract.service import REQUIRED_TOOL_MESSAGE, AbstractService
from shamsu.action_ledger.context import clear_current_run, get_current_run, set_current_run
from shamsu.action_ledger.ledger import start_run
from shamsu.diagnostics import doctor as diagnostics_doctor
from shamsu.diagnostics import setup as diagnostics_setup
from shamsu.diagnostics.digest import DiagnosticDigest
from shamsu.diagnostics.setup import DiagnosticsWorkspace
from shamsu.agents.code_edit_workflow import CodeEditWorkflow
from shamsu.agents.error_feedback_loop import ErrorFeedbackLoop
from shamsu.agents.full_pipeline import FullDjangoPipeline, FullPipelineResult
from shamsu.agents.plan_mode import PlanningWorkflow
from shamsu.cli.command_router import CommandRouter
from shamsu.cli.arguments import parse_args
from shamsu.cli.approval_ui import (
    get_permission_memory as _get_permission_memory,
    make_approval_manager,
)
from shamsu.cli.request_lifecycle import (
    finish_current_run as _finish_current_run,
    log_assistant_message as _log_assistant_message,
    log_event as _log_event,
)
from shamsu.cli.session_commands import handle_logs as _modular_handle_logs
from shamsu.cli.session_commands import handle_run as _modular_handle_run
from shamsu.cli.session_commands import handle_runs as _modular_handle_runs
from shamsu.context.manager import ContextBudgetManager
from shamsu.control.slot import job_slot
from shamsu.agents.task_execution_workflow import TaskExecutionResult, TaskExecutionWorkflow
from shamsu.indexer.policy import walk_workspace_files
from shamsu.llm.manager import LLMManager, LLMStalledError, ModelPullProgress
from shamsu.memory.service import MemoryService, REQUIRED_MEMORY_MESSAGE
from shamsu.integrations.telegram.local import (
    handle_remote_control_command,
    redact_remote_control_command,
)
from shamsu.memory.queue import flush_memory_queues, get_memory_queue
from shamsu.prd.input import (
    PRDParseError,
    extract_document_reference,
    is_prd_filename,
    parse_prd_file,
)
from shamsu.prd.project import build_project_spec
from shamsu.prd.state import create_generation_state, save_generation_state, state_path
from shamsu.retriever.search import NullSearchAgent, SearchAgent
from shamsu.tasks.state import MilestoneTask, list_task_ids, load_task
from shamsu.taskmaster.service import TaskmasterService
from shamsu.taskmaster.types import TaskmasterTask
from shamsu.skills.cli import handle_skills_command
from shamsu.runtime.doctor import find_ancestor_workspace, format_report, run_doctor
from shamsu.runtime.models import (
    DEFAULT_TIER,
    ModelTier,
    active_model_override,
    active_tier,
    clear_model_override,
    initialize_model_tier,
    model_for_role,
    set_model_override,
    set_model_tier,
    tier_ever_configured,
    tier_model_specs,
)
from shamsu.runtime.ollama import (
    collect_status,
    pull_model_streaming,
    repair_runtime,
    shutdown_if_last_session,
    start_ollama,
    status_text,
    wait_until_running,
)
from shamsu.cli.prompt_label import SURFACE_CLI, TITLE_MAX_CHARS, session_prompt_label
from shamsu.runtime.run_control import active_run_ids, cancel_run
from shamsu.runtime.settings import verbosity as saved_verbosity
from shamsu.runtime.session_registry import claim_ollama_ownership, register_session
from shamsu.safety import read_only
from shamsu.safety.approval import (
    ask_approval,
    ask_approval_menu,
    ask_tier_choice,
    on_prompt_close,
    on_prompt_open,
    prompt_is_active,
)
from shamsu.safety.autonomy import is_long_running_enabled, set_long_running_enabled
from shamsu.safety.sandbox import Sandbox, SecurityError
from shamsu.patch import git_apply as patch_git_apply
from shamsu.patch import types as patch_types
from shamsu.patch.engine import PatchEngine
from shamsu.patch.preview import print_diff_preview
from shamsu.diagnostics import swallowed
from shamsu.patch.rollback import latest_undoable_transaction
from shamsu.session.manager import SessionLogger, SessionManager
from shamsu.session.memory import is_affirmative, is_negative, strip_filler_prefix
from shamsu.templates.django.writer import DjangoProjectWriter
from shamsu.tools.browser import BrowserTool
from shamsu.tools.dev_server import is_dev_server_command
from shamsu.tools.web import (
    WebFetchResult,
    WebSearchFetchResult,
    WebSearchResult,
    WebServiceManager,
    WebTool,
    build_evidence_answer_prompt,
)
from shamsu.tools.codebase_memory import CodebaseMemoryAdapter
from shamsu.tools.django import DjangoSetupResult, DjangoSetupRunner, DjangoTestRunner
from shamsu.tools.executor import CommandRunner
from shamsu.tools.git import GitTool
from shamsu.tools.workspace import (
    DOCUMENT_EXTENSIONS,
    MentionResolver,
    mention_suggestions_cached,
)
from shamsu.ui.trace import emit_trace, read_trace_mode, write_trace_mode
from shamsu.agents.clarification import classify_reply, resolve_answer
from shamsu.types import (
    ApprovalRequest,
    ContextPack,
    ProjectSpec,
    RoutingDecision,
    TaskStepStatus,
)

if sys.platform == "win32":
    from prompt_toolkit.output.win32 import NoConsoleScreenBufferError
else:
    NoConsoleScreenBufferError = RuntimeError

EmptySearchAgent = NullSearchAgent


def _make_approval_manager(
    workspace: Path,
    session_logger: SessionLogger | None,
    console: Console,
    approval_func: Callable[[ApprovalRequest], bool] = ask_approval,
):
    """Compatibility facade; approval policy/UI ownership lives in approval_ui."""
    return make_approval_manager(
        workspace,
        session_logger,
        console,
        approval_func,
        menu_prompt_func=ask_approval_menu,
    )


# Subcommands that claim the bare word "run" in the REPL dispatcher (see the
# main loop below) - anything else starting with "run" (e.g. "run the tests")
# is ordinary English and falls through to the normal agent request path.
_RUN_SUBCOMMANDS = frozenset(
    {
        "last",
        "show",
        "timeline",
        "decisions",
        "tools",
        "commands",
        "context",
        "diff",
        "validate",
        "export",
        "clean",
        "narrative",
        "prompt",
        "cot",
    }
)


SYSTEM_COMMANDS = (
    "/help",
    "/tui",
    "/tui on",
    "/tui off",
    "/queue",
    "/queue add ",
    "/queue clear",
    "/remote_control",
    "/remote_control status",
    "/web",
    "/web status",
    "/web stop",
    "/approve",
    "/deny",
    "/remote_control connect",
    "/remote_control configure ",
    "/remote_control disconnect",
    "/remote_control repair",
    "/doctor",
    "/abstract status",
    "/abstract setup",
    "/abstract repair",
    "/abstract build",
    "/abstract refresh",
    "/abstract query ",
    "/abstract exports ",
    "/abstract imports ",
    "/abstract symbols ",
    "/abstract who-uses ",
    "/abstract impact ",
    "/diagnostics status",
    "/diagnostics setup",
    "/diagnostics repair",
    "/diagnostics last",
    "/diagnostics parse",
    "/diagnostics explain",
    "/diagnostics sources",
    "/memory status",
    "/memory setup",
    "/memory repair",
    "/memory remember ",
    "/memory search ",
    "/memory recent",
    "/memory forget ",
    "/memory summarize-session ",
    "/parse-prd ",
    "/plan",
    "/plan ",
    "/plan off",
    "/proceed",
    "/plan-prd ",
    "/build ",
    "/generate-django ",
    "/generate-prd ",
    "/models status",
    "/models pull",
    "/models repair",
    "/models tier",
    "/models tier light",
    "/models tier default",
    "/models tier heavy",
    "/models use ",
    "/models use tier",
    "/web search ",
    "/web setup",
    "/web status",
    "/web start",
    "/web stop",
    "/web restart",
    "/web open ",
    "/web summarize ",
    "/browse open ",
    "/browse read",
    "/browse click ",
    "/browse type ",
    "/browse screenshot",
    "/django setup ",
    "/django test ",
    "/django fix-tests ",
    "/compact",
    "/compact clear",
    "/clear",
    "/sessions list",
    "/sessions new",
    "/sessions current",
    "/sessions show ",
    "/sessions resume ",
    "/sessions rename ",
    "/sessions close",
    "/sessions export ",
    "/sessions trace",
    "/sessions summary",
    "/sessions memory",
    "/sessions search ",
    "/sessions fork",
    "/sessions fork ",
    "/sessions history ",
    "/sessions tree",
    "/permissions list",
    "/permissions clear",
    "/skills",
    "/skills list",
    "/skills show ",
    "/skills explain ",
    "/skills suggest ",
    "/mcp status",
    "/mcp servers",
    "/mcp tools ",
    "/mcp config",
    "/mcp reload",
    "/mcp auth logout ",
    "/milestones list",
    "/milestones show ",
    "/taskmaster status",
    "/taskmaster setup",
    "/taskmaster repair",
    "/prd parse ",
    "/prd status",
    "/prd reparse",
    "/tasks",
    "/tasks list",
    "/tasks next",
    "/tasks show ",
    "/tasks execute ",
    "/tasks continue",
    "/tasks mark-done ",
    "/tasks mark-blocked ",
    "/tasks mark-failed ",
    "/tasks dependencies ",
    "/tasks plan",
    "/autonomy status",
    "/autonomy on",
    "/autonomy off",
    "/trace status",
    "/trace on",
    "/trace off",
    "/trace normal",
    "/trace verbose",
    "/trace raw",
    "/debug on",
    "/debug off",
    "/debug status",
    "/audit-log tail",
    "/audit-log show ",
    "/audit-log grep ",
    "/audit-log export",
    "/audit-log open",
    "/diagnostics setup",
    "/diagnostics repair",
    "/diagnostics status",
    "/diagnostics last",
    "/diagnostics parse",
    "/diagnostics explain",
    "/diagnostics sources",
    "/patch status",
    "/patch preview ",
    "/patch apply ",
    "/patch rollback ",
    "/undo",
    "/patch journal",
    "/patch last",
    "/patch diff ",
    "/patch trash",
    "/patch clean-trash",
    "/log",
    "/log tail",
    "/logs",
    "/logs open",
    "/runs",
    "/run last",
    "/run narrative ",
    "/run report ",
    "/run prompt ",
    "/run cot ",
    "/run show ",
    "/run timeline ",
    "/run decisions ",
    "/run tools ",
    "/run commands ",
    "/run context ",
    "/run diff ",
    "/run validate ",
    "/run export ",
    "/run clean",
    "/context status",
    "/context budget",
    "/context meter",
    "/context inspect",
    "/context compact",
    "/context show",
    "/context window",
    "/context window ",
    "/set",
    "/set ",
    "/processes",
    "/processes stop ",
    "/processes stop all",
    "/edit ",
    "/fix ",
    "/test-gen ",
    "/audit ",
    "/docs ",
    "/exit",
)

_MODEL_COMPLETION_CACHE: tuple[float, tuple[str, ...]] = (0.0, ())
_MODEL_COMPLETION_LOCK = threading.Lock()
_MODEL_COMPLETION_REFRESHING = False


def _ctx_window_meta(window: int) -> str:
    """The one line shown beside a window in the completion dropdown.

    What it COSTS, not what it is - the number is already the label. No network
    and no model probe: this runs on a keystroke, and `_installed_model_names`
    records what happens when a completer reaches for the server (~2.1s, on the
    event loop, mid-word).
    """
    try:
        from shamsu.agents.simple_chat import output_reserve
        from shamsu.context.budget import ctx_window_for_model
        from shamsu.runtime.models import model_for_role
        from shamsu.runtime.settings import chat_model

        reserve = output_reserve(window)
        note = f"{window // 1024}k - {reserve:,} reply reserve"
        model = chat_model() or model_for_role("agent-chat")
        if window > ctx_window_for_model(model):
            note += " - MORE THAN THIS MODEL HOLDS"
        return note
    except Exception:  # noqa: BLE001 - a keystroke must never raise
        return f"{window // 1024}k"


class SlashCommandCompleter(Completer):
    def __init__(self, workspace: Path | None = None) -> None:
        self.workspace = workspace

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        token = text.rsplit(maxsplit=1)[-1] if text.strip() else text
        if token.startswith("@") and self.workspace is not None:
            prefix = token[1:]
            # `mention_suggestions_cached`, never `WorkspaceTool` directly: the
            # latter walks and sorts the whole workspace, and this runs once per
            # keystroke.
            for suggestion in mention_suggestions_cached(self.workspace, prefix):
                yield Completion(suggestion, start_position=-len(token))
            return
        if not text.startswith("/"):
            return
        lowered = text.lower()
        if lowered.startswith("/set "):
            from shamsu.runtime.settings import NUMERIC_LIMITS, numeric_limit

            fragment = text[len("/set ") :]
            if " " not in fragment.strip() and not fragment.endswith(" "):
                for name, (_floor, _default, description) in NUMERIC_LIMITS.items():
                    if name.startswith(fragment.lower()):
                        yield Completion(
                            name,
                            start_position=-len(fragment),
                            display_meta=description,
                        )
                return
            # Past the key: offer what it is NOW and what it falls back to, so
            # the two numbers worth typing never have to be remembered.
            name = fragment.split()[0].lower()
            if name in NUMERIC_LIMITS:
                typed = fragment[len(name) :].lstrip()
                _floor, default, _description = NUMERIC_LIMITS[name]
                now, fallback = f"{numeric_limit(name):g}", f"{default:g}"
                offers = [(now, "current" if now != fallback else "current (default)")]
                if fallback != now:
                    offers.append((fallback, "default"))
                offers.append(("default", "reset to default"))
                for candidate, meta in offers:
                    if candidate.startswith(typed.lower()):
                        yield Completion(
                            candidate, start_position=-len(typed), display_meta=meta
                        )
            return
        if lowered.startswith("/context window "):
            # The windows, offered rather than remembered. Every other way in
            # here accepts a free-typed integer, and a free-typed integer is
            # how `32786` got saved - one key away from 32768, silently legal,
            # and worth a ~6GB model reload on every call that did not share it.
            fragment = text[len("/context window ") :].strip()
            for offered in _OFFERED_WINDOWS:
                for form in (str(offered), f"{offered // 1024}k"):
                    if not fragment or form.startswith(fragment.lower()):
                        yield Completion(
                            form,
                            start_position=-len(fragment),
                            display=f"{offered:,}",
                            display_meta=_ctx_window_meta(offered),
                        )
                        break
            return
        if lowered.startswith("/models use "):
            fragment = text[len("/models use ") :]
            candidates = ["tier", *_installed_model_completion_names()]
            seen: set[str] = set()
            for candidate in candidates:
                if candidate in seen:
                    continue
                seen.add(candidate)
                if candidate.lower().startswith(fragment.lower()):
                    yield Completion(candidate, start_position=-len(fragment))
            return
        for command in SYSTEM_COMMANDS:
            if command.startswith(lowered):
                yield Completion(command, start_position=-len(text))


def _refresh_installed_model_names() -> None:
    """Re-probe the server off the completion path, and never raise into it."""
    global _MODEL_COMPLETION_CACHE, _MODEL_COMPLETION_REFRESHING
    try:
        status = collect_status()
        models = tuple(status.installed_models if status.server_running else ())
    except Exception:  # noqa: BLE001 - a dead server must not cost a keystroke
        # Keep whatever was last known and re-stamp it, so a server that is down
        # is retried once per TTL rather than on every key.
        models = _MODEL_COMPLETION_CACHE[1]
    with _MODEL_COMPLETION_LOCK:
        _MODEL_COMPLETION_CACHE = (time.monotonic(), models)
        _MODEL_COMPLETION_REFRESHING = False


def _installed_model_completion_names() -> tuple[str, ...]:
    """Whatever model names are known RIGHT NOW - refreshed in the background.

    This used to call `collect_status()` inline, which pings the Ollama server:
    measured at ~2.1 s, on the event loop thread, on a keystroke, and cached for
    only five seconds - so typing a model name froze, ran, then froze again
    mid-word. A completer has no business doing network I/O at all.

    Stale names are the right trade. The worst case is a model installed seconds
    ago missing from the dropdown until the next refresh lands; the name can
    still be typed in full, and `/models use` validates it properly either way.
    """
    global _MODEL_COMPLETION_REFRESHING
    with _MODEL_COMPLETION_LOCK:
        cached_at, cached = _MODEL_COMPLETION_CACHE
        # One refresh in flight at a time: `complete_while_typing` would
        # otherwise start a thread per keystroke against a slow server.
        start = (
            time.monotonic() - cached_at >= 5.0 and not _MODEL_COMPLETION_REFRESHING
        )
        if start:
            _MODEL_COMPLETION_REFRESHING = True
    if start:
        threading.Thread(
            target=_refresh_installed_model_names,
            name="shamsu-model-completion-refresh",
            daemon=True,
        ).start()
    return cached


def resolve_workspace(workspace_arg: str | None) -> Path:
    workspace = Path(workspace_arg).expanduser() if workspace_arg else Path.cwd()
    resolved = workspace.resolve()
    if not resolved.exists() or not resolved.is_dir():
        raise ValueError(f"Workspace does not exist or is not a directory: {resolved}")
    return resolved


def _print_help(console: Console) -> None:
    console.print(
        Panel(
            "\n".join(
                [
                    "Natural prompts:",
                    "  explain how auth works",
                    "  build the product from this PRD",
                    "  change the CLI banner text",
                    "  fix this traceback: <paste error>",
                    "  write tests for the parser",
                    "  audit this project for security issues",
                    "  update the README",
                    "  plan a dark-mode toggle    (make a plan first, review, then `proceed`)",
                    "",
                    "Commands:",
                    "  /doctor                   Diagnose install/workspace health (read-only)",
                    "  /abstract status          Show Codebase-Memory MCP + index health",
                    "  /abstract setup           Install the local Codebase-Memory MCP tool",
                    "  /abstract repair          Re-check health and rebuild the index if needed",
                    "  /abstract build|refresh   Build/refresh the workspace code-memory index",
                    "  /abstract query <text>    Structural search over the code graph",
                    "  /abstract exports|imports <file>",
                    "  /abstract symbols <name-or-file>",
                    "  /abstract who-uses <symbol>   Callers/importers of a symbol",
                    "  /abstract impact <symbol>     Edit impact / blast radius",
                    "  /diagnostics status      Show deterministic parser/compactor health",
                    "  /diagnostics setup       Initialize local diagnostics config",
                    "  /diagnostics repair      Re-check diagnostics helper setup",
                    "  /diagnostics last        Show latest compact ErrorPacket",
                    "  /diagnostics parse       Re-parse latest raw command log",
                    "  /diagnostics explain     Explain root selection policy",
                    "  /diagnostics sources     Show parser/helper chain for latest log",
                    "  /memory status           Show local project memory and optional Graphiti mirror",
                    "  /memory setup            Install/configure optional Graphiti mirror",
                    "  /memory repair           Re-check and repair optional Graphiti config",
                    "  /memory remember <text>  Store explicit durable memory",
                    "  /memory search <query>   Search local project memory",
                    "  /memory forget <query>   Forget/mark local project memory",
                    "  /parse-prd <file>         Parse a Markdown, TXT, or PDF PRD",
                    "  /plan                     Plan mode: your next prompt gets planned, not built",
                    "  /plan <task>              Plan that task now; review .shamsu/plans/*.md",
                    "  /plan off                 Leave plan mode",
                    "  /proceed                  Execute the last plan you approved",
                    "  /plan-prd <file>          Preview and approve a project plan",
                    "  /generate-django <file>   Generate deterministic Django backend files",
                    "  /generate-prd <file> --output <dir>",
                    "  /django setup [dir]       Install generated deps and run migrations",
                    "  /django test [dir]        Run generated Django tests",
                    "  /django fix-tests [dir]   Run tests and apply bug-fix loop",
                    "  /context status           Show model context windows and calibration",
                    "  /context budget           Show last model call's token budget",
                    "  /context meter            Live context meter, counters and efficiency",
                    "  /context inspect          Detailed budget breakdown",
                    "  /context compact          Show auto-compact threshold and last status",
                    "  /clear                    Start the model fresh (transcript is kept)",
                    "  /context show             Show observability + what the working trace surfaces",
                    "  /models status            Show local Ollama/model status",
                    "  /models pull              Pull missing local models",
                    "  /models repair            Start Ollama and pull missing models",
                    "  /models tier [light|default|heavy]  Show or switch model tier",
                    "  /models use <model>|tier   Pin an installed Ollama model or return to tiers",
                    "  /set [name] [value]       Show or change a limit (rounds, turn budget, approvals)",
                    "  /processes [stop <pid>|stop all]  Background servers this workspace started",
                    "  /web search <query>       Search the web with approval",
                    "  /web open <url>           Fetch and summarize a web page",
                    "  /web summarize <url>      Alias for /web open",
                    "  /browse open <url>        Open a page in the local browser",
                    "  /browse read              Read the current browser page",
                    "  /browse click <selector>  Click the current page",
                    "  /browse type <selector> <text>",
                    "  /browse screenshot        Save a browser screenshot",
                    "  /sessions list            List workspace sessions",
                    "  /sessions new [title]     Start a fresh session, keeping the current one",
                    "  /sessions current         Show current session",
                    "  /sessions show <id>       Show session metadata",
                    "  /sessions resume <id>     Resume another session",
                    "  /sessions rename <id> <title>",
                    "  /sessions close [id]      Close a session",
                    "  /sessions export <id>     Export redacted session bundle",
                    "  /sessions trace [id]      Show structured action log (no hidden reasoning)",
                    "  /sessions summary [id]    Show the session summary",
                    "  /sessions memory [id]     Show local session memory records",
                    "  /sessions search <query>  Search titles, summaries, messages, memory",
                    "  /permissions list         Show remembered 'always allow' decisions",
                    "  /permissions clear        Forget all remembered approval decisions",
                    "  /skills list              Show bundled, user, and workspace skills",
                    "  /skills show <name>       Show one skill's instructions and policy",
                    "  /skills explain <prompt>  Preview deterministic skill selection",
                    "  /skills suggest <prompt>  Alias for explain; shows skill names to use",
                    "  /mcp status              Connect to configured external MCP servers",
                    "  /mcp tools [server]      List discovered external tools",
                    "  /mcp config              Show MCP config locations and safe settings",
                    "  /mcp reload              Reload config and reconnect servers",
                    "  /mcp auth logout <name>  Clear a server's OAuth credentials",
                    "  /milestones list          List tracked internal multi-step milestones",
                    "  /milestones show <id>     Show a milestone's steps, phase, and blockers",
                    "  /taskmaster status        Show Taskmaster install/provider health",
                    "  /taskmaster setup         Install/configure local Taskmaster (Ollama-only)",
                    "  /taskmaster repair        Re-check and repair Taskmaster config",
                    "  /prd parse <file>         Parse a PRD into a Taskmaster task graph",
                    "  /prd status               Show last-parsed PRD and task graph summary",
                    "  /prd reparse [file]       Force Taskmaster to reparse the PRD",
                    "  /tasks                    List Taskmaster tasks (status/priority/deps)",
                    "  /tasks next               Show the next unblocked Taskmaster task",
                    "  /tasks show <id>          Show one Taskmaster task's detail",
                    '  /tasks continue [--all] [--verify "<cmd>"]  Run the next task through SHAMSU',
                    "  /tasks mark-done <id>     Explicitly accept a task without verification",
                    "  /tasks mark-blocked <id> <reason>",
                    "  /tasks mark-failed <id> <reason>",
                    "  /tasks dependencies <id>  Show a task's dependencies and their status",
                    "  /tasks plan               Show the task order / dependency graph",
                    "  /autonomy status          Show whether long-running mode is on",
                    "  /autonomy on|off          Toggle long-running autonomous mode for this workspace",
                    "  /diagnostics status       Show diagnostic helper availability (Drain3, etc.)",
                    "  /diagnostics setup        Install optional local diagnostic helpers",
                    "  /diagnostics repair       Re-check diagnostic helpers and print repair steps",
                    "  /diagnostics last         Show the latest parsed ErrorPacket",
                    "  /diagnostics parse        Re-parse the latest command output",
                    "  /diagnostics explain      Explain the deterministic root-cause selection",
                    "  /diagnostics sources      Show which parser handled the latest output",
                    "  /patch status             Show git-apply availability, trash, last transaction",
                    "  /patch preview <file>     Preview a diff or change-request JSON without applying it",
                    "  /patch apply <file>       Apply a change-request JSON through the mutation engine",
                    "  /undo                     Undo the most recent file change",
                    "  /patch rollback <id>      Restore every file a transaction touched",
                    "  /patch journal            List all recorded transactions",
                    "  /patch last               Show the most recent transaction",
                    "  /patch diff <id>          Show the diff applied by a transaction",
                    "  /patch trash              List files moved to .shamsu/trash",
                    "  /patch clean-trash        Permanently delete everything in trash (with approval)",
                    "  /trace on|off|verbose|raw Set the visible working trace (raw = debug: route, plan, tool calls/outputs, raw content)",
                    "  /debug on|off             Toggle a rich debug trace (route, model, plan, tool calls, tool outputs, file changes)",
                    "  /log tail                 Show recent session events",
                    "  /logs                     Where this project's logs live, and the detail level",
                    "  /logs open                Show every log path under .shamsu",
                    "  /audit-log tail [n]       Tail the detailed per-step audit trail (.shamsu/audit)",
                    "  /audit-log show <session> Show one session's full audit trail",
                    "  /audit-log grep <query>   Search the audit trail",
                    "  /audit-log export [path]  Export the audit trail to JSONL",
                    "  /audit-log open           Show the audit log locations",
                    "  /runs [n]                 List recent ActionLedger runs (local debug/audit log)",
                    "  /run last                 Show the latest run's summary",
                    "  /run report [run-id]      Read the human report (narrative is an alias)",
                    "  /run prompt [run-id]      Show verbose-mode model prompt evidence",
                    "  /run cot [run-id]         Show verbose-mode reasoning evidence",
                    "  /run show <run-id>        Show a run's manifest and summary",
                    "  /run timeline <run-id>    Show a run's chronological events",
                    "  /run decisions <run-id>   Show a run's decision summaries",
                    "  /run tools <run-id>       Show a run's tool calls and outcomes",
                    "  /run commands <run-id>    Show a run's commands, exit codes, log paths",
                    "  /run context <run-id>     Show a run's safe context preview",
                    "  /run diff <run-id>        Show a run's patch/mutation references",
                    "  /run validate <run-id>    Validate a run's artifact integrity",
                    "  /run export <run-id>      Export a run to a redacted zip + markdown report",
                    "  /run clean                Delete runs older than the retention window (asks for approval)",
                    "  /edit <request>           Force code-edit workflow",
                    "  /fix <bug/traceback>      Force bug-fix workflow",
                    "  /test-gen <request>       Force test-generation workflow",
                    "  /audit <request>          Force audit workflow",
                    "  /docs <request>           Force README documentation workflow",
                "  /help                     Show commands",
                "  /remote_control           Enable Telegram remote control",
                "  /web                      Open the local web view",
                "  /approve | /deny          Answer a pending approval",
                    "  /exit                     Quit",
                    "",
                    "File edits are previewed and require approval before applying.",
                ]
            ),
            title="SHAMSU Commands",
        )
    )


def _build_search_agent(
    workspace: Path,
    session_logger: SessionLogger | None = None,
) -> tuple[SearchAgent | EmptySearchAgent, bool]:
    """Search with external graph retrieval plus local semantic degradation."""
    gate = AbstractService(workspace).ensure_ready()
    status = gate.status
    uses_external_index = bool(
        status and status.health.ok and status.index.exists and not status.index.stale
    )
    search = SearchAgent(workspace)
    search.external_enabled = uses_external_index
    return search, uses_external_index


def _handle_parse_prd(user_input: str, workspace: Path, console: Console) -> None:
    _, _, path_text = user_input.partition(" ")
    cleaned_path = path_text.strip().strip('"').strip("'")
    if not cleaned_path:
        console.print("[red]Usage: parse-prd <file>[/red]")
        return
    try:
        file_path = _resolve_workspace_file(cleaned_path, workspace)
    except SecurityError as exc:
        console.print(f"[red]{exc}[/red]", soft_wrap=True)
        return
    if not file_path.exists() or not file_path.is_file():
        console.print(f"[red]File not found: {file_path}[/red]")
        return
    try:
        parsed = parse_prd_file(file_path)
    except PRDParseError as exc:
        console.print(f"[red]{exc}[/red]", soft_wrap=True)
        return
    console.print(f"Title: {parsed.title}")
    console.print(json.dumps(parsed.sections, indent=2))


def _handle_plan_prd(
    user_input: str,
    workspace: Path,
    console: Console,
    approval_func: Callable[[ApprovalRequest], bool] = ask_approval,
    session_logger: SessionLogger | None = None,
) -> None:
    _, _, path_text = user_input.partition(" ")
    cleaned_path = path_text.strip().strip('"').strip("'")
    if not cleaned_path:
        console.print("[red]Usage: plan-prd <file>[/red]")
        return
    try:
        file_path = _resolve_workspace_file(cleaned_path, workspace)
    except SecurityError as exc:
        console.print(f"[red]{exc}[/red]", soft_wrap=True)
        return
    if not file_path.exists() or not file_path.is_file():
        console.print(f"[red]File not found: {file_path}[/red]")
        return
    try:
        parsed = parse_prd_file(file_path)
    except PRDParseError as exc:
        console.print(f"[red]{exc}[/red]", soft_wrap=True)
        return

    _log_event(
        session_logger,
        "prd.parsed",
        {"path": str(file_path), "title": parsed.title, "sections": list(parsed.sections)},
        f"Parsed PRD {file_path.name}",
        workflow_id="plan-prd",
    )
    spec = build_project_spec(parsed)
    _log_event(
        session_logger,
        "project.planned",
        {
            "project": spec.project_name,
            "app": spec.app_name,
            "entities": [entity.name for entity in spec.entities],
            "endpoints": [endpoint.path for endpoint in spec.endpoints],
            "pages": [page.name for page in spec.pages],
            "files": [file.path for file in spec.generation_order],
        },
        f"Built project plan for {spec.project_name}",
        workflow_id="plan-prd",
    )
    _print_project_plan(spec, console)
    if not spec.generation_ready:
        console.print(f"[yellow]Needs input: {spec.clarification_question}[/yellow]")
        return
    request = ApprovalRequest(
        action_type="file_write",
        description="Record this PRD project plan as approved for future generation.",
        risk_level="medium",
        preview=_project_plan_summary(spec),
        working_dir=str(workspace),
        reason="M3 only stores resume metadata; it does not generate project files.",
        target_paths=[state_path(workspace).relative_to(workspace).as_posix()],
    )
    approved = _make_approval_manager(workspace, session_logger, console, approval_func).ask(
        request
    )
    if not approved:
        console.print("[yellow]Project plan was not approved. No state was written.[/yellow]")
        return

    state = create_generation_state(spec, file_path, workspace, accepted=True)
    path = save_generation_state(state, workspace)
    console.print(f"[green]Project plan approved and saved: {path}[/green]")


def _handle_generate_django(
    user_input: str,
    workspace: Path,
    console: Console,
    approval_func: Callable[[ApprovalRequest], bool] = ask_approval,
    session_logger: SessionLogger | None = None,
) -> None:
    _, _, path_text = user_input.partition(" ")
    cleaned_path = path_text.strip().strip('"').strip("'")
    if not cleaned_path:
        console.print("[red]Usage: generate-django <file>[/red]")
        return
    try:
        file_path = _resolve_workspace_file(cleaned_path, workspace)
    except SecurityError as exc:
        console.print(f"[red]{exc}[/red]", soft_wrap=True)
        return
    if not file_path.exists() or not file_path.is_file():
        console.print(f"[red]File not found: {file_path}[/red]")
        return
    try:
        parsed = parse_prd_file(file_path)
    except PRDParseError as exc:
        console.print(f"[red]{exc}[/red]", soft_wrap=True)
        return
    _log_event(
        session_logger,
        "prd.parsed",
        {"path": str(file_path), "title": parsed.title, "sections": list(parsed.sections)},
        f"Parsed PRD {file_path.name}",
        workflow_id="generate-django",
    )
    spec = build_project_spec(parsed, request_text="Use the Django backend blueprint.")
    _log_event(
        session_logger,
        "project.planned",
        {
            "project": spec.project_name,
            "app": spec.app_name,
            "entities": [entity.name for entity in spec.entities],
            "files": [file.path for file in spec.generation_order],
        },
        f"Built project plan for {spec.project_name}",
        workflow_id="generate-django",
    )
    _print_project_plan(spec, console)
    if not spec.generation_ready:
        console.print(f"[yellow]Generation stopped: {spec.clarification_question}[/yellow]")
        return
    writer = DjangoProjectWriter(
        workspace,
        approval_func=approval_func,
        session_logger=session_logger,
        approval_manager=_make_approval_manager(workspace, session_logger, console, approval_func),
    )
    try:
        state = writer.write_project(spec, file_path)
    except (PermissionError, ValueError) as exc:
        console.print(f"[yellow]{exc}[/yellow]")
        return
    diagnostics = writer.check_project(spec)
    done = [step.file.path for step in state.generation_order if step.status.value == "done"]
    console.print(Panel("\n".join(f"- {path}" for path in done), title="Django Files Written"))
    if diagnostics:
        table = Table(title="Backend Consistency Diagnostics")
        table.add_column("File")
        table.add_column("Symbol")
        table.add_column("Message")
        for diagnostic in diagnostics:
            table.add_row(diagnostic.file_path, diagnostic.symbol, diagnostic.message)
        console.print(table)
    else:
        console.print("[green]Backend consistency check passed.[/green]")


async def _handle_generate_prd(
    user_input: str,
    workspace: Path,
    console: Console,
    session_logger: SessionLogger | None = None,
) -> None:
    try:
        prd_path, output_dir = _parse_generate_prd_args(user_input)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]", soft_wrap=True)
        return
    async with _one_job(workspace, console, session_logger):
        search, _uses_real_index = _build_search_agent(workspace, session_logger)
        result = await FullDjangoPipeline(
            workspace,
            search=search,
            session_logger=session_logger,
            approval_func=lambda request: ask_approval(request, console=console),
            long_running=is_long_running_enabled(workspace),
            generate=_pipeline_generate(session_logger),
        ).run(prd_path, target_dir=output_dir)
    _print_full_pipeline_result(result, console)


def _pipeline_generate(session_logger: SessionLogger | None):
    """A blocking (system, user, schema) -> raw-JSON generator backed by the coder
    model, so the freeform/scaffold pipeline can drive generation from its worker
    thread. Without this the FREEFORM strategy has no model wired and cannot build
    - the reason the template scaffolds used to be the only working path."""
    ledger = get_current_run()
    timeout_seconds = float(os.environ.get("SHAMSU_FREEFORM_MODEL_TIMEOUT_SECONDS", "180"))

    def _generate(system: str, user: str, schema: dict) -> str:
        async def _call() -> str:
            return await asyncio.wait_for(
                LLMManager(session_logger=session_logger, action_ledger=ledger).generate_structured(
                    "coder",
                    system,
                    user,
                    schema,
                    num_predict=_structured_num_predict_for(system, schema),
                ),
                timeout=timeout_seconds,
            )

        try:
            return asyncio.run(_call())
        except asyncio.TimeoutError as exc:
            if ledger:
                ledger.log_event(
                    "freeform_model_call_timed_out",
                    role="coder",
                    timeout_seconds=timeout_seconds,
                )
            raise TimeoutError(
                f"Freeform model call timed out after {timeout_seconds:.0f}s"
            ) from exc

    return _generate


def _freeform_num_predict() -> int:
    raw = os.environ.get("SHAMSU_FREEFORM_NUM_PREDICT", "8192")
    try:
        value = int(raw)
    except ValueError:
        return 8192
    return max(1024, value)


def _structured_num_predict_for(system: str, schema: dict) -> int:
    if "STRICT DEBUG MODE" in (system or ""):
        return _env_int_at_least("SHAMSU_REPAIR_NUM_PREDICT", 1024, 256)
    properties = (schema or {}).get("properties")
    if isinstance(properties, dict) and "files" in properties:
        return _env_int_at_least("SHAMSU_FREEFORM_PLAN_NUM_PREDICT", 2048, 512)
    return _freeform_num_predict()


def _env_int_at_least(name: str, default: int, minimum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return max(minimum, value)


def _parse_generate_prd_args(user_input: str) -> tuple[str, str]:
    parts = shlex.split(user_input)
    if len(parts) < 2:
        raise ValueError("Usage: generate-prd <file> --output <dir>")
    prd_path = parts[1]
    output_dir = "."
    if "--output" in parts:
        index = parts.index("--output")
        if index + 1 >= len(parts):
            raise ValueError("Usage: generate-prd <file> --output <dir>")
        output_dir = parts[index + 1]
    return prd_path, output_dir


def _print_full_pipeline_result(result: FullPipelineResult, console: Console) -> None:
    table = Table(title="Full Project Pipeline")
    table.add_column("Step")
    table.add_column("Status")
    table.add_row("Project", result.project.project_name if result.project else "not built")
    if result.project:
        table.add_row("Category", result.project.category or result.project.archetype.value)
    table.add_row("Target", str(result.target_dir))
    table.add_row("Files", str(len(result.written_files or [])))
    table.add_row("Diagnostics", str(len(result.diagnostics or [])))
    if result.preview_url:
        table.add_row("Preview", result.preview_url)
    if result.setup_result:
        table.add_row("Setup", "ok" if result.setup_result.ok else "failed")
    if result.test_result:
        table.add_row(
            "Tests", f"{result.test_result.passed} passed, {result.test_result.failed} failed"
        )
    if result.dod_result:
        if result.dod_result.required_failures:
            dod_status = "failed: " + ", ".join(
                item.item_id for item in result.dod_result.required_failures
            )
        elif result.dod_result.required_unverified:
            dod_status = "unverified: " + ", ".join(
                item.item_id for item in result.dod_result.required_unverified
            )
        else:
            dod_status = "ok"
        table.add_row("Definition of Done", dod_status)
    table.add_row("Result", "success" if result.success else "failed")
    console.print(table)
    if result.dod_result:
        dod_table = Table(title="Definition of Done")
        dod_table.add_column("Item")
        dod_table.add_column("Severity")
        dod_table.add_column("Status")
        dod_table.add_column("Detail")
        for item in result.dod_result.results:
            dod_table.add_row(
                item.item_id,
                item.severity,
                "pass" if item.passed else "fail",
                item.detail,
            )
        console.print(dod_table)
    if result.error:
        console.print(Panel(result.error, title="Pipeline Error", border_style="red"))


def _print_project_plan(spec: ProjectSpec, console: Console) -> None:
    console.print(Panel(_project_plan_summary(spec), title="Project Plan"))

    entities = Table(title="Entities")
    entities.add_column("Entity")
    entities.add_column("Fields")
    entities.add_column("Relationships")
    for entity in spec.entities:
        fields = ", ".join(f"{field.name}:{field.django_type}" for field in entity.fields)
        entities.add_row(entity.name, fields, ", ".join(entity.relationships) or "-")
    console.print(entities)

    endpoints = Table(title="Endpoints")
    endpoints.add_column("Method")
    endpoints.add_column("Path")
    endpoints.add_column("Resource")
    endpoints.add_column("Auth")
    for endpoint in spec.endpoints:
        endpoints.add_row(
            endpoint.method,
            endpoint.path,
            endpoint.resource,
            "yes" if endpoint.auth_required else "no",
        )
    console.print(endpoints)

    pages = Table(title="Pages")
    pages.add_column("Name")
    pages.add_column("Type")
    pages.add_column("Resource")
    pages.add_column("Login")
    for page in spec.pages:
        pages.add_row(
            page.name,
            page.page_type,
            page.resource or "-",
            "yes" if page.requires_login else "no",
        )
    console.print(pages)

    files = Table(title="Generation Order")
    files.add_column("#")
    files.add_column("Path")
    files.add_column("Generator")
    files.add_column("Specialist")
    for index, file_spec in enumerate(spec.generation_order, start=1):
        files.add_row(
            str(index),
            file_spec.path,
            file_spec.generator,
            file_spec.specialist or "-",
        )
    console.print(files)


def _project_plan_summary(spec: ProjectSpec) -> str:
    contract = getattr(spec, "prd_contract", None)
    lines = [
        f"Project: {spec.project_name}",
        f"App: {spec.app_name}",
        f"Theme: {spec.theme}",
        f"Status: {'ready' if spec.generation_ready else 'needs input'}",
        f"Entities: {len(spec.entities)}",
        f"Endpoints: {len(spec.endpoints)}",
        f"Pages: {len(spec.pages)}",
        f"Files planned: {len(spec.generation_order)}",
    ]
    if contract is not None:
        lines.append(f"Extraction confidence: {contract.extraction_confidence:.0%}")
        lines.extend(f"Extraction warning: {item}" for item in contract.extraction_warnings)
    lines.extend(f"Assumption: {item}" for item in spec.assumptions)
    if spec.clarification_question:
        lines.append(f"Question: {spec.clarification_question}")
    return "\n".join(lines)


def _resolve_workspace_file(path_text: str, workspace: Path) -> Path:
    return Sandbox(workspace).validate(path_text)


def _ensure_code_memory_ready_at_startup(workspace: Path, console: Console) -> None:
    """Startup-time Codebase-Memory MCP check: auto-build/refresh the index so
    the first real prompt doesn't pay that cost, and surface the exact
    required-tool message immediately if the tool itself is unavailable.

    Best-effort: an unexpected error here must never prevent SHAMSU from
    starting - it's surfaced as a warning, and `/abstract repair` / `/doctor`
    remain available to investigate."""
    try:
        service = AbstractService(workspace)
        health = service.adapter.healthcheck(workspace)
        if not health.ok:
            service.status()
            console.print(f"[yellow]{REQUIRED_TOOL_MESSAGE}[/yellow]")
            return
        index = service.index_status()
        if not index.exists:
            label = "[dim]Code memory: building...[/dim]"
        elif index.stale:
            label = "[dim]Code memory: refreshing...[/dim]"
        else:
            console.print("[dim]Code memory: ready[/dim]")
            return
        with console.status(label, spinner="dots"):
            gate = service.ensure_ready()
        if gate.allowed:
            console.print("[dim]Code memory: ready[/dim]")
        else:
            console.print("[yellow]Code memory: failed, run /abstract repair[/yellow]")
    except Exception as exc:
        console.print(
            f"[yellow]Code memory: startup check failed ({exc}). Run /abstract repair or /doctor.[/yellow]"
        )


def _handle_doctor(workspace: Path, console: Console) -> None:
    report = run_doctor(workspace=workspace)
    console.print(format_report(report))


def _handle_abstract(user_input: str, workspace: Path, console: Console) -> None:
    _, _, rest = user_input.partition(" ")
    parts = rest.strip().split(maxsplit=1)
    subcommand = parts[0].lower() if parts else ""
    argument = parts[1].strip() if len(parts) > 1 else ""
    service = AbstractService(workspace)

    if subcommand == "status":
        status = service.status()
        queue_status = get_memory_queue(workspace).status()
        console.print(
            f"Codebase-Memory available: {status.health.available} ({status.health.message})"
        )
        console.print(f"Mirror queue: {queue_status['pending']}/{queue_status['capacity']} pending")
        console.print(
            f"Index: {'stale' if status.index.stale else 'fresh'} - {status.index.message}"
        )
        console.print(f"Normal code-agent mode allowed: {status.normal_mode_allowed}")
        console.print(
            f"Retrieval mode: {status.retrieval_mode}{' (degraded)' if status.degraded else ''}"
        )
        return
    if subcommand == "setup":
        result = service.setup()
        console.print(
            "[green]Setup complete.[/green]"
            if result.get("ok")
            else f"[red]Setup failed: {result.get('error', result)}[/red]"
        )
        return
    if subcommand == "repair":
        result = service.repair()
        console.print(
            "[green]Repair complete.[/green]"
            if result.get("ok")
            else f"[red]Repair failed: {result.get('message', result)}[/red]"
        )
        return
    if subcommand == "build":
        console.print(service.build())
        return
    if subcommand == "refresh":
        console.print(service.refresh())
        return
    if subcommand == "query":
        if not argument:
            console.print("[red]Usage: /abstract query <query>[/red]")
            return
        console.print(service.adapter.query(workspace, argument))
        return
    if subcommand == "exports":
        console.print(service.adapter.get_exports(workspace, argument))
        return
    if subcommand == "imports":
        console.print(service.adapter.get_imports(workspace, argument))
        return
    if subcommand == "symbols":
        console.print(service.adapter.get_symbols(workspace, argument))
        return
    if subcommand == "who-uses":
        console.print(service.adapter.get_references(workspace, argument))
        return
    if subcommand == "impact":
        console.print(service.adapter.get_impact(workspace, argument))
        return
    console.print(
        "[red]Usage: /abstract status|setup|repair|build|refresh|query|exports|imports|symbols|who-uses|impact[/red]"
    )


def _ensure_graphiti_ready_at_startup(workspace: Path, console: Console) -> None:
    try:
        service = MemoryService(workspace)
        # Graphiti is an optional mirror. This is a no-op unless explicitly
        # enabled/configured; SQLite project memory is the normal path.
        service.ensure_backend_started()
        if service.healthcheck().ok:
            console.print("[dim]Project memory: SQLite ready; Graphiti mirror ready[/dim]")
        else:
            console.print("[dim]Project memory: SQLite ready[/dim]")
    except Exception as exc:
        console.print(
            f"[yellow]Project memory startup check failed ({exc}). Local memory will retry on use.[/yellow]"
        )


def _memory_command_allowed(normalized_input: str) -> bool:
    lowered = normalized_input.lower()
    return (
        lowered in {"help", "doctor", "exit", "quit"}
        or lowered.startswith("memory")
        or lowered.startswith("diagnostics")
        or lowered.startswith("patch")
        or lowered.startswith("taskmaster")
    )


def _handle_memory(
    user_input: str,
    workspace: Path,
    console: Console,
    session_logger: SessionLogger | None = None,
) -> None:
    _, _, rest = user_input.partition(" ")
    parts = rest.strip().split(maxsplit=1)
    subcommand = parts[0].lower() if parts else "status"
    argument = parts[1].strip() if len(parts) > 1 else ""
    service = MemoryService(workspace)

    if subcommand == "status":
        status = service.status()
        console.print("Local SQLite: available")
        console.print(f"Graphiti mirror: {'enabled' if service.graphiti_enabled else 'disabled'}")
        console.print(f"Graphiti health: {status.health.available} ({status.health.message})")
        console.print(f"Config: {status.health.config_path or service._config_path()}")
        console.print(f"Workspace memory path: {status.memory_path}")
        console.print(f"Normal agent mode allowed: {status.normal_mode_allowed}")
        return
    if subcommand == "setup":
        result = service.setup()
        if result.get("ok"):
            console.print("[green]Graphiti setup complete.[/green]")
        else:
            reason = (
                result.get("error") or result.get("manual_steps") or result.get("message") or result
            )
            console.print(f"[red]Graphiti setup failed: {reason}[/red]")
        return
    if subcommand == "repair":
        result = service.repair()
        if result.get("ok"):
            console.print("[green]Graphiti repair complete.[/green]")
        else:
            reason = (
                result.get("manual_steps") or result.get("message") or result.get("error") or result
            )
            console.print(f"[red]Graphiti repair failed: {reason}[/red]")
        return
    if subcommand == "remember":
        if not argument:
            console.print("[red]Usage: /memory remember <text>[/red]")
            return
        # When there's an active session, route through the session bridge so the
        # explicit memory is also recorded in the session's local memory.jsonl.
        if session_logger is not None:
            bridge = session_logger.save_long_term_memory(
                "user_preference",
                argument,
                {"reason": "explicit_remember", "explicit": True, "confidence": 1.0},
            )
            outcome = bridge.get("long_term") or {}
            if outcome.get("ok"):
                message = (
                    "Memory already existed."
                    if outcome.get("deduped")
                    else (
                        "Memory stored locally; Graphiti mirror queued."
                        if outcome.get("queued")
                        else "Memory stored locally."
                    )
                )
                console.print(f"[green]{message}[/green]")
            elif bridge.get("local"):
                console.print(
                    "[green]Saved to session memory (long-term backend unavailable).[/green]"
                )
            else:
                console.print(
                    f"[yellow]Memory not stored: {outcome.get('reason') or outcome.get('error') or 'skipped'}[/yellow]"
                )
            return
        result = get_memory_queue(workspace).enqueue(
            argument,
            "user_preference",
            {"reason": "explicit_remember", "explicit": True, "confidence": 1.0},
        )
        if result.get("ok"):
            console.print(
                "[green]Memory stored.[/green]"
                if not result.get("deduped")
                else "[green]Memory already existed.[/green]"
            )
        else:
            console.print(
                f"[yellow]Memory not stored: {result.get('reason') or result.get('error') or result}[/yellow]"
            )
        return
    if subcommand in {"search", "recent"}:
        query = argument or "recent durable SHAMSU memory"
        result = service.search(query, limit=8)
        if not result.get("ok"):
            console.print(f"[red]Memory search failed: {result.get('error') or result}[/red]")
            return
        rows = result.get("results", [])
        if not rows:
            console.print("[dim]No project memories found.[/dim]")
            return
        table = Table(title="Project Memory")
        table.add_column("ID")
        table.add_column("Memory")
        for item in rows[:8]:
            if isinstance(item, dict):
                memory_id = str(item.get("id") or item.get("uuid") or "")
                text = str(item.get("text") or item.get("fact") or item)
            else:
                memory_id = ""
                text = str(item)
            table.add_row(
                memory_id,
                text[:240],
            )
        console.print(table)
        return
    if subcommand == "forget":
        if not argument:
            console.print("[red]Usage: /memory forget <memory-id-or-query>[/red]")
            return
        result = service.forget(argument)
        console.print(
            "[green]Forget request completed.[/green]"
            if result.get("ok")
            else f"[yellow]Forget request not completed: {result.get('error') or result}[/yellow]"
        )
        return
    if subcommand == "summarize-session":
        if not argument:
            console.print("[red]Usage: /memory summarize-session <session-id>[/red]")
            return
        result = service.summarize_session(argument)
        console.print(
            "[green]Session summary stored.[/green]"
            if result.get("ok")
            else f"[yellow]Session summary not stored: {result.get('error') or result}[/yellow]"
        )
        return
    console.print(
        "[red]Usage: /memory status|setup|repair|remember|search|recent|forget|summarize-session[/red]"
    )


def _handle_permissions(user_input: str, workspace: Path, console: Console) -> None:
    parts = user_input.split(maxsplit=1)
    command = parts[1].strip().lower() if len(parts) > 1 else "list"
    memory = _get_permission_memory(workspace)
    if command == "clear":
        memory.forget_all()
        console.print("[green]Forgot all remembered approval decisions.[/green]")
        return
    if command == "list":
        remembered = memory.list_remembered()
        if not remembered:
            console.print("[dim]No remembered approval decisions for this workspace.[/dim]")
            return
        table = Table(title="Remembered Approvals")
        table.add_column("Action Type")
        table.add_column("Scope")
        for action_type, scope in sorted(remembered.items()):
            table.add_row(action_type, scope)
        console.print(table)
        return
    console.print("[red]Usage: permissions list|clear[/red]")


def _print_task(task: MilestoneTask, console: Console) -> None:
    console.print(f"Task: {task.task_id}")
    console.print(f"Request: {task.user_request}")
    console.print(f"Phase: {task.phase}")
    if task.next_action:
        console.print(f"[yellow]Next action: {task.next_action}[/yellow]")
    table = Table(title="Steps")
    table.add_column("ID")
    table.add_column("Phase")
    table.add_column("Description")
    table.add_column("Status")
    table.add_column("Error")
    for step in task.steps:
        table.add_row(
            str(step.id), step.phase, step.description, step.status.value, step.error or ""
        )
    console.print(table)
    if task.files_created:
        console.print(f"Files created: {', '.join(task.files_created)}")
    if task.files_edited:
        console.print(f"Files edited: {', '.join(task.files_edited)}")


def _handle_autonomy(user_input: str, workspace: Path, console: Console) -> None:
    parts = user_input.split(maxsplit=1)
    command = parts[1].strip().lower() if len(parts) > 1 else "status"
    if command == "on":
        set_long_running_enabled(workspace, True)
        console.print(
            "[green]Long-running mode enabled for this workspace.[/green] "
            "Agent chat, the Django fix-tests loop, and full PRD generation will use "
            "higher round/iteration ceilings with a repetition guard and stall detection "
            "instead of the default low caps."
        )
        return
    if command == "off":
        set_long_running_enabled(workspace, False)
        console.print("[yellow]Long-running mode disabled. Back to the default low caps.[/yellow]")
        return
    if command == "status":
        enabled = is_long_running_enabled(workspace)
        state = "[green]on[/green]" if enabled else "[dim]off (default)[/dim]"
        console.print(f"Long-running mode: {state}")
        return
    console.print("[red]Usage: autonomy status|on|off[/red]")


# Trace mode is owned by shamsu.ui.trace (single source of truth, shared with
# the chat loop). These thin wrappers keep the existing REPL call sites stable.
def _trace_mode(workspace: Path) -> str:
    return read_trace_mode(workspace)


def _set_trace_mode(workspace: Path, mode: str) -> None:
    write_trace_mode(workspace, mode)


def _resolve_pending_question(
    pending: dict[str, Any],
    reply: str,
    workspace: Path,
    console: Console,
    session_logger: SessionLogger,
) -> str | None:
    """Interpret `reply` as the answer to a stored pending question.

    Returns a rewritten prompt to dispatch (original request + resolved answer),
    or None when nothing further should run (cancel / decline). The pending
    question is always cleared here so a stale question never lingers.
    """
    answer = resolve_answer(pending, reply)
    resolved_value = answer.value or reply
    session_logger.clear_pending_question(answered=True, answer=resolved_value)
    emit_trace(
        console,
        session_logger,
        workspace,
        "clarification.answered",
        resolved_value,
        {"kind": answer.kind},
        level="normal",
    )
    if answer.kind == "cancel":
        console.print("[yellow]Cancelled. What would you like to do next?[/yellow]")
        return None
    if answer.kind == "negative":
        console.print(
            "[yellow]Understood - I won't proceed with that. Tell me how you'd like to continue.[/yellow]"
        )
        return None
    if not answer.resolved:
        console.print(
            "[yellow]I couldn't match that to the question. Let's continue normally.[/yellow]"
        )
        return None
    created_from = str(pending.get("created_from_prompt", "")).strip()
    question = str(pending.get("question", "")).strip()
    if created_from:
        return f'{created_from}\n\n(Answering the earlier question "{question}": {resolved_value})'
    return resolved_value


# Two interrupts inside this window mean "I really want out", not "cancel again".
_DOUBLE_INTERRUPT_SECONDS = 2.0


class _RequestRunner:
    """Runs one REPL request on a session-lifetime loop, cancellable with Ctrl+C.

    Every request used to get its own ``asyncio.run``. Ctrl+C during one raised
    KeyboardInterrupt straight through it, and because that is not an
    ``Exception`` the loop's catch-all never saw it: the interrupt escaped
    ``while True``, ended ``main()``, and took plan mode, pending actions, and
    the in-flight run's state with it. A cancelled operation is not a cancelled
    session.

    The first Ctrl+C now asks the active run to stop and cancels the request
    task; the run's own cancel path marks it CANCELLED and the prompt comes
    back. A second Ctrl+C within :data:`_DOUBLE_INTERRUPT_SECONDS` exits, so
    quitting is still two keystrokes away.
    """

    def __init__(self, console: Console) -> None:
        self.console = console
        self.cancelled = False
        self._loop = asyncio.new_event_loop()
        self._task: asyncio.Task[Any] | None = None
        self._last_interrupt = 0.0

    def run(self, coro: Any) -> bool:
        """Run ``coro`` to completion. Returns False when the user cancelled it."""
        self.cancelled = False
        try:
            previous = signal.signal(signal.SIGINT, self._on_interrupt)
        except ValueError:
            # Not the main thread (embedded/test use): no signal handling here,
            # but the request must still run.
            previous = None
        try:
            self._loop.run_until_complete(self._guarded(coro))
        finally:
            if previous is not None:
                signal.signal(signal.SIGINT, previous)
        return not self.cancelled

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._loop.close()

    async def _guarded(self, coro: Any) -> Any:
        self._task = self._loop.create_task(coro)
        # Windows' proactor loop can sit inside an IOCP wait that never returns
        # to Python bytecode, and a signal handler only runs between bytecodes -
        # so without a periodic wakeup Ctrl+C would not be seen until the wait
        # ended on its own, which is exactly when it is least useful.
        pump = self._loop.create_task(self._signal_pump())
        try:
            return await self._task
        except asyncio.CancelledError:
            self.cancelled = True
            self.console.print(
                "\n[yellow]Cancelled that operation.[/yellow] "
                "[dim]The session is still here - your plan and pending actions are intact.[/dim]"
            )
            return None
        finally:
            pump.cancel()
            # Await the cancelled children so their CancelledError is retrieved
            # here rather than surfacing later as "Task exception was never
            # retrieved" noise on an otherwise healthy session.
            with contextlib.suppress(asyncio.CancelledError):
                await pump
            if self._task is not None and self._task.done() and not self._task.cancelled():
                with contextlib.suppress(Exception):
                    self._task.exception()
            self._task = None

    async def _signal_pump(self) -> None:
        while True:
            await asyncio.sleep(0.15)

    def interrupt(self) -> None:
        """Stop the running turn, as Ctrl+C does.

        Inside the framed TUI prompt_toolkit owns the keyboard, so the SIGINT
        handler never fires - the key binding calls this instead, and both
        routes end up in exactly the same place.
        """
        self._on_interrupt(0, None)

    def _on_interrupt(self, _signum: int, _frame: Any) -> None:
        now = time.monotonic()
        if now - self._last_interrupt < _DOUBLE_INTERRUPT_SECONDS:
            raise KeyboardInterrupt
        self._last_interrupt = now
        # Ask the run to stop first. Setting its cancel_event before cancelling
        # the task lets the agent loop take its own graceful exit - recording a
        # CANCELLED status and returning partial work - instead of unwinding
        # from whatever await it happened to be sitting on.
        for run_id in active_run_ids():
            with contextlib.suppress(Exception):
                cancel_run(run_id)
        task = self._task
        if task is not None and not task.done():
            self._loop.call_soon_threadsafe(task.cancel)
        self.console.print(
            "[dim]Stopping the current operation... (Ctrl+C again to leave SHAMSU)[/dim]"
        )


_REQUEST_RUNNER: _RequestRunner | None = None


def _run_request(coro: Any, console: Console | None = None) -> bool:
    """Run a REPL request under Ctrl+C cancellation. False when cancelled.

    Falls back to a plain ``asyncio.run`` when no session runner exists, so
    tests and non-REPL callers keep working unchanged.
    """
    runner = _REQUEST_RUNNER
    if runner is None:
        asyncio.run(coro)
        return True
    if console is not None:
        runner.console = console
    return runner.run(coro)


@contextlib.contextmanager
def _keep_session_alive(console: Console, session_logger: SessionLogger | None):
    """Report a typed command's failure instead of ending the terminal with it."""
    try:
        yield
    except Exception as exc:  # noqa: BLE001 - the session must outlive any command
        _report_request_error(exc, console, session_logger)


def _report_request_error(
    exc: Exception,
    console: Console,
    session_logger: SessionLogger | None,
) -> None:
    """Last-resort handler: one failed request must never kill the whole REPL.

    Before this existed, every ledger-tracked handler re-raised after logging
    and `main()` had no outer catch - a single Ollama stall or handler bug took
    down the entire session, losing plan mode and pending state (gap A1).
    KeyboardInterrupt/SystemExit are not `Exception` subclasses, so Ctrl+C and
    /exit keep their existing behavior untouched."""
    if isinstance(exc, LLMStalledError):
        body = (
            f"{exc}\n\n"
            "The model stopped producing output. Check that Ollama is still running "
            "(`ollama ps`), or raise SHAMSU_LLM_IDLE_TIMEOUT if this machine is just slow."
        )
    elif isinstance(exc, (httpx.ConnectError, ConnectionError)):
        body = (
            "SHAMSU could not reach the model server. Start Ollama, then run that again.\n\n"
            f"({type(exc).__name__}: {exc})"
        )
    else:
        body = (
            f"{type(exc).__name__}: {exc}\n\n"
            "That request failed, but the session is fine - you can keep working. "
            "The full traceback is in the session log."
        )
    console.print(Panel(body, title="Request failed", border_style="red"))
    if session_logger is not None:
        try:
            session_logger.log(
                "request.failed",
                {
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                    "traceback": traceback.format_exc()[-4000:],
                },
                f"Request failed: {exc}",
                workflow_id="repl",
            )
        except Exception:
            pass


def _continuation_clarification(user_input: str, previous_prompt: str) -> str | None:
    """A bare 'yes'/'continue' with no pending question and nothing prior to
    continue should not invent a task - ask what to continue instead."""
    kind = classify_reply(user_input)
    if kind in {"affirmative", "continue"} and not previous_prompt.strip():
        return "There's nothing pending to continue. What would you like me to do?"
    return None


def _handle_trace(user_input: str, workspace: Path, console: Console) -> None:
    parts = user_input.split(maxsplit=1)
    command = parts[1].strip().lower() if len(parts) > 1 else "status"
    if command == "on":
        _set_trace_mode(workspace, "normal")
        console.print("[green]Trace mode is on.[/green]")
        return
    if command == "off":
        _set_trace_mode(workspace, "quiet")
        console.print("[yellow]Trace mode is quiet.[/yellow]")
        return
    if command == "verbose":
        _set_trace_mode(workspace, "verbose")
        console.print("[green]Trace mode is verbose.[/green]")
        return
    if command == "raw":
        _set_trace_mode(workspace, "raw")
        console.print(
            "[green]Trace mode is raw - shows route, plan, tool calls/args, tool outputs, "
            "and raw model-visible content.[/green]"
        )
        return
    if command == "normal":
        _set_trace_mode(workspace, "normal")
        console.print("[green]Trace mode is normal.[/green]")
        return
    if command == "status":
        console.print(f"Trace mode: [bold]{_trace_mode(workspace)}[/bold]")
        return
    console.print("[red]Usage: trace status|on|off|normal|verbose|raw[/red]")


def _handle_debug(user_input: str, workspace: Path, console: Console) -> None:
    """`/debug on|off` toggles a rich trace (verbose) on or off - a friendly
    alias over the trace mode so users don't have to remember trace levels."""
    parts = user_input.split(maxsplit=1)
    command = parts[1].strip().lower() if len(parts) > 1 else "status"
    if command == "on":
        _set_trace_mode(workspace, "verbose")
        console.print(
            "[green]Debug on: route, model, plan, tool calls, tool outputs, and file "
            "changes will be shown. Use `/trace raw` for raw model content.[/green]"
        )
        return
    if command == "off":
        _set_trace_mode(workspace, "normal")
        console.print("[yellow]Debug off (trace mode: normal).[/yellow]")
        return
    if command == "status":
        console.print(f"Trace mode: [bold]{_trace_mode(workspace)}[/bold]")
        return
    console.print("[red]Usage: debug on|off|status[/red]")


def _audit_root(workspace: Path) -> Path:
    return workspace / ".shamsu" / "audit"


def _read_jsonl(path: Path, limit: int | None = None) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except OSError:
        return []
    if limit is not None:
        return records[-limit:]
    return records


def _format_audit_event(event: dict[str, Any]) -> str:
    ts = str(event.get("timestamp", ""))[:19]
    etype = str(event.get("event_type", "?"))
    message = str(event.get("message", "")).strip()
    extras = ""
    if etype == "tool.call":
        extras = (
            f" {event.get('tool', '')} {json.dumps(event.get('arguments', {}), default=str)[:200]}"
        )
    elif etype == "tool.result":
        extras = f" {event.get('tool', '')} ok={event.get('ok')}"
    elif etype == "file.change":
        extras = f" {event.get('action', '')} {event.get('filepath', '')}"
    elif etype == "route.selected":
        extras = f" {event.get('route', '')}"
    return f"[dim]{ts}[/dim] [cyan]{etype}[/cyan] {message}{extras}".rstrip()


def _handle_audit_log(
    user_input: str,
    workspace: Path,
    console: Console,
    session_logger: SessionLogger | None = None,
) -> None:
    """Inspect the detailed per-step audit trail under .shamsu/audit/.

    Subcommands: tail [n], show <session-id>, grep <query>, export [path], open.
    """
    parts = user_input.split(maxsplit=2)
    sub = parts[1].strip().lower() if len(parts) > 1 else "tail"
    arg = parts[2].strip() if len(parts) > 2 else ""
    root = _audit_root(workspace)
    events_path = root / "events.jsonl"

    if sub == "tail":
        limit = int(arg) if arg.isdigit() else 40
        events = _read_jsonl(events_path, limit=limit)
        if not events:
            console.print("[dim]No audit events recorded yet.[/dim]")
            return
        for event in events:
            console.print(_format_audit_event(event))
        return

    if sub == "show":
        if not arg:
            console.print("[red]Usage: audit-log show <session-id>[/red]")
            return
        session_path = root / "sessions" / f"{arg}.jsonl"
        events = _read_jsonl(session_path)
        if not events:
            console.print(f"[yellow]No audit events for session {arg}.[/yellow]")
            return
        for event in events:
            console.print(_format_audit_event(event))
        return

    if sub == "grep":
        if not arg:
            console.print("[red]Usage: audit-log grep <query>[/red]")
            return
        needle = arg.lower()
        matches = [
            event
            for event in _read_jsonl(events_path)
            if needle in json.dumps(event, default=str).lower()
        ]
        if not matches:
            console.print(f"[dim]No audit events matched '{arg}'.[/dim]")
            return
        for event in matches[-100:]:
            console.print(_format_audit_event(event))
        return

    if sub == "export":
        target = Path(arg) if arg else (workspace / "audit-export.jsonl")
        events = _read_jsonl(events_path)
        try:
            target.write_text(
                "\n".join(json.dumps(event, default=str) for event in events) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            console.print(f"[red]Could not export audit log: {exc}[/red]")
            return
        console.print(f"[green]Exported {len(events)} audit event(s) to {target}[/green]")
        return

    if sub == "open":
        console.print(f"Audit log directory: [bold]{root}[/bold]")
        console.print(f"  events:   {events_path}")
        console.print(f"  sessions: {root / 'sessions'}")
        console.print(f"  artifacts:{root / 'artifacts'}")
        console.print(f"  context:  {root / 'context-packs'}")
        return

    console.print(
        "[red]Usage: audit-log tail [n] | show <session-id> | grep <query> | export [path] | open[/red]"
    )


# -- ActionLedger CLI (/runs, /run): local human-facing debug/audit trail. --
# See agent context/prompts/audit_log.md. This inspects <workspace>/.shamsu/runs/
# only - never Graphiti, never Codebase-Memory MCP, never fed back into a model.


# Temporary compatibility re-exports while callers migrate from repl.py.
_handle_runs = _modular_handle_runs
_handle_run = _modular_handle_run
_handle_logs = _modular_handle_logs


_ROOT_CAUSE_EXPLANATIONS = {
    "missing_export": "an import/export mismatch was found; these are treated as the root cause because they typically cascade into many downstream type/symbol errors.",
    "import_export_mismatch": "an import/export mismatch was found; these are treated as the root cause because they typically cascade into many downstream type/symbol errors.",
    "runtime_missing_export": "a browser/runtime module failed to provide an expected export; treated as root cause ahead of any downstream errors it causes.",
    "module_not_found": "a module could not be resolved at all; nothing downstream can be trusted until this resolves, so it is treated as root cause.",
    "syntax_error": "a syntax error was found; syntax errors are prioritized ahead of type errors because the file cannot be parsed correctly until they're fixed.",
    "type_error": "a type error was found with no higher-priority (syntax/import) error present.",
    "test_failure": "a test failure was found with no higher-priority compiler/import error present.",
    "exception": "an unhandled exception's final frame was identified as the most specific failure point.",
}


def _handle_diagnostics(user_input: str, workspace: Path, console: Console) -> None:
    _, _, rest = user_input.partition(" ")
    parts = rest.strip().split(maxsplit=1)
    subcommand = parts[0].lower() if parts else ""
    ws = DiagnosticsWorkspace(workspace)

    if subcommand == "setup":
        result = diagnostics_setup.setup(workspace)
        console.print(
            "[green]Diagnostics setup complete.[/green]"
            if result.get("ok")
            else f"[yellow]Diagnostics setup finished with issues: {result}[/yellow]"
        )
        return
    if subcommand == "repair":
        result = diagnostics_doctor.repair(workspace)
        console.print(result.get("manual_steps", ""))
        return
    if subcommand == "status":
        payload = diagnostics_doctor.check(workspace)
        console.print(diagnostics_doctor.format_report(payload))
        return
    if subcommand in {"last", "parse", "explain", "sources"}:
        packet = ws.last_packet()
        if not packet:
            console.print(
                "[yellow]No ErrorPacket recorded yet. Run a command first (e.g. a build/test).[/yellow]"
            )
            return
        if subcommand == "last":
            console.print(f"[bold]{packet.get('summary', '')}[/bold]")
            console.print(f"Command: {packet.get('command', '')} (exit {packet.get('exit_code')})")
            for record in packet.get("root_diagnostics", []):
                location = (
                    f"{record.get('file', '')}:{record.get('line', '')}"
                    if record.get("file")
                    else ""
                )
                console.print(
                    f"- [{record.get('category')}] {record.get('code', '')} {location} {record.get('message', '')}".strip()
                )
            if packet.get("target_files"):
                console.print("Target files: " + ", ".join(packet["target_files"]))
            for snippet in packet.get("recommended_snippets", []):
                console.print(
                    f"Recommended snippet: {snippet['file']} lines {snippet['line_start']}-{snippet['line_end']} ({snippet['reason']})"
                )
            return
        if subcommand == "sources":
            console.print(
                "Parser chain: "
                + (", ".join(packet.get("parser_chain", [])) or "none (no diagnostics extracted)")
            )
            return
        if subcommand == "explain":
            root = packet.get("root_diagnostics", [])
            if not root:
                console.print(
                    "No root diagnostic was selected (command succeeded or nothing was extracted)."
                )
                return
            category = root[0].get("category", "")
            reason = _ROOT_CAUSE_EXPLANATIONS.get(
                category,
                "no higher-priority category matched, so this was the first diagnostic after deduping/grouping.",
            )
            console.print(f"Root cause selection: {reason}")
            console.print(
                f"Diagnostic: [{category}] {root[0].get('code', '')} {root[0].get('message', '')}"
            )
            return
        if subcommand == "parse":
            reparsed = _reparse_last_command(workspace, ws)
            if reparsed is None:
                console.print(
                    "[yellow]No recent command output found in session logs to re-parse.[/yellow]"
                )
                return
            console.print(f"[green]Re-parsed.[/green] {reparsed.summary}")
            return
    console.print("[red]Usage: /diagnostics setup|repair|status|last|parse|explain|sources[/red]")


def _reparse_last_command(workspace: Path, ws: "DiagnosticsWorkspace"):
    raw_log_path = Path((ws.last_packet() or {}).get("raw_log_path", ""))
    if not raw_log_path.is_file():
        return None
    command_event = None
    for line in reversed(raw_log_path.read_text(encoding="utf-8").splitlines()):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("event_type") in {"command.finished", "command.failed"}:
            command_event = event
            break
    if not command_event:
        return None
    payload = command_event.get("payload", {})
    digest = DiagnosticDigest(workspace, memory_adapter=CodebaseMemoryAdapter())
    packet = digest.run(
        payload.get("command", ""),
        workspace,
        payload.get("exit_code", 0),
        payload.get("stdout", ""),
        payload.get("stderr", ""),
        raw_log_path=str(raw_log_path),
    )
    ws.save_packet(packet.to_dict())
    return packet


def _handle_undo(
    workspace: Path,
    console: Console,
    session_logger: SessionLogger | None = None,
) -> None:
    """Roll back the most recent file change (the `/undo` command).

    Sugar over `/patch rollback <id>`: every model-driven write already opened a
    transaction with a backup, but using it meant knowing the command existed
    AND finding the id under `.shamsu/mutations` - which nobody does in the
    moment the agent just mangled their code (gap G2). Each write is its own
    transaction, so this undoes the LAST change, not a whole run; the message
    says so rather than over-promising."""
    latest = latest_undoable_transaction(workspace)
    if latest is None:
        console.print(
            "[yellow]Nothing to undo - no file changes are recorded for this workspace yet.[/yellow]"
        )
        return
    transaction_id, manifest = latest
    touched = sorted((manifest.get("backups") or {}).keys()) or sorted(
        str(op.get("path", "")) for op in (manifest.get("operations") or [])
    )
    listing = "\n".join(f"- {path}" for path in touched[:10] if path)
    console.print(
        Panel(
            f"Most recent change ({transaction_id}):\n{listing or '- (no files recorded)'}",
            title="Undo",
            border_style="yellow",
        )
    )
    engine = PatchEngine(
        workspace,
        approval_manager=_make_approval_manager(workspace, session_logger, console),
    )
    request = ApprovalRequest(
        action_type="file_delete",
        description=f"Undo transaction {transaction_id} (restore {len(touched)} file(s)).",
        risk_level="high",
        working_dir=str(workspace),
        reason="Undo restores backed-up files, overwriting current content.",
        target_paths=touched,
    )
    if not engine.approval_manager.ask(request):
        console.print("[yellow]Undo cancelled - nothing was changed.[/yellow]")
        return
    ok, message = engine.rollback_transaction(transaction_id)
    if ok:
        console.print(f"[green]{message}[/green]")
        console.print(
            "[dim]Undo again to step back further, or `/patch list` to see all changes.[/dim]"
        )
    else:
        console.print(f"[red]{message}[/red]")
    _log_assistant_message(session_logger, message, workflow_id="undo")


def _handle_patch(
    user_input: str,
    workspace: Path,
    console: Console,
    session_logger: SessionLogger | None = None,
) -> None:
    _, _, rest = user_input.partition(" ")
    parts = rest.strip().split(maxsplit=1)
    subcommand = parts[0].lower() if parts else "status"
    argument = parts[1].strip() if len(parts) > 1 else ""

    engine = PatchEngine(
        workspace,
        session_logger=session_logger,
        approval_manager=_make_approval_manager(workspace, session_logger, console),
        action_ledger=get_current_run(),
    )

    if subcommand == "status":
        last = engine.journal.last()
        trash_count = len(engine.trash.list_entries())
        console.print(f"git apply available: {patch_git_apply.available(workspace)}")
        console.print(f"Trashed file(s): {trash_count}")
        if last:
            console.print(
                f"Last transaction: {last['transaction_id']} ({last['status']}) - {last['reason']}"
            )
        else:
            console.print("[dim]No transactions recorded yet.[/dim]")
        return

    if subcommand == "preview":
        if not argument:
            console.print("[red]Usage: /patch preview <path-to-diff-or-change-request-json>[/red]")
            return
        _patch_preview(argument, workspace, console, engine)
        return

    if subcommand == "apply":
        if not argument:
            console.print("[red]Usage: /patch apply <path-to-change-request-json>[/red]")
            return
        _patch_apply(argument, workspace, console, engine)
        return

    if subcommand == "rollback":
        if not argument:
            console.print("[red]Usage: /patch rollback <transaction-id>[/red]")
            return
        manifest = engine.transactions.load_manifest(argument) or {}
        request = ApprovalRequest(
            action_type="file_delete",
            description=f"Roll back transaction {argument}.",
            risk_level="high",
            working_dir=str(workspace),
            reason="Rollback restores backed-up files, overwriting current content.",
            target_paths=[str(path) for path in manifest.get("touched_files", [])],
        )
        if not engine.approval_manager.ask(request):
            console.print("[yellow]Rollback denied.[/yellow]")
            return
        ok, message = engine.rollback_transaction(argument)
        console.print(f"[green]{message}[/green]" if ok else f"[red]{message}[/red]")
        return

    if subcommand == "journal":
        entries = engine.journal.entries()
        if not entries:
            console.print("[dim]No transactions recorded yet.[/dim]")
            return
        table = Table(title="Patch Journal")
        table.add_column("Transaction")
        table.add_column("Status")
        table.add_column("Files")
        table.add_column("Verification")
        table.add_column("Reason")
        for entry in reversed(entries):
            verification = entry.get("verification") or {}
            verification_text = (
                f"exit {verification.get('exit_code')}" if verification.get("ran") else "not run"
            )
            table.add_row(
                entry.get("transaction_id", ""),
                entry.get("status", ""),
                str(len(entry.get("touched_files", []))),
                verification_text,
                entry.get("reason", ""),
            )
        console.print(table)
        return

    if subcommand == "last":
        last = engine.journal.last()
        if not last:
            console.print("[dim]No transactions recorded yet.[/dim]")
            return
        console.print(f"[bold]{last['transaction_id']}[/bold] ({last['status']})")
        console.print(f"Reason: {last.get('reason', '')}")
        console.print("Files: " + (", ".join(last.get("touched_files", [])) or "none"))
        verification = last.get("verification") or {}
        if verification.get("ran"):
            console.print(
                f"Verification: `{verification.get('command')}` exit {verification.get('exit_code')}"
            )
        return

    if subcommand == "diff":
        if not argument:
            console.print("[red]Usage: /patch diff <transaction-id>[/red]")
            return
        patch_text = engine.transactions.load_patch(argument)
        if not patch_text.strip():
            console.print(f"[yellow]No stored diff for transaction {argument}.[/yellow]")
            return
        try:
            print_diff_preview(patch_text, console=console, sandbox=engine.sandbox)
        except Exception:
            console.print(patch_text)
        return

    if subcommand == "trash":
        entries = engine.trash.list_entries()
        if not entries:
            console.print("[dim]Trash is empty.[/dim]")
            return
        table = Table(title="Trash")
        table.add_column("Transaction")
        table.add_column("Path")
        table.add_column("Size")
        for item in entries:
            table.add_row(item.transaction_id, item.relative_path, str(item.size_bytes))
        console.print(table)
        return

    if subcommand == "clean-trash":
        entries = engine.trash.list_entries()
        if not entries:
            console.print("[dim]Trash is already empty.[/dim]")
            return
        request = ApprovalRequest(
            action_type="file_delete",
            description=f"Permanently delete {len(entries)} trashed file(s).",
            risk_level="high",
            working_dir=str(workspace),
            reason="Clean-trash permanently removes files SHAMSU previously moved to .shamsu/trash.",
            target_paths=[item.relative_path for item in entries],
        )
        if not engine.approval_manager.ask(request):
            console.print("[yellow]Clean-trash denied.[/yellow]")
            return
        removed = engine.trash.clean()
        console.print(f"[green]Permanently removed {removed} trashed file(s).[/green]")
        return

    console.print(
        "[red]Usage: /patch status|preview|apply|rollback|journal|last|diff|trash|clean-trash[/red]"
    )


def _patch_preview(argument: str, workspace: Path, console: Console, engine: "PatchEngine") -> None:
    try:
        target = Sandbox(workspace).validate(argument)
    except SecurityError as exc:
        console.print(f"[red]{exc}[/red]")
        return
    if not target.is_file():
        console.print(f"[red]File not found: {argument}[/red]")
        return
    raw = target.read_text(encoding="utf-8")
    payload = None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict) and "change_plan" in payload:
        try:
            change_plan = patch_types.parse_change_plan(payload["change_plan"])
        except patch_types.ChangeRequestError as exc:
            console.print(f"[red]Invalid change_plan: {exc}[/red]")
            return
        console.print(f"[bold]Reason:[/bold] {change_plan.reason}")
        console.print(f"Destructive: {change_plan.destructive}")
        for op in change_plan.operations:
            console.print(f"- {op.op}: {op.path}" + (f" -> {op.dest_path}" if op.dest_path else ""))
        patch_text = payload.get("patch", "")
        if patch_text.strip():
            print_diff_preview(patch_text, console=console, sandbox=engine.sandbox)
        return
    print_diff_preview(raw, console=console, sandbox=engine.sandbox)


def _patch_apply(argument: str, workspace: Path, console: Console, engine: "PatchEngine") -> None:
    try:
        target = Sandbox(workspace).validate(argument)
    except SecurityError as exc:
        console.print(f"[red]{exc}[/red]")
        return
    if not target.is_file():
        console.print(f"[red]File not found: {argument}[/red]")
        return
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        console.print(
            f"[red]Change request must be JSON matching the change_plan/patch contract: {exc}[/red]"
        )
        return
    result = engine.execute_change_request(payload)
    if result.ok:
        body = "\n".join(f"- {path}" for path in result.touched_files) or "No files reported."
        if result.verification and result.verification.ran:
            body += f"\n\nVerification: `{result.verification.command}` exit {result.verification.exit_code}"
        console.print(Panel(body, title=f"Applied ({result.transaction_id})", border_style="green"))
    else:
        detail = result.error
        if result.verification and result.verification.ran and not result.verification.passed:
            detail += f"\n\nVerification: `{result.verification.command}` exit {result.verification.exit_code}"
            if result.verification.stalled:
                detail += "\n[yellow]This failure signature matches the previous run - repeated failure, not retrying blindly.[/yellow]"
        console.print(
            Panel(
                detail,
                title=f"Patch Rejected ({result.transaction_id or 'no transaction'})",
                border_style="red",
            )
        )


def _handle_milestones(user_input: str, workspace: Path, console: Console) -> None:
    parts = user_input.split(maxsplit=2)
    command = parts[1].strip().lower() if len(parts) > 1 else "list"
    if command == "list":
        task_ids = list_task_ids(workspace)
        if not task_ids:
            console.print("[dim]No tracked milestones for this workspace.[/dim]")
            return
        table = Table(title="Milestones")
        table.add_column("ID")
        table.add_column("Phase")
        table.add_column("Pending")
        table.add_column("Blocked")
        table.add_column("Next Action")
        for task_id in task_ids:
            try:
                task = load_task(workspace, task_id)
            except (OSError, ValueError, KeyError) as exc:
                table.add_row(task_id, "-", "-", "-", f"Could not load: {exc}")
                continue
            pending = sum(1 for step in task.steps if step.status == TaskStepStatus.PENDING)
            table.add_row(
                task.task_id,
                task.phase,
                str(pending),
                str(len(task.blocked_steps)),
                task.next_action or "-",
            )
        console.print(table)
        return
    if command == "show":
        if len(parts) < 3:
            console.print("[red]Usage: milestones show <id>[/red]")
            return
        try:
            task = load_task(workspace, parts[2].strip())
        except (OSError, ValueError) as exc:
            console.print(f"[red]Could not load task {parts[2].strip()}: {exc}[/red]")
            return
        _print_task(task, console)
        return
    console.print("[red]Usage: milestones list|show <id>[/red]")


def _print_tasks_table(service: "TaskmasterService", console: Console) -> None:
    listing = service.list_tasks()
    if not listing.get("ok"):
        console.print(f"[red]{listing.get('error') or 'Could not list Taskmaster tasks.'}[/red]")
        return
    tasks = listing.get("tasks", [])
    if not tasks:
        console.print("[dim]No Taskmaster tasks yet. Run /prd parse <file> first.[/dim]")
        return
    table = Table(title="Taskmaster Tasks")
    table.add_column("ID")
    table.add_column("Title")
    table.add_column("Status")
    table.add_column("Priority")
    table.add_column("Dependencies")
    for task in tasks:
        table.add_row(
            task.id,
            task.title,
            task.status,
            task.priority or "-",
            ", ".join(task.dependencies) or "-",
        )
    console.print(table)


def _print_task_detail(task: "TaskmasterTask", console: Console) -> None:
    lines = [
        f"Title: {task.title}",
        f"Status: {task.status}",
        f"Priority: {task.priority or 'n/a'}",
        f"Dependencies: {', '.join(task.dependencies) or 'none'}",
    ]
    if task.description:
        lines.append(f"Description: {task.description}")
    if task.details:
        lines.append(f"Details: {task.details}")
    if task.test_strategy:
        lines.append(f"Test strategy: {task.test_strategy}")
    console.print(Panel("\n".join(lines), title=f"Task {task.id}"))


def _print_prd_task_summary(result: dict, console: Console) -> None:
    if not result.get("ok"):
        console.print(f"[red]PRD parse failed: {result.get('error') or 'unknown error'}[/red]")
        return
    if result.get("reused_cache"):
        console.print(
            "[dim]PRD unchanged - reusing the cached Taskmaster task graph (no reparse).[/dim]"
        )
    _print_tasks_table_from_list(result.get("tasks", []), console)


def _print_tasks_table_from_list(tasks: list, console: Console) -> None:
    if not tasks:
        console.print("[yellow]No tasks were generated.[/yellow]")
        return
    table = Table(title="Taskmaster Tasks")
    table.add_column("ID")
    table.add_column("Title")
    table.add_column("Status")
    table.add_column("Priority")
    table.add_column("Dependencies")
    for task in tasks:
        table.add_row(
            task.id,
            task.title,
            task.status,
            task.priority or "-",
            ", ".join(task.dependencies) or "-",
        )
    console.print(table)


def _handle_taskmaster(user_input: str, workspace: Path, console: Console) -> None:
    _, _, rest = user_input.partition(" ")
    subcommand = rest.strip().split(maxsplit=1)[0].lower() if rest.strip() else "status"
    service = TaskmasterService(workspace)

    if subcommand == "status":
        status = service.status()
        console.print(f"Available: {status.health.available} ({status.health.message})")
        console.print(f"Node: {status.health.node_path or 'not found'}")
        console.print(f"Taskmaster CLI: {status.health.cli_path or 'not installed'}")
        console.print(f"Managed tool path: {service.adapter.tool_dir}")
        console.print(f"Workspace initialized: {status.initialized}")
        if status.initialized:
            console.print(f"Tasks: {status.task_count} {status.status_counts or ''}")
        console.print("Cloud model providers: rejected by default (Ollama-only).")
        return
    if subcommand == "setup":
        result = service.setup()
        if result.get("ok"):
            console.print(
                "[green]Taskmaster setup complete (local Ollama provider configured).[/green]"
            )
        else:
            reason = result.get("error") or result.get("manual_steps") or result
            console.print(f"[red]Taskmaster setup failed: {reason}[/red]")
        return
    if subcommand == "repair":
        result = service.repair()
        if result.get("ok"):
            console.print("[green]Taskmaster repair complete.[/green]")
        else:
            reason = result.get("manual_steps") or result.get("message") or result
            console.print(f"[red]Taskmaster repair failed: {reason}[/red]")
        return
    console.print("[red]Usage: /taskmaster status|setup|repair[/red]")


def _handle_prd_command(user_input: str, workspace: Path, console: Console) -> None:
    _, _, rest = user_input.partition(" ")
    parts = rest.strip().split(maxsplit=1)
    subcommand = parts[0].lower() if parts else ""
    argument = parts[1].strip() if len(parts) > 1 else ""
    service = TaskmasterService(workspace)

    if subcommand != "status":
        ready, reason = service.ensure_ready()
        if not ready:
            console.print(Panel(reason, title="Taskmaster Unavailable", border_style="yellow"))
            return

    if subcommand == "parse":
        if not argument:
            console.print("[red]Usage: /prd parse <file>[/red]")
            return
        try:
            prd_path = _resolve_workspace_file(argument, workspace)
        except SecurityError as exc:
            console.print(f"[red]{exc}[/red]", soft_wrap=True)
            return
        if not prd_path.exists() or not prd_path.is_file():
            console.print(f"[red]File not found: {prd_path}[/red]")
            return
        result = service.parse_prd(prd_path)
        _log_prd_parse_result(prd_path, result)
        _print_prd_task_summary(result, console)
        _log_assistant_message(None, _prd_parse_summary_message(result), workflow_id="prd_parse")
        return
    if subcommand == "reparse":
        cached = service.last_prd_info()
        prd_path_str = argument or cached.get("prd_path", "")
        if not prd_path_str:
            console.print(
                "[red]No previously parsed PRD to reparse. Usage: /prd reparse [file][/red]"
            )
            return
        result = service.parse_prd(Path(prd_path_str), force=True)
        _log_prd_parse_result(Path(prd_path_str), result)
        _print_prd_task_summary(result, console)
        _log_assistant_message(None, _prd_parse_summary_message(result), workflow_id="prd_reparse")
        return
    if subcommand == "status":
        status = service.status()
        cached = service.last_prd_info()
        console.print(f"Taskmaster available: {status.health.available} ({status.health.message})")
        console.print(f"Last parsed PRD: {cached.get('prd_path', 'none')}")
        console.print(f"Tasks: {status.task_count} {status.status_counts or ''}")
        return
    console.print("[red]Usage: /prd parse <file>|status|reparse [file][/red]")


def _prd_parse_summary_message(result: dict) -> str:
    if not result.get("ok"):
        return f"PRD parse failed: {result.get('error') or 'unknown error'}"
    if result.get("reused_cache"):
        return "PRD unchanged; reused the cached Taskmaster task graph."
    return f"Parsed PRD into {len(result.get('tasks', []))} Taskmaster task(s)."


def _log_prd_parse_result(prd_path: Path, result: dict) -> None:
    ledger = get_current_run()
    if not ledger:
        return
    ledger.log_event(
        "prd.parsed",
        prd_path=str(prd_path),
        ok=bool(result.get("ok")),
        reused_cache=bool(result.get("reused_cache")),
    )
    if result.get("ok") and not result.get("reused_cache"):
        ledger.log_event("tasks.created", count=len(result.get("tasks", [])))


def _parse_task_execute_args(rest: str) -> tuple[str, str, bool]:
    """Pull `--verify "<command>"` and `--all` out of the raw argument text,
    leaving whatever's left as the task id (only meaningful for `execute`)."""
    verify_command = ""
    match = re.search(r'--verify[= ]"([^"]*)"', rest)
    if match:
        verify_command = match.group(1)
        rest = rest[: match.start()] + rest[match.end() :]
    batch = "--all" in rest
    rest = rest.replace("--all", "").strip()
    task_id = rest.split()[0] if rest.split() else ""
    return task_id, verify_command, batch


def _print_task_execution_result(result: "TaskExecutionResult", console: Console) -> None:
    border = {
        "done": "green",
        "blocked": "yellow",
        "applied_unverified": "yellow",
        "failed": "red",
        "error": "red",
    }.get(result.status, "white")
    body = result.message or result.error or f"Task {result.task_id}: {result.status}"
    if result.changed_files:
        body += "\n\nChanged files:\n" + "\n".join(f"- {path}" for path in result.changed_files)
    if result.verification is not None and result.verification.ran:
        body += f"\n\nVerification: `{result.verification.command}` exit {result.verification.exit_code}"
    console.print(Panel(body, title=f"Task {result.task_id}: {result.status}", border_style=border))


async def _handle_tasks_execute(
    user_input: str,
    workspace: Path,
    console: Console,
    search: SearchAgent | EmptySearchAgent,
    llm: LLMManager,
    session_logger: SessionLogger | None = None,
) -> None:
    parts = user_input.split(maxsplit=2)
    command = parts[1].strip().lower()
    rest = parts[2] if len(parts) > 2 else ""
    task_id_arg, verify_command, batch = _parse_task_execute_args(rest)

    service = TaskmasterService(workspace)
    ready, reason = service.ensure_ready()
    if not ready:
        console.print(Panel(reason, title="Taskmaster Unavailable", border_style="yellow"))
        return

    if command == "execute" and not task_id_arg:
        console.print('[red]Usage: /tasks execute <id> [--verify "<command>"][/red]')
        return
    if batch and not is_long_running_enabled(workspace):
        console.print(
            "[red]Batch execution requires explicit approval. Run /autonomy on first, "
            "or use /tasks continue (without --all) to execute one task at a time.[/red]"
        )
        return

    _warn_if_dirty_before_edit(workspace, console)
    approval_manager = _make_approval_manager(workspace, session_logger, console)
    action_ledger = get_current_run()
    patch_engine = PatchEngine(
        workspace,
        session_logger=session_logger,
        approval_manager=approval_manager,
        action_ledger=action_ledger,
    )
    command_runner = CommandRunner(
        workspace,
        session_logger=session_logger,
        approval_manager=approval_manager,
        action_ledger=action_ledger,
    )
    workflow = TaskExecutionWorkflow(
        workspace,
        search=search,
        service=service,
        memory_service=MemoryService(workspace),
        abstract_service=AbstractService(workspace),
        code_edit_workflow=CodeEditWorkflow(
            workspace, search=search, llm=llm, patch_engine=patch_engine
        ),
        command_runner=command_runner,
    )

    summaries: list[str] = []
    while True:
        if command == "execute":
            current_id = task_id_arg
        else:
            next_result = service.next_task()
            if not next_result.get("ok"):
                console.print(f"[red]{next_result.get('error')}[/red]")
                break
            next_task = next_result.get("task")
            if next_task is None:
                if not summaries:
                    console.print("[dim]No unblocked Taskmaster task available.[/dim]")
                break
            current_id = next_task.id

        console.print(f"[dim]Executing task {current_id}...[/dim]")
        if action_ledger:
            action_ledger.log_event("task.selected", task_id=current_id)
        result = await workflow.run(current_id, verify_command=verify_command)
        if action_ledger:
            action_ledger.log_event(
                "task.execution_finished", task_id=current_id, status=result.status
            )
        _print_task_execution_result(result, console)
        summaries.append(f"Task {current_id}: {result.status}")

        if command == "execute" or not batch:
            break
        if result.status != "done":
            console.print(
                "[yellow]Stopping batch execution: task did not complete successfully.[/yellow]"
            )
            break

    if summaries:
        _log_assistant_message(session_logger, "; ".join(summaries), workflow_id="tasks_execute")


def _handle_tasks(user_input: str, workspace: Path, console: Console) -> None:
    parts = user_input.split(maxsplit=2)
    command = parts[1].strip().lower() if len(parts) > 1 else "list"
    service = TaskmasterService(workspace)
    ready, reason = service.ensure_ready()
    if not ready:
        console.print(Panel(reason, title="Taskmaster Unavailable", border_style="yellow"))
        return

    if command in {"list", ""}:
        _print_tasks_table(service, console)
        return
    if command == "next":
        result = service.next_task()
        if not result.get("ok"):
            console.print(f"[red]{result.get('error')}[/red]")
            return
        task = result.get("task")
        if task is None:
            console.print("[dim]No unblocked task available.[/dim]")
            return
        _print_task_detail(task, console)
        return
    if command == "show":
        if len(parts) < 3:
            console.print("[red]Usage: /tasks show <id>[/red]")
            return
        result = service.show_task(parts[2].strip())
        if not result.get("ok"):
            console.print(f"[red]{result.get('error')}[/red]")
            return
        _print_task_detail(result["task"], console)
        return
    if command == "dependencies":
        if len(parts) < 3:
            console.print("[red]Usage: /tasks dependencies <id>[/red]")
            return
        result = service.dependencies(parts[2].strip())
        if not result.get("ok"):
            console.print(f"[red]{result.get('error')}[/red]")
            return
        deps = result.get("dependencies", [])
        if not deps:
            console.print("[dim]No dependencies.[/dim]")
            return
        for dep in deps:
            console.print(f"- {dep['id']}: {dep['status']}")
        return
    if command == "plan":
        result = service.plan()
        if not result.get("ok"):
            console.print(f"[red]{result.get('error')}[/red]")
            return
        table = Table(title="Execution Plan")
        table.add_column("ID")
        table.add_column("Title")
        table.add_column("Status")
        table.add_column("Blocked By")
        table.add_column("Executable")
        for row in result["tasks"]:
            table.add_row(
                row["id"],
                row["title"],
                row["status"],
                ", ".join(row["blocked_by"]) or "-",
                "yes" if row["executable"] else "no",
            )
        console.print(table)
        return
    if command == "mark-done":
        if len(parts) < 3:
            console.print("[red]Usage: /tasks mark-done <id>[/red]")
            return
        result = service.mark_done(parts[2].strip(), note="Explicitly accepted by user.")
        console.print(
            "[green]Marked done.[/green]"
            if result.get("ok")
            else f"[red]{result.get('error')}[/red]"
        )
        return
    if command == "mark-blocked":
        rest = parts[2] if len(parts) > 2 else ""
        task_id, _, reason_text = rest.partition(" ")
        if not task_id.strip() or not reason_text.strip():
            console.print("[red]Usage: /tasks mark-blocked <id> <reason>[/red]")
            return
        result = service.mark_blocked(task_id.strip(), reason_text.strip())
        console.print(
            "[yellow]Marked blocked.[/yellow]"
            if result.get("ok")
            else f"[red]{result.get('error')}[/red]"
        )
        return
    if command == "mark-failed":
        rest = parts[2] if len(parts) > 2 else ""
        task_id, _, reason_text = rest.partition(" ")
        if not task_id.strip() or not reason_text.strip():
            console.print("[red]Usage: /tasks mark-failed <id> <reason>[/red]")
            return
        result = service.mark_failed(task_id.strip(), reason_text.strip())
        if result.get("ok"):
            console.print(
                f"[yellow]Marked failed (retry {result.get('retry_count')}; now {result.get('next_status')}).[/yellow]"
            )
        else:
            console.print(f"[red]{result.get('error')}[/red]")
        return
    console.print(
        "[red]Usage: /tasks [list|next|show <id>|execute <id>|continue|mark-done <id>|"
        "mark-blocked <id> <reason>|mark-failed <id> <reason>|dependencies <id>|plan][/red]"
    )


def _handle_models(
    user_input: str,
    console: Console,
    workspace: Path | None = None,
) -> None:
    parts = user_input.split(maxsplit=1)
    command_raw = parts[1].strip() if len(parts) > 1 else "status"
    command_lower = command_raw.lower()
    if command_lower == "status":
        _print_runtime_status(console)
        return
    if command_lower == "tier" or command_lower.startswith("tier "):
        tier_arg = command_raw[len("tier") :].strip()
        _handle_models_tier(tier_arg, console, workspace)
        return
    if command_lower == "use" or command_lower.startswith("use "):
        model_arg = command_raw[len("use") :].strip()
        _handle_models_use(model_arg, console, workspace)
        return
    if command_lower == "pull":
        status = collect_status()
        if not status.ollama_found:
            console.print(
                "[red]Ollama was not found. Run `models repair` after installing Ollama.[/red]"
            )
            return
        if not status.server_running:
            console.print("[yellow]Ollama is not running. Starting local Ollama...[/yellow]")
            serve_pid = start_ollama(Path(status.ollama_path))
            if serve_pid:
                claim_ollama_ownership(serve_pid)
            wait_until_running()
            status = collect_status(Path(status.ollama_path))
        if not status.missing_models:
            console.print("[green]All required local models are installed.[/green]")
            return
        # Typing `/models pull` is itself the consent - download directly rather
        # than gating on a second y/n prompt (which can auto-cancel on some
        # Windows terminals where built-in input() sees a non-interactive stdin).
        console.print(
            "[cyan]Downloading missing local model(s):[/cyan] " + ", ".join(status.missing_models)
        )
        results = _pull_models_with_progress(
            Path(status.ollama_path), status.missing_models, console
        )
        _print_model_pull_results(results, console)
        _print_runtime_status(console)
        return
    if command_lower == "repair":
        status = repair_runtime(pull_models=False)
        if status.ollama_found and not status.server_running:
            console.print("[yellow]Starting local Ollama...[/yellow]")
            serve_pid = start_ollama(Path(status.ollama_path))
            if serve_pid:
                claim_ollama_ownership(serve_pid)
            wait_until_running()
            status = collect_status(Path(status.ollama_path))
        if status.ollama_found and status.server_running and status.missing_models:
            # Explicit `/models repair` is consent - download directly.
            console.print(
                "[cyan]Downloading missing local model(s):[/cyan] "
                + ", ".join(status.missing_models)
            )
            results = _pull_models_with_progress(
                Path(status.ollama_path), status.missing_models, console
            )
            _print_model_pull_results(results, console)
            status = collect_status(Path(status.ollama_path))
        _print_runtime_status(console, status=status)
        return
    console.print("[red]Usage: models status|pull|repair|tier|use[/red]")


def _handle_models_tier(tier_arg: str, console: Console, workspace: Path | None) -> None:
    if not tier_arg:
        current = active_tier()
        console.print(f"[cyan]Active tier:[/cyan] {current.value}")
        for tier in ModelTier:
            specs = tier_model_specs(tier)
            marker = "*" if tier is current else " "
            models = ", ".join(spec.name for spec in specs)
            console.print(f"  {marker} {tier.value:8} {models}")
        console.print("Usage: /models tier light|default|heavy")
        return
    try:
        requested = ModelTier(tier_arg.strip().lower())
    except ValueError:
        console.print(
            f"[red]Unknown tier: {tier_arg}. Choose one of: "
            + ", ".join(tier.value for tier in ModelTier)
            + "[/red]"
        )
        return
    if workspace is None:
        console.print("[red]No workspace available to persist the tier choice.[/red]")
        return
    set_model_tier(workspace, requested)
    console.print(f"[green]Switched to {requested.value} tier.[/green]")
    _pull_missing_models_for_active_tier(console)


def _handle_models_use(model_arg: str, console: Console, workspace: Path | None) -> None:
    if not model_arg:
        current = active_model_override()
        console.print(f"[cyan]Active model override:[/cyan] {current or 'none - using tier'}")
        console.print(f"[cyan]Tier model for qa/coder:[/cyan] {model_for_role('qa')}")
        status = collect_status()
        if status.server_running and status.installed_models:
            console.print("[cyan]Installed models:[/cyan] " + ", ".join(status.installed_models))
        else:
            console.print("[yellow]Ollama is not running; installed model suggestions are unavailable.[/yellow]")
        console.print("Usage: /models use <installed-model>|tier")
        return
    if workspace is None:
        console.print("[red]No workspace available to persist the model choice.[/red]")
        return
    if model_arg.strip().lower() in {"tier", "tiers", "default", "off", "reset", "clear"}:
        clear_model_override(workspace)
        console.print(f"[green]Using {active_tier().value} tier model selection.[/green]")
        _print_runtime_status(console)
        return
    status = collect_status()
    if not status.ollama_found:
        console.print("[red]Ollama was not found. Install or repair Ollama before choosing a model.[/red]")
        return
    if not status.server_running:
        console.print("[red]Ollama is not running. Run `/models repair`, then try `/models use`.[/red]")
        return
    installed = set(status.installed_models)
    if model_arg not in installed:
        console.print(f"[red]Model is not installed: {model_arg}[/red]")
        if status.installed_models:
            console.print("[cyan]Installed models:[/cyan] " + ", ".join(status.installed_models))
        return
    set_model_override(workspace, model_arg)
    console.print(f"[green]Using installed model for all roles:[/green] {model_arg}")
    _print_runtime_status(console)


def _pull_missing_models_for_active_tier(console: Console) -> None:
    """Download whatever the currently active tier is missing, starting the
    local Ollama server first if needed. Shared by `/models tier <name>` and
    the first-run tier prompt - typing/answering either is the consent to
    download directly, no second approval gate."""
    status = collect_status()
    if not status.ollama_found:
        console.print(
            "[yellow]Ollama was not found. Run `models repair` once Ollama is installed.[/yellow]"
        )
        return
    if not status.server_running:
        console.print("[yellow]Starting local Ollama...[/yellow]")
        serve_pid = start_ollama(Path(status.ollama_path))
        if serve_pid:
            claim_ollama_ownership(serve_pid)
        wait_until_running()
        status = collect_status(Path(status.ollama_path))
    if not status.missing_models:
        console.print("[green]All models for this tier are already installed.[/green]")
        _print_runtime_status(console, status=status)
        return
    console.print(
        f"[cyan]Downloading {status.tier} tier model(s):[/cyan] " + ", ".join(status.missing_models)
    )
    results = _pull_models_with_progress(Path(status.ollama_path), status.missing_models, console)
    _print_model_pull_results(results, console)
    status = collect_status(Path(status.ollama_path))
    _print_runtime_status(console, status=status)


def _maybe_prompt_first_run_tier(workspace: Path, console: Console) -> None:
    """Ask which model tier to use the first time SHAMSU runs in a workspace,
    then download that tier's models with visible progress - installers never
    download models themselves; this is the one proactive download, and only
    once per workspace. Skipped entirely once a tier has been chosen before,
    or when SHAMSU_MODEL_TIER already pins one explicitly."""
    if tier_ever_configured(workspace):
        return
    if os.environ.get("SHAMSU_MODEL_TIER", "").strip():
        return
    tier_name = ask_tier_choice(console)
    tier = ModelTier(tier_name) if tier_name else DEFAULT_TIER
    set_model_tier(workspace, tier)
    console.print(f"[green]Using {tier.value} tier.[/green] (change anytime with /models tier)")
    _pull_missing_models_for_active_tier(console)


def _handle_web(
    user_input: str,
    console: Console,
    web_tool: WebTool,
    llm: LLMManager,
) -> None:
    parts = user_input.split(maxsplit=2)
    command = parts[1].strip().lower() if len(parts) > 1 else ""
    argument = parts[2].strip() if len(parts) > 2 else ""
    service = getattr(web_tool, "service_manager", WebServiceManager(Path.cwd()))
    if command == "setup":
        _print_web_service_status(service.setup(), console)
        return
    if command == "status":
        _print_web_capability_status(web_tool.status(), console)
        return
    if command == "start":
        _print_web_service_status(service.start(), console)
        return
    if command == "stop":
        _print_web_service_status(service.stop(), console)
        return
    if command == "restart":
        _print_web_service_status(service.restart(), console)
        return
    if command == "search":
        if not argument:
            console.print("[red]Usage: web search <query>[/red]")
            return
        result = web_tool.search_and_fetch(
            argument,
            reason="User explicitly requested a sourced web search.",
        )
        _run_request(_print_web_answer(argument, result, result.pages, console, llm))
        return
    if command in {"open", "summarize"}:
        if not argument:
            console.print("[red]Usage: web open <url>[/red]")
            return
        fetch = web_tool.fetch(argument, reason="User explicitly requested a web page fetch.")
        _print_web_fetch(fetch, console)
        return
    console.print(
        "[red]Usage: web setup|status|start|stop|restart|search <query>|open <url>|summarize <url>[/red]"
    )


def _print_web_service_status(status, console: Console) -> None:
    style = "green" if status.ok else "yellow"
    state = getattr(status, "state", "") or (
        "running" if getattr(status, "running", False) else "not_running"
    )
    console.print(
        Panel(f"{status.message}\nStatus: {state}", title="Web Search Service", border_style=style)
    )


def _print_web_capability_status(status, console: Console) -> None:
    table = Table(title="Web Capabilities")
    table.add_column("Capability")
    table.add_column("State")
    table.add_column("Detail")
    table.add_row(
        "Web", "enabled" if status.enabled else "disabled", f"mode={status.provider_mode}"
    )
    table.add_row("SearXNG", status.searxng.state, status.searxng.message)
    table.add_row("Fallback search", status.fallback_state, "DuckDuckGo HTML provider")
    table.add_row(
        "Page fetch", status.fetch_state, "Public HTTP/HTTPS only; local/private targets blocked"
    )
    table.add_row("Cache", status.cache_state, status.cache_path)
    console.print(table)


def _handle_browse(
    user_input: str,
    console: Console,
    browser_tool: BrowserTool,
) -> None:
    parts = user_input.split(maxsplit=3)
    command = parts[1].strip().lower() if len(parts) > 1 else ""
    if command == "status":
        status = browser_tool.status()
        style = "green" if status.available else "yellow"
        detail = status.message
        if status.executable_path:
            detail = f"{detail}\nExecutable: {status.executable_path}"
        console.print(
            Panel(
                f"State: {status.state}\n{detail}", title="Browser Capability", border_style=style
            )
        )
        return
    if command == "open":
        if len(parts) < 3:
            console.print("[red]Usage: browse open <url>[/red]")
            return
        _print_browser_result(
            browser_tool.open(parts[2].strip(), reason="User explicitly requested browser access."),
            console,
        )
        return
    if command == "read":
        _print_browser_result(browser_tool.read(), console)
        return
    if command == "click":
        if len(parts) < 3:
            console.print("[red]Usage: browse click <selector>[/red]")
            return
        _print_browser_result(browser_tool.click(parts[2].strip()), console)
        return
    if command == "type":
        if len(parts) < 4:
            console.print("[red]Usage: browse type <selector> <text>[/red]")
            return
        _print_browser_result(browser_tool.type_text(parts[2].strip(), parts[3]), console)
        return
    if command == "screenshot":
        _print_browser_result(browser_tool.screenshot(), console)
        return
    console.print("[red]Usage: browse status|open|read|click|type|screenshot[/red]")


def _build_pull_progress(console: Console) -> Progress:
    return Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        TimeElapsedColumn(),
        console=console,
        transient=False,
    )


class _LazyModelPullProgress:
    """Drives a Rich progress bar for models pulled on-demand mid-workflow.

    Unlike `_pull_models_with_progress` (a known batch pulled up front by
    `/models pull`), models here become needed one at a time from inside
    async workflows, so the bar is started lazily and torn down once no
    pull is in flight.
    """

    def __init__(self, console: Console) -> None:
        self._console = console
        self._progress: Progress | None = None
        self._task_ids: dict[str, int] = {}

    def _ensure_progress(self) -> Progress:
        if self._progress is None:
            self._progress = _build_pull_progress(self._console)
            self._progress.start()
        return self._progress

    def on_start(self, model_name: str) -> None:
        progress = self._ensure_progress()
        self._task_ids[model_name] = progress.add_task(
            f"Pulling {model_name} (first use of this model)", total=None
        )

    def on_chunk(self, model_name: str, _chunk: str) -> None:
        task_id = self._task_ids.get(model_name)
        if task_id is not None and self._progress is not None:
            self._progress.advance(task_id)

    def on_finish(self, model_name: str, success: bool) -> None:
        task_id = self._task_ids.pop(model_name, None)
        if task_id is not None and self._progress is not None:
            self._progress.update(
                task_id,
                description=f"{'Installed' if success else 'Failed'} {model_name}",
            )
        if self._progress is not None and not self._task_ids:
            self._progress.stop()
            self._progress = None

    def as_model_pull_progress(self) -> ModelPullProgress:
        return ModelPullProgress(
            on_start=self.on_start, on_chunk=self.on_chunk, on_finish=self.on_finish
        )


_BUDGET_MANAGER_CACHE: dict[Path, ContextBudgetManager] = {}


def _get_budget_manager(workspace: Path, console: Console) -> ContextBudgetManager:
    resolved = workspace.resolve()
    mgr = _BUDGET_MANAGER_CACHE.get(resolved)
    if mgr is None:
        mgr = ContextBudgetManager(print_fn=console.print, workspace=resolved)
        _BUDGET_MANAGER_CACHE[resolved] = mgr
    else:
        mgr._print_fn = console.print
    return mgr


def _context_bucket_rows() -> list[str]:
    """The per-category split of the last simple-mode prompt, if there was one."""
    from shamsu.agents.simple_chat import LAST_ALLOCATION

    allocation = LAST_ALLOCATION.get("value")
    if allocation is None:
        return ["  (no simple-mode prompt built yet)"]
    total = max(1, allocation.total)
    rows = []
    for name, cost in sorted(allocation.buckets.items(), key=lambda kv: -kv[1]):
        bar = "#" * round(20 * cost / total)
        rows.append(f"  {name:<14} {cost:>7,}  {100 * cost // total:>3}%  {bar}")
    rows.append("  fattest        " + allocation.fattest())
    return rows


#: Windows offered by `/context window` with no argument. Defined once, in
#: `context/budget`, because the completer, the validator and the help text all
#: have to agree about what a legal window is - and because three copies of a
#: list is how two of them go stale.
from shamsu.context.budget import (  # noqa: E402 - grouped with its own comment
    MIN_USABLE_CTX_WINDOW as _MIN_CTX_WINDOW,
    OFFERED_CTX_WINDOWS as _OFFERED_WINDOWS,
)


def parse_ctx_window(argument: str) -> int | None:
    """`"32k"`, `"32768"` -> 32768. Anything unreadable -> ``None``.

    The `k` suffix used to be handled with `.replace("k", "024")`, which is
    string surgery wearing arithmetic's clothes: it is correct for `1k` and
    wrong for every other value. `4k` became 4024 - below the floor, so it was
    REFUSED with a message about 4096 - and `32k` became 32024, which is saved
    happily and is not a window anything else in the system asks for.
    """
    text = (argument or "").strip().lower().replace(",", "").replace("_", "")
    if not text:
        return None
    if text.endswith("k"):
        head = text[:-1].strip()
        if not head.isdigit():
            return None
        return int(head) * 1024
    return int(text) if text.isdigit() else None


def snap_ctx_window(size: int) -> int:
    """The offered window nearest *size*.

    A window that differs from what every other call asks for costs a full
    model reload per call, so "close enough" is not close enough - see
    `budget.chat_ctx_ceiling`. Ties go DOWN: a window is a VRAM reservation and
    guessing high is the expensive direction.
    """
    return min(_OFFERED_WINDOWS, key=lambda offered: (abs(offered - size), offered))


def _handle_context_window(argument: str, console: Console) -> None:
    """Show or set the context window, from the chat.

    The setting has existed install-wide since the web portal needed it
    (`runtime/settings.chat_max_ctx`, read live by `simple_chat.max_ctx`), and
    the terminal - the surface people actually use - had no way to reach it.
    Changing a window meant exporting an environment variable and restarting.
    """
    from shamsu.agents.simple_chat import max_ctx, output_reserve, summary_budget
    from shamsu.context.budget import ctx_window_for_model
    from shamsu.runtime.models import model_for_role
    from shamsu.runtime.settings import chat_max_ctx, chat_model, update_settings

    pinned = os.environ.get("SHAMSU_CHAT_MAX_CTX", "").strip()
    wanted = argument.strip()

    if not wanted:
        current = max_ctx()
        saved = chat_max_ctx()
        source = (
            "SHAMSU_CHAT_MAX_CTX (an environment variable, which always wins)"
            if pinned.isdigit()
            else ("saved with /context window" if saved else "the default")
        )
        reserve = output_reserve(current)
        console.print(
            f"Context window: [bold]{current:,}[/bold] tokens ({current // 1024}k), from {source}.\n"
            f"  reply reserve : {reserve:,} ({100 * reserve // current}% of it)\n"
            f"  rolling summary cap : {summary_budget(current):,}\n\n"
            f"[dim]Set it with `/context window <tokens>` - e.g. "
            f"{', '.join(str(w) for w in _OFFERED_WINDOWS)}. Bigger is not free: "
            "Ollama reserves the KV cache for the WHOLE window up front, so a "
            "window your card cannot hold spills to CPU and gets slower, not "
            "bigger.[/dim]"
        )
        return

    asked = parse_ctx_window(wanted)
    if asked is None:
        console.print(
            "[red]Usage: /context window <tokens>, e.g. /context window 16384 "
            "or /context window 16k[/red]"
        )
        return
    if asked < _MIN_CTX_WINDOW:
        # The same floor `settings.chat_max_ctx` enforces, said out loud rather
        # than silently ignored - a number that is accepted and then discarded
        # is how someone spends an afternoon wondering why nothing changed.
        console.print(
            f"[red]{_MIN_CTX_WINDOW} is the smallest usable window - below it the "
            "system prompt and one tool schema do not both fit.[/red]"
        )
        return
    # Snap, and SAY so. `32786` - one key away from 32768 - was saved live on
    # 2026-08-30 and cost a ~6GB model reload on every background call for as
    # long as it stood, because simple mode asked for 32786 and everything else
    # asked for 32768. A window is not a dial; it is one of four values.
    size = snap_ctx_window(asked)
    if size != asked:
        console.print(
            f"[yellow]{asked:,} is not one of the windows SHAMSU uses "
            f"({', '.join(f'{w:,}' for w in _OFFERED_WINDOWS)}) - saving the "
            f"nearest, {size:,}.[/yellow]\n"
            "[dim]A window that no other call shares makes Ollama reload the "
            "model on every call that does not share it.[/dim]"
        )
    # What the MODEL can hold, not just what the card can. Asking a 32k model
    # for 64k does not fail loudly - it is silently clamped somewhere below,
    # and every budget downstream then believes in room that is not there.
    model_ceiling = ctx_window_for_model(chat_model() or model_for_role("agent-chat"))
    if size > model_ceiling:
        console.print(
            f"[yellow]The active model tops out at {model_ceiling:,} tokens; "
            f"saving that instead of {size:,}.[/yellow]"
        )
        size = snap_ctx_window(min(size, model_ceiling))
    try:
        update_settings(chat_max_ctx=size)
    except Exception as exc:  # noqa: BLE001 - the user asked for a change; say if it failed
        console.print(f"[red]Could not save that: {exc}[/red]")
        return
    console.print(
        f"Context window set to [bold]{size:,}[/bold] tokens ({size // 1024}k). "
        "It applies to the next turn, on every surface."
    )
    if pinned.isdigit():
        # Saved, but not in effect. Reporting success without this would be a
        # lie by omission: the env var wins by design.
        console.print(
            f"[yellow]Note: SHAMSU_CHAT_MAX_CTX={pinned} is set in this "
            "environment and overrides it. Unset it for the saved value to "
            "take effect.[/yellow]"
        )


def _describe_background_processes(workspace: Path) -> list[str]:
    """One line per live background process, newest last. Empty when there are none."""
    from shamsu.tools.executor import background_processes

    lines: list[str] = []
    for record in background_processes(workspace):
        started = record.get("started")
        try:
            age = time.time() - float(started)
            ago = f"{int(age // 3600)}h{int(age % 3600) // 60:02d}m" if age >= 3600 else f"{int(age // 60)}m"
        except (TypeError, ValueError):
            ago = "?"
        port = record.get("port")
        where = f" on port {port}" if port else ""
        lines.append(
            f"  pid {record.get('pid')}{where}, running {ago} - {str(record.get('command'))[:70]}"
        )
    return lines


def _report_stranded_processes(workspace: Path, console: Console) -> None:
    """Say what a previous session left running here.

    Called once when a workspace is opened. Reporting rather than killing: a
    server someone deliberately left up is a normal thing to come back to, and
    taking it out from under them would be its own failure. What was missing was
    ever being TOLD.

    Live 2026-08-31: `python -m http.server 8000` from a session that ended at
    01:59 was still holding port 8000 at 08:20. Nothing on disk named it, so
    nothing could have reported it and nothing could have stopped it.
    """
    lines = _describe_background_processes(workspace)
    if not lines:
        return
    console.print(
        f"[yellow]{len(lines)} background process(es) from an earlier session are "
        "still running here:[/yellow]"
    )
    for line in lines:
        console.print(f"[dim]{line}[/dim]")
    console.print("[dim]  `/processes stop <pid>` or `/processes stop all`[/dim]")


def _handle_processes(normalized_input: str, workspace: Path, console: Console) -> None:
    """`/processes`, `/processes stop <pid>`, `/processes stop all`.

    The servers `run_command` starts in the background were tracked only in
    memory, so nothing outside `executor.py` could see them and only a CLEAN
    interpreter exit ever stopped them - not a closed console window, not a
    kill, not a crash. This is the half that was missing: a way to look, and a
    way to stop one.
    """
    from shamsu.tools.executor import (
        stop_all_background_processes,
        stop_background_process,
    )

    parts = normalized_input.split()
    action = parts[1].lower() if len(parts) > 1 else ""
    target = parts[2] if len(parts) > 2 else ""

    if not action:
        lines = _describe_background_processes(workspace)
        if not lines:
            console.print("Nothing is running in the background for this workspace.")
            return
        console.print(f"[bold]{len(lines)} background process(es)[/bold]")
        for line in lines:
            console.print(line)
        console.print("\n[dim]Stop one with `/processes stop <pid>`, or all of them "
                      "with `/processes stop all`.[/dim]")
        return

    if action != "stop":
        console.print("[red]Usage: /processes, /processes stop <pid>, /processes stop all[/red]")
        return

    if target.lower() == "all":
        stopped = stop_all_background_processes(workspace)
        if not stopped:
            console.print("Nothing was running.")
            return
        for record in stopped:
            console.print(f"Stopped pid {record.get('pid')} - {str(record.get('command'))[:70]}")
        return

    if not target.isdigit():
        console.print("[red]Usage: /processes stop <pid>, or /processes stop all[/red]")
        return
    pid = int(target)
    if stop_background_process(workspace, pid):
        console.print(f"Stopped pid {pid}.")
    else:
        console.print(f"pid {pid} was not running; forgotten.")


def _handle_set(normalized_input: str, console: Console) -> None:
    """`/set`, `/set <key>`, `/set <key> <value>` for the numeric ceilings.

    The limits people actually needed to change - how many steps a turn may
    take, how long it may run, how long an approval waits - were reachable only
    by exporting an environment variable and restarting, or by editing the
    source. The context window got a command of its own when the web portal
    needed it; these three never did.

    Deliberately only the ceilings. The window SHARES (`tool_result_budget`,
    the skeleton ratio) stay fractions of the live window: a share follows a
    window that moves and an absolute number does not, which is exactly the bug
    fixed alongside this.
    """
    from shamsu.runtime.settings import (
        NUMERIC_LIMITS,
        load_settings,
        numeric_limit,
        update_settings,
    )

    parts = normalized_input.split(maxsplit=2)
    key = parts[1].lower() if len(parts) > 1 else ""
    value = parts[2].strip() if len(parts) > 2 else ""
    saved = load_settings()

    if not key:
        console.print("[bold]Settings you can change from here[/bold]\n")
        for name, (floor, default, description) in NUMERIC_LIMITS.items():
            current = numeric_limit(name)
            source = (
                "environment"
                if os.environ.get(f"SHAMSU_{name.upper()}", "").strip()
                else ("saved" if name in saved else "default")
            )
            console.print(
                f"  [cyan]{name:<20}[/cyan] {current:g}  [dim]({source}; "
                f"min {floor:g}, default {default:g}) - {description}[/dim]"
            )
        console.print(
            "\n[dim]Set one with `/set <name> <value>`. "
            "The context window has its own command: `/context window`.[/dim]"
        )
        return

    if key not in NUMERIC_LIMITS:
        # Name the near miss rather than the whole table - the same correction
        # `_execute` gives a model that invents a tool name.
        close = [name for name in NUMERIC_LIMITS if name.startswith(key[:3])]
        hint = f" Did you mean {' or '.join(close)}?" if close else ""
        console.print(
            f"[red]There is no setting called {key}.[/red]{hint}\n"
            "[dim]`/set` on its own lists them.[/dim]"
        )
        return

    floor, default, description = NUMERIC_LIMITS[key]
    if not value:
        console.print(
            f"[cyan]{key}[/cyan] = {numeric_limit(key):g}  [dim]({description}; "
            f"min {floor:g}, default {default:g})[/dim]\n"
            f"[dim]Change it with `/set {key} <value>`, or `/set {key} default` "
            "to unset.[/dim]"
        )
        return

    if value.lower() in {"default", "reset", "unset"}:
        update_settings(**{key: None})
        console.print(f"{key} reset to its default, {default:g}.")
        return

    try:
        number = float(value)
    except ValueError:
        console.print(f"[red]{value!r} is not a number. `/set {key} <number>`[/red]")
        return
    if number < floor:
        # Refused, not clamped. A ceiling below its floor is a mistake about
        # what the number means, and silently substituting a different one is
        # how someone spends an afternoon wondering why nothing changed.
        console.print(
            f"[red]{key} cannot go below {floor:g} - {description}.[/red]"
        )
        return
    stored = int(number) if float(number).is_integer() else number
    try:
        update_settings(**{key: stored})
    except Exception as exc:  # noqa: BLE001 - the user asked; say if it failed
        console.print(f"[red]Could not save that: {exc}[/red]")
        return
    console.print(f"{key} set to [bold]{stored:g}[/bold]. It applies to the next turn.")
    if os.environ.get(f"SHAMSU_{key.upper()}", "").strip():
        console.print(
            f"[yellow]Note: SHAMSU_{key.upper()} is set in this environment and "
            "overrides it. Unset it for the saved value to take effect.[/yellow]"
        )


def _handle_context(
    normalized_input: str,
    workspace: Path,
    console: Console,
) -> None:
    from shamsu.context.budget import MODEL_CONTEXT_WINDOWS, SAFE_FALLBACK_CTX_WINDOW
    from shamsu.runtime.models import active_tier, tier_model_specs

    parts = normalized_input.split(maxsplit=2)
    sub = parts[1].lower() if len(parts) > 1 else ""
    mgr = _get_budget_manager(workspace, console)

    if sub == "status":
        from shamsu.agents.simple_chat import max_ctx

        tier = active_tier()
        cap = max_ctx()
        rows: list[str] = [f"Active tier: {tier.value}", ""]
        for spec in tier_model_specs(tier):
            ctx = MODEL_CONTEXT_WINDOWS.get(spec.name, SAFE_FALLBACK_CTX_WINDOW)
            # What the MODEL can do, and what it is actually asked for. Showing
            # only the first read as a promise: a 9B advertising "ctx 256k" sat
            # directly above a turn that was running in 32k and degrading, and
            # nothing on screen explained the gap.
            used = min(ctx, cap)
            window = f"ctx {used // 1024}k"
            if used < ctx:
                window += f" [dim](of {ctx // 1024}k, capped)[/dim]"
            rows.append(
                f"  {spec.name:<35}  {window}  roles: {', '.join(spec.roles[:4])}"
            )
        rows.append("")
        rows.append(
            f"[dim]Chat runs at most {cap // 1024}k however large the model's own window is."
        )
        rows.append(
            "Ollama reserves the KV cache for the WHOLE num_ctx up front, so the window"
        )
        rows.append(
            "is VRAM you have already spent - measured on an 8GB card, 32k fits on the"
        )
        rows.append("GPU with a q8_0 cache and f16 does not.[/dim]")
        rows.append("")
        calib = mgr._calibration
        if calib:
            rows.append("Calibration corrections (actual/estimated EMA):")
            for model, factor in calib.items():
                rows.append(f"  {model:<35}  ×{factor:.3f}")
        else:
            rows.append("No calibration data yet (accumulates after first model call).")
        console.print(Panel("\n".join(rows), title="Context Status", border_style="cyan"))

    elif sub == "meter":
        from shamsu.agents.simple_chat import SESSION_COUNTERS as counters

        if not counters.calls:
            # A resumed conversation has a real answer to this question before
            # it has made a single call: the transcript that is about to be
            # sent already exists on disk. Reporting "no calls yet" was true
            # about the process and useless about the thread.
            console.print(_resumed_context_estimate(workspace))
            return
        drift = (
            f"{counters.last_prompt_tokens / counters.last_estimate:.2f}x"
            if counters.last_estimate
            else "n/a"
        )
        lines_out = [
            counters.meter(),
            "",
            f"  model calls        : {counters.calls}",
            f"  last prompt (real) : {counters.last_prompt_tokens:,} tokens"
            "   <- Ollama prompt_eval_count",
            f"  our estimate was   : {counters.last_estimate:,} tokens  (off by {drift})",
            "",
            f"  compactions        : {counters.compactions}",
            f"  payload elisions   : {counters.evictions}",
            f"  truncated replies  : {counters.truncations}",
            "",
            f"  total prompt       : {counters.total_prompt:,} tokens "
            f"(avg {counters.average_prompt:,}/call)",
            f"  total completion   : {counters.total_completion:,} tokens",
            f"  efficiency         : {counters.efficiency:.1f}%  "
            "[dim](completion per 100 prompt tokens - higher is better)[/dim]",
            "",
            "[dim]Where the last prompt went (one total tells you the window is",
            "full, never what filled it):[/dim]",
            *_context_bucket_rows(),
            "",
            "[dim]Compactions should be RARE. A count that climbs once per turn is",
            "the same-messages-every-turn bug, not healthy behaviour. Truncated",
            "replies should be zero.[/dim]",
        ]
        console.print(Panel(chr(10).join(lines_out), title="Context Meter", border_style="cyan"))

    elif sub in ("budget", "inspect"):
        result = mgr.last_result
        if result is None:
            console.print("[dim]No model calls made yet this session.[/dim]")
            return
        lines = [
            mgr.format_indicator(result),
            "",
            f"  model        : {result.model_name}",
            f"  specialist   : {result.specialist}",
            f"  estimated    : {result.estimated_tokens:,} tokens",
            f"  context window: {result.context_window:,} tokens",
            f"  usable       : {result.usable_tokens:,} tokens",
            f"  reserve      : {result.reserve_tokens:,} tokens",
            f"  usage        : {result.usage_pct}%",
            f"  compacted    : {result.compacted}",
        ]
        console.print(Panel("\n".join(lines), title="Context Budget", border_style="cyan"))

    elif sub == "compact":
        # Simple mode's compaction, not `ContextBudgetManager`'s. That manager
        # belongs to the legacy path; describing its threshold here told people
        # about a mechanism that was not the one running, on the default loop.
        from shamsu.agents.simple_chat import SESSION_COUNTERS as counters
        from shamsu.agents.simple_chat import max_ctx, summary_budget

        window = max_ctx()
        lines = [
            "Compaction summarises the turns that no longer fit, once per user "
            "turn, before the round loop runs.",
            "",
            f"  window                : {window:,} tokens",
            f"  rolling summary cap   : {summary_budget(window):,} tokens (~6% of the window)",
            f"  compactions so far    : {counters.compactions}",
            f"  payload elisions      : {counters.evictions}",
            "",
            "[dim]Elision is the cheap one and runs mid-turn: it shrinks old "
            "tool-call payloads in memory, losslessly, because the file is "
            "still on disk. Compaction is the model-driven one and records what "
            "was DECIDED, which a deterministic digest cannot.[/dim]",
            "",
            "[dim]`/clear` starts the model fresh without losing the transcript. "
            "`/compact` shows the summary the model is carrying, "
            "`/compact clear` forgets it. A compaction count that climbs once "
            "per turn means the window is too small for the work - "
            "`/context window` to change it.[/dim]",
        ]
        console.print(Panel("\n".join(lines), title="Compaction", border_style="cyan"))
    elif sub == "window":
        _handle_context_window(parts[2] if len(parts) > 2 else "", console)

    elif sub == "show":
        # Simple mode's numbers, not `chat_loop`'s. Those constants belong to
        # the legacy path, are frozen at import, and disagree: this panel was
        # reporting a 2,000-token per-tool-result cap while the default loop
        # was using 8,000. A status command that lies about the number most
        # responsible for filling the window is worse than no status command.
        from shamsu.agents.simple_chat import MAX_TOOL_RESULT_TOKENS, max_ctx, output_reserve
        from shamsu.ui.trace import read_trace_mode

        window = max_ctx()
        lines = [
            f"Trace mode         : {read_trace_mode(workspace)}",
            f"Chat context window: {window // 1024}k tokens  (`/context window` to change)",
            f"Reserved for reply : {output_reserve(window):,} tokens "
            f"({100 * output_reserve(window) // window}% of the window)",
            f"Per-tool-result cap: {MAX_TOOL_RESULT_TOKENS:,} tokens",
            "",
            "The working trace now surfaces (at 'normal' verbosity):",
            "  - Search : each search_index query + its top file hits and scores",
            "  - Reasoning : a dim one-line glimpse of the model's reasoning trace",
            "  - Verify : the deterministic verify verdict after writes",
            "",
            "Use `/trace verbose` for full args + reasoning, `/context budget` for the",
            "last model call's token usage, `/context status` for windows/calibration.",
        ]
        # Best-effort bookkeeping that failed silently this session (gap G3).
        # Zero is the healthy state; anything here means a side channel (audit
        # trail, session state, transcript) is broken and worth investigating.
        rows = swallowed.snapshot()
        lines.append("")
        if rows:
            lines.append(f"Swallowed bookkeeping errors this session: {swallowed.total()}")
            for where, count, last_error in rows[:8]:
                lines.append(f"  {where:<32} x{count}  last: {last_error}")
        else:
            lines.append("Swallowed bookkeeping errors this session: 0 (all side channels healthy)")
        console.print(Panel("\n".join(lines), title="Context & Observability", border_style="cyan"))

    else:
        console.print(
            "[red]Usage: /context "
            "status|budget|meter|inspect|compact|show|window[/red]"
        )


def _os_env_flag(name: str) -> bool:
    """True when an environment variable is set to a truthy value."""
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _call_accepts_keyword(callable_obj: Any, keyword: str) -> bool:
    try:
        signature = inspect.signature(callable_obj)
    except (TypeError, ValueError):
        return True
    return any(
        param.kind is inspect.Parameter.VAR_KEYWORD or name == keyword
        for name, param in signature.parameters.items()
    )


def _make_llm_manager(
    session_logger: SessionLogger | None,
    console: Console,
    workspace: Path | None = None,
    *,
    lightweight: bool = False,
) -> LLMManager:
    """Build the specialist LLM manager. `lightweight=True` is for one-shot small
    talk: it drops the context-budget indicator and the reasoning-trace glimpse,
    so a greeting reply is a clean single line instead of a "ctx qa .../32.8k"
    header followed by a "Reasoning:" dump - nobody wants a chain-of-thought
    for "hi"."""
    lazy_progress = _LazyModelPullProgress(console)
    budget_manager = (
        None if lightweight or workspace is None else _get_budget_manager(workspace, console)
    )
    kwargs: dict[str, Any] = {
        "session_logger": session_logger,
        "model_pull_progress": lazy_progress.as_model_pull_progress(),
        "action_ledger": get_current_run(),
    }
    if not lightweight and _call_accepts_keyword(LLMManager, "on_activity"):
        kwargs["on_activity"] = lambda message: console.print(f"[dim]{message}[/dim]")
    if budget_manager is not None and _call_accepts_keyword(LLMManager, "budget_manager"):
        kwargs["budget_manager"] = budget_manager
    # Surface a reasoning model's chain-of-thought on the specialist path (QA,
    # PRD build and planner). The chat loop already shows its own; without
    # this, everything that runs OUTSIDE the loop reasoned invisibly.
    if (
        not lightweight
        and workspace is not None
        and _call_accepts_keyword(LLMManager, "on_thinking")
    ):
        kwargs["on_thinking"] = _make_thinking_reporter(console, session_logger, workspace)
    return LLMManager(**kwargs)


def _thinking_preview(thinking: str, limit: int = 200) -> str:
    """A one-line, bounded glimpse of a reasoning trace for the normal-verbosity
    Reasoning line (the full trace goes to the session log / verbose mode)."""
    one_line = " ".join((thinking or "").split())
    if len(one_line) <= limit:
        return one_line
    return one_line[:limit].rstrip() + "..."


def _make_thinking_reporter(
    console: Console, session_logger: SessionLogger | None, workspace: Path
) -> Callable[[str, str], None]:
    def report(model: str, thinking: str) -> None:
        emit_trace(
            console,
            session_logger,
            workspace,
            "assistant.thinking",
            _thinking_preview(thinking),
            {"model": model, "thinking_chars": len(thinking)},
            level="normal",
        )

    return report


def _pull_models_with_progress(
    ollama_path: Path,
    models: list[str],
    console: Console,
) -> dict[str, int]:
    results: dict[str, int] = {}
    with _build_pull_progress(console) as progress:
        for model in models:
            task_id = progress.add_task(f"Pulling {model} (resumes if interrupted)", total=None)
            exit_code = pull_model_streaming(
                ollama_path,
                model,
                progress_callback=lambda _chunk, task_id=task_id: progress.advance(task_id),
            )
            results[model] = exit_code
            progress.update(
                task_id, description=f"{'Installed' if exit_code == 0 else 'Failed'} {model}"
            )
    return results


def _print_model_pull_results(results: dict[str, int], console: Console) -> None:
    for model, exit_code in results.items():
        if exit_code == 0:
            console.print(f"[green]{model}: installed[/green]")
        else:
            console.print(
                f"[red]{model}: failed with exit {exit_code}. Re-run `models pull` to resume.[/red]"
            )


def _handle_django(
    user_input: str,
    workspace: Path,
    console: Console,
    session_logger: SessionLogger | None = None,
) -> None:
    parts = user_input.split(maxsplit=2)
    command = parts[1].strip().lower() if len(parts) > 1 else ""
    project_dir = parts[2].strip() if len(parts) > 2 else "."
    if command == "setup":
        result = DjangoSetupRunner(workspace, session_logger=session_logger).run(project_dir)
        _print_django_setup_result(result, console)
        return
    if command == "test":
        result = DjangoTestRunner(workspace, session_logger=session_logger).run(project_dir)
        _print_django_test_result(result, console)
        return
    console.print("[red]Usage: django setup|test|fix-tests [project-dir][/red]")


def _print_django_setup_result(result: DjangoSetupResult, console: Console) -> None:
    table = Table(title="Django Setup")
    table.add_column("Step")
    table.add_column("Command")
    table.add_column("Exit")
    for command in result.commands:
        style = "green" if command.ok else "red"
        table.add_row(command.step, command.command, f"[{style}]{command.exit_code}[/{style}]")
    if not result.commands and result.failures:
        failure = result.failures[0]
        table.add_row(failure.step, failure.command or "validate project", "[red]1[/red]")
    console.print(table)
    if result.ok:
        console.print("[green]Django dependencies installed and migrations completed.[/green]")
        return
    console.print(Panel(result.bugfix_context, title="Setup Failure", border_style="red"))


def _print_django_test_result(result, console: Console) -> None:
    table = Table(title="Django Tests")
    table.add_column("Passed")
    table.add_column("Failed")
    style = "green" if result.failed == 0 else "red"
    table.add_row(str(result.passed), str(result.failed), style=style)
    console.print(table)
    if result.failures:
        failures = "\n".join(
            f"- {failure.test_name} {failure.file}:{failure.line or ''} {failure.error_message}"
            for failure in result.failures
        )
        console.print(Panel(failures, title="Failures", border_style="red"))


def _print_runtime_status(console: Console, status=None) -> None:
    status = status or collect_status()
    table = Table(title="Local Runtime")
    table.add_column("Item")
    table.add_column("Value")
    table.add_row("Inference", "local-only Ollama")
    table.add_row("Tier", status.tier)
    table.add_row("Model override", active_model_override() or "none")
    table.add_row("Active model", model_for_role("qa"))
    table.add_row("Endpoint", status.base_url)
    table.add_row("Ollama", status.ollama_path or "not found")
    table.add_row("Server", "running" if status.server_running else "not running")
    table.add_row("Missing models", ", ".join(status.missing_models) or "none")
    table.add_row("Status", status_text(status))
    console.print(table)


# How stale or how long an interactive session may get before a restart starts a
# fresh one. Deliberately looser than the headless bounds - picking work back up
# after lunch is normal - but not unbounded, which is what left one session per
# workspace running forever and feeding old work into every compiled frame.
_SESSION_MAX_AGE_SECONDS = _env_int_at_least("SHAMSU_SESSION_MAX_AGE_SECONDS", 8 * 3600, 60)
_SESSION_MAX_MESSAGES = _env_int_at_least("SHAMSU_SESSION_MAX_MESSAGES", 200, 10)


def _start_session(args: argparse.Namespace, workspace: Path, console: Console) -> SessionLogger:
    manager = SessionManager(workspace)
    reason = "new session"
    if args.new_session is not None:
        logger = manager.create_session(args.new_session)
    elif args.session:
        logger = manager.resume_session(args.session)
        reason = "resumed"
    else:
        logger, reason = manager.resume_or_start(
            max_age_seconds=_SESSION_MAX_AGE_SECONDS,
            max_messages=_SESSION_MAX_MESSAGES,
        )
    console.print(
        f"[dim]Session: {logger.session_id} ({logger.metadata.title}) - {reason}. "
        "`/sessions list` to see others, `/sessions close` to end this one.[/dim]"
    )
    _announce_other_threads(manager, logger, console)
    _announce_stale_files(logger, console)
    _announce_recovered_transcript(logger, console)
    return logger


def _announce_recovered_transcript(logger: Any, console: Any) -> None:
    """Say so when the transcript had to be rescued.

    A reformatted `messages.jsonl` used to hydrate as ONE message with no
    warning - the agent worked with almost no history and nobody could tell.
    Recovery is good; recovering silently is how the original bug hid.
    """
    try:
        logger.read_messages(1)
        rescued = getattr(logger, "recovered_message_count", 0)
    except Exception:
        return
    if rescued:
        console.print(
            f"[yellow]Note: this session's transcript is no longer line-delimited "
            f"JSON - recovered {rescued} messages from it. Something reformatted "
            f"{logger.messages_path.name}; history is intact but the file should "
            "not be edited by hand.[/yellow]"
        )


def _announce_other_threads(manager: Any, current: Any, console: Any, limit: int = 5) -> None:
    """Name the other threads, so resuming one is discoverable.

    Persistence was never the problem - a conversation survives a reboot and a
    full model eviction. Finding it was: the old sessions sat on disk behind a
    command you had to already know, so starting a new thread read as "yesterday
    is gone". This is the sidebar every chat app has, in one line.
    """
    try:
        others = [
            item for item in manager.list_sessions()
            if item.session_id != current.session_id and item.status == "active"
        ][:limit]
    except Exception:
        return
    if not others:
        return
    console.print("[dim]Other threads you can resume:[/dim]")
    for item in others:
        console.print(
            f"[dim]  /sessions resume {item.session_id}   "
            f"{item.title} ({item.message_count} messages)[/dim]"
        )


def _announce_stale_files(logger: Any, console: Any, limit: int = 8) -> None:
    """Name files that changed while this thread was away.

    The workspace LISTING is rebuilt every round, so layout is never stale. What
    goes stale is file CONTENT quoted in old `read_file` results - the model
    will happily act on a week-old copy. This says which memories to distrust.
    """
    try:
        changed = logger.files_changed_since_last_activity(limit=limit + 1)
    except Exception:
        return
    if not changed:
        return
    shown = ", ".join(changed[:limit])
    more = f" (+{len(changed) - limit} more)" if len(changed) > limit else ""
    console.print(
        f"[dim]Changed since this thread was last active: {shown}{more}. "
        "Re-read those before editing them.[/dim]"
    )


def _handle_sessions(
    user_input: str,
    manager: SessionManager,
    current: SessionLogger,
    console: Console,
) -> SessionLogger:
    parts = user_input.split(maxsplit=3)
    command = parts[1].lower() if len(parts) > 1 else "list"
    # The rest after the subcommand, kept intact for multi-word queries.
    _, _, after_command = user_input.partition(" ")
    argument = after_command.partition(" ")[2].strip() if " " in after_command.strip() else ""
    try:
        if command == "list":
            table = Table(title="Sessions")
            table.add_column("ID")
            table.add_column("Title")
            table.add_column("Status")
            table.add_column("Updated")
            table.add_column("Events")
            for item in manager.list_sessions():
                table.add_row(
                    item.session_id, item.title, item.status, item.updated_at, str(item.event_count)
                )
            console.print(table)
            return current
        if command == "current":
            _print_session(current.metadata, console)
            return current
        if command == "fork":
            # A fresh window that still remembers where it came from. The
            # parent keeps every byte and the link is recorded, so `history`
            # still reaches across it - forking costs nothing in recall.
            forked = manager.fork(current.session_id, argument or None)
            console.print(
                f"[green]Forked[/green] {current.metadata.title} -> "
                f"{forked.metadata.title} ({forked.session_id})"
            )
            console.print(
                "[dim]The earlier conversation is kept in full and stays "
                "searchable with `/sessions history <query>`.[/dim]"
            )
            return forked
        if command == "history":
            if not argument:
                console.print("[yellow]Say what to look for: /sessions history <query>[/yellow]")
                return current
            from shamsu.session.history import render_hits, search_history

            hits = search_history(manager, current.session_id, argument)
            console.print(render_hits(hits, argument))
            return current
        if command == "tree":
            chain = manager.ancestry(current.session_id)
            if len(chain) == 1:
                console.print("[dim]This conversation has not been forked.[/dim]")
                return current
            for depth, item in enumerate(reversed(chain)):
                marker = "  " * depth + ("* " if item.session_id == current.session_id else "- ")
                console.print(f"{marker}{item.title}  [dim]{item.session_id}[/dim]")
            return current
        if command == "show" and len(parts) >= 3:
            _print_session(manager.resolve(parts[2]), console)
            return current
        if command == "resume" and len(parts) >= 3:
            resumed = manager.resume_session(parts[2])
            # The moment the thread changes, the old thread's numbers stop
            # being an answer to "how full is my context?". Before this, they
            # kept being reported against the new one.
            _point_counters_at(resumed.session_id)
            console.print(f"[green]Resumed session {resumed.session_id}[/green]")
            return resumed
        if command == "rename" and len(parts) >= 4:
            renamed = manager.rename_session(parts[2], parts[3])
            console.print(
                f'[green]Renamed session {renamed.session_id} to "{renamed.title}"[/green]'
            )
            if renamed.session_id == current.session_id:
                return SessionLogger(manager, renamed)
            return current
        if command == "new":
            # Start a fresh thread WITHOUT ending the current one. `close` was
            # the only way to get a new session from inside the REPL, which
            # forced you to end work you wanted to keep just to start something
            # else in the same workspace. The old session stays active and
            # resumable by id.
            previous = current.session_id
            title = argument.strip() or None
            logger = manager.create_session(title)
            console.print(
                f"[green]Started session {logger.session_id} ({logger.metadata.title}).[/green]\n"
                f"[dim]{previous} is still open - `/sessions resume {previous}` to go back.[/dim]"
            )
            return logger
        if command == "close":
            target = parts[2] if len(parts) >= 3 else current.session_id
            closed = manager.close_session(target)
            console.print(f"[yellow]Closed session {closed.session_id}[/yellow]")
            if closed.session_id == current.session_id:
                return manager.create_session()
            return current
        if command == "export" and len(parts) >= 3:
            path = manager.export_session(parts[2])
            console.print(f"[green]Exported session bundle: {path}[/green]")
            return current
        if command == "trace":
            logger = manager.logger_for(parts[2]) if len(parts) >= 3 else current
            _print_session_trace(logger, console)
            return current
        if command == "summary":
            logger = manager.logger_for(parts[2]) if len(parts) >= 3 else current
            _print_session_summary(logger, console)
            return current
        if command == "memory":
            logger = manager.logger_for(parts[2]) if len(parts) >= 3 else current
            _print_session_memory(logger, console)
            return current
        if command == "search":
            if not argument:
                console.print("[red]Usage: /sessions search <query>[/red]")
                return current
            _print_session_search(manager, argument, console)
            return current
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]", soft_wrap=True)
        return current
    console.print(
        "[red]Usage: sessions list|current|show|resume|rename|close|export|trace|summary|memory|search[/red]"
    )
    return current


# Structured action events safe to surface in `/sessions trace`. Deliberately
# excludes raw model turns and planner output (chat.message, planner.plan,
# llm.request/response, user.prompt) so no hidden chain-of-thought leaks.
_TRACE_ALLOW_PREFIXES = (
    "router.",
    "route.",
    "workflow.",
    "agent.tool",
    "agent.run",
    "agent.stuck",
    "command.",
    "patch.",
    "tool.",
    "web.",
    "browser.",
    "approval.",
    "context.pack",
    "memory.write",
    "memory.long_term",
    "memory.local",
    "memory.retrieved",
    "session.route",
    "session.pending_action",
    "session.started",
    "session.resumed",
    "session.closed",
    "session.auto_titled",
    "assistant.message",
)


def _is_trace_event(event_type: str) -> bool:
    return any(event_type.startswith(prefix) for prefix in _TRACE_ALLOW_PREFIXES)


def _trace_line(event: dict[str, Any]) -> str:
    event_type = str(event.get("event_type", ""))
    payload = event.get("payload", {}) or {}
    summary = str(event.get("summary", "")).strip()
    if event_type == "router.decision":
        return f"Route: {payload.get('intent') or payload.get('route') or summary}"
    if event_type == "session.route.updated":
        return f"Route: {payload.get('route') or '-'}"
    if event_type.startswith("workflow."):
        label = event_type.split(".", 1)[1]
        return f"Workflow {label}: {summary or payload.get('intent', '')}".strip()
    if event_type == "agent.tool_call":
        return f"Tool call: {payload.get('tool_name', '?')}"
    if event_type == "agent.tool_result":
        ok = "ok" if payload.get("ok") else "failed"
        return f"Tool: {payload.get('tool_name', '?')} {ok}"
    if event_type.startswith("command."):
        return f"Command {event_type.split('.', 1)[1]}: {summary}"
    if event_type.startswith("patch."):
        return f"Patch {event_type.split('.', 1)[1]}: {summary}"
    if event_type.startswith("browser."):
        return f"Browser {event_type.split('.', 1)[1]}: {summary}"
    if event_type.startswith("web."):
        return f"Web {event_type.split('.', 1)[1]}: {summary}"
    if event_type.startswith("approval."):
        return f"Approval {event_type.split('.', 1)[1]}: {summary}"
    if event_type.startswith("memory."):
        return f"Memory: {summary or event_type}"
    if event_type == "assistant.message":
        return f"Final: {summary or _clip_text(str(payload.get('message', '')), 100)}"
    return f"{event_type}: {summary}"


def _print_session_trace(logger: SessionLogger, console: Console) -> None:
    events = [
        event for event in logger.tail(400) if _is_trace_event(str(event.get("event_type", "")))
    ]
    if not events:
        console.print("[dim]No structured trace events for this session yet.[/dim]")
        return
    table = Table(title=f"Trace — {logger.metadata.title}")
    table.add_column("Time")
    table.add_column("Action")
    for event in events[-60:]:
        table.add_row(str(event.get("timestamp", ""))[11:19], _trace_line(event))
    console.print(table)


def _print_session_summary(logger: SessionLogger, console: Console) -> None:
    summary = logger.read_summary()
    if not summary.strip():
        # No summary persisted yet: generate a deterministic one on demand.
        summary = logger.update_summary_from_events()
    console.print(
        Panel(
            summary.strip() or "No summary available.", title=f"Summary — {logger.metadata.title}"
        )
    )


def _print_session_memory(logger: SessionLogger, console: Console) -> None:
    records = logger.read_local_memory()
    if not records:
        console.print("[dim]No local session memory recorded yet.[/dim]")
        return
    table = Table(title=f"Session Memory — {logger.metadata.title}")
    table.add_column("Kind")
    table.add_column("Memory")
    table.add_column("When")
    for record in records[-40:]:
        table.add_row(
            str(record.get("kind", "")),
            _clip_text(str(record.get("text", "")), 200),
            str(record.get("timestamp", ""))[:19],
        )
    console.print(table)


def _print_session_search(manager: SessionManager, query: str, console: Console) -> None:
    matches = manager.search_sessions(query)
    if not matches:
        console.print(f"[dim]No sessions matched: {query}[/dim]")
        return
    table = Table(title=f"Search — {query}")
    table.add_column("Session")
    table.add_column("Title")
    table.add_column("Source")
    table.add_column("Snippet")
    for match in matches:
        table.add_row(
            str(match.get("session_id", ""))[:19],
            _clip_text(str(match.get("title", "")), 24),
            f"{match.get('source', '')}/{match.get('role', '')}".rstrip("/-"),
            _clip_text(str(match.get("snippet", "")), 70),
        )
    console.print(table)


def _clip_text(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _print_session(metadata, console: Console) -> None:
    table = Table(title=f"Session {metadata.session_id}")
    table.add_column("Field")
    table.add_column("Value")
    for key, value in metadata.__dict__.items():
        table.add_row(key, str(value))
    console.print(table)


def _handle_log(user_input: str, logger: SessionLogger, console: Console) -> None:
    parts = user_input.split()
    count = 20
    if len(parts) >= 3 and parts[1].lower() == "tail":
        try:
            count = int(parts[2])
        except ValueError:
            count = 20
    events = logger.tail(count=count)
    if not events:
        console.print("[yellow]No session events yet.[/yellow]")
        return
    table = Table(title=f"Last {len(events)} Events")
    table.add_column("Time")
    table.add_column("Type")
    table.add_column("Summary")
    for event in events:
        table.add_row(event["timestamp"], event["event_type"], event.get("summary", ""))
    console.print(table)


def _simple_build_seed(user_input: str, workspace: Path) -> str:
    """Turn `/build <prd>` into the one instruction that starts a build.

    The slash is already stripped by the command router, so "build the login
    page" and "/build SPEC.md" arrive identically. Only treat it as the command
    when the argument names a file that exists - otherwise ordinary prose
    beginning with "build" would be hijacked into a PRD run.
    """
    from shamsu.agents.simple_prompt import build_instruction

    text = (user_input or "").strip()
    if not text.lower().startswith("build "):
        return ""
    argument = text[len("build "):].strip().strip('"').strip("'")
    if not argument:
        return ""
    try:
        candidate = (workspace / argument).resolve()
        if not candidate.is_file():
            return ""
        candidate.relative_to(Path(workspace).resolve())
    except (OSError, ValueError):
        return ""
    return build_instruction(argument)


#: Why the live console is off, when it is. Empty when it is on.
_LIVE_CONSOLE_OFF_REASON = ""

#: The live console for this REPL, or None where the terminal cannot host one
#: (a pipe, a CI runner, a Windows console with no screen buffer). Global for
#: the same reason `_REQUEST_RUNNER` is: one terminal, one owner of it, and the
#: turn routes that need it are scattered far from where it is built.
_LIVE_CONSOLE: Any = None


def active_live_console() -> Any:
    """The live console, or None when this terminal cannot host one.

    Every caller must handle None. The turn has to run identically on a piped
    stdin, and a display is never a reason for work not to happen.
    """
    return _LIVE_CONSOLE


def _midturn_command(text: str, workspace: Path, console: Console) -> None:
    """Run one read-only slash command WITHOUT it reaching the model.

    The side dispatcher, and the reason it is worth having: every keystroke
    used to go to the same queue and land in the message array, so asking "how
    full is my context?" cost context to ask - and the answer arrived a round
    later, phrased by a 7B that had to be told the number first.

    Now it is local Python printing straight to the screen. Zero tokens, no
    round, and the answer is the runtime's own rather than the model's account
    of it.
    """
    head = text.split()[0].lower()
    if head == "/context":
        _handle_context(text, workspace, console)
    elif head == "/queue":
        _handle_queue(text, console)
    else:
        _print_help(console)


def _handle_queue(text: str, console: Console) -> None:
    """`/queue add <task>`, `/queue`, `/queue clear`.

    The task queue is the half of the dual-queue split that does NOT interrupt.
    Plain text typed mid-turn is a correction and is worthless if it arrives
    late; a task is a new job and is actively harmful if it arrives early,
    because it lands as an interruption and the model abandons what it was
    doing. Same keyboard, two intentions, and one queue could only ever serve
    one of them at the right moment.
    """
    live = active_live_console()
    if live is None:
        console.print("[yellow]The task queue needs an interactive terminal.[/yellow]")
        return
    tasks = live.tasks
    parts = text.split(None, 2)
    verb = parts[1].lower() if len(parts) > 1 else "list"

    if verb == "add":
        task = parts[2].strip() if len(parts) > 2 else ""
        if not task:
            console.print("[yellow]Give it something to run: /queue add <task>[/yellow]")
            return
        if tasks.push(task):
            console.print(
                f"[dim]queued - starts when this turn finishes ({len(tasks)} waiting)[/dim]"
            )
        return
    if verb == "clear":
        console.print(f"[dim]Dropped {tasks.clear()} queued task(s).[/dim]")
        return

    waiting = tasks.peek_all()
    if not waiting:
        console.print("[dim]Nothing queued. `/queue add <task>` lines one up.[/dim]")
        return
    console.print(f"[bold]{len(waiting)} task(s) waiting[/bold]")
    for index, task in enumerate(waiting, 1):
        console.print(f"  [dim]{index}.[/dim] {task}")


def _announce_live_console(console: Console) -> None:
    """Say, at startup, whether the live console is on - and what it gives you.

    Everything the console upgrade changed happens DURING a turn: the pinned
    input line, the telemetry row, the local answer to a slash command. At an
    idle prompt the screen is deliberately identical to what it was before, so
    "is the new interface actually running?" had no answer short of starting a
    turn and watching. One line at startup is that answer.
    """
    live = active_live_console()
    if live is None:
        reason = _LIVE_CONSOLE_OFF_REASON or "this terminal cannot host it"
        console.print(
            f"[dim]Live console off ({reason}) - turns render as a plain log.[/dim]"
        )
        return
    console.print(
        "[dim]Live console on - type while the agent works, "
        "`/context` answers without costing tokens, "
        "`/queue add <task>` runs after this turn.[/dim]"
    )


def _next_queued_task() -> str:
    """The next task waiting, or "" - consumed, so it runs exactly once."""
    live = active_live_console()
    if live is None:
        return ""
    with contextlib.suppress(Exception):
        return live.tasks.pop()
    return ""


def _terminal_cannot_host_a_prompt(console: Console) -> str:
    """Why a live prompt cannot run here, or "" when it can.

    NOT `sys.stdin.isatty()`, which is what this used to ask and what turned the
    live console off for everyone launching SHAMSU the supported way.

    On Windows prompt_toolkit does not read `sys.stdin` at all - it reads the
    console input buffer through the Win32 API. So a launcher that hands python
    a redirected stdin leaves `isatty()` False in a process where the
    interactive prompt works perfectly, and SHAMSU's own `shamsu.ps1` does
    exactly that: it evaluates `@($input)`, which engages PowerShell's pipeline
    machinery and gives the native command a redirected stdin. The observed
    signature is stdin NOT a terminal while stdout IS one - rich painted full
    box-drawing panels at true console width in the same process that reported
    "stdin is not a terminal".

    So ask the two questions that actually matter, of the two libraries that
    have to do the work: can rich paint here, and can prompt_toolkit attach.
    """
    if not console.is_terminal:
        return "output is not a terminal"
    try:
        from prompt_toolkit.input.defaults import create_input

        stdin_input = create_input()
    except Exception as exc:  # noqa: BLE001
        return f"prompt_toolkit cannot attach to this terminal ({type(exc).__name__})"
    if getattr(stdin_input, "closed", False):
        return "the terminal input is closed"
    # A pipe input is prompt_toolkit's own answer for "there is no console
    # here" - it builds one when it cannot find a real terminal to read.
    if "pipe" in type(stdin_input).__name__.lower():
        return "stdin is a pipe, not a terminal"
    return ""


def _build_live_console(
    workspace: Path, console: Console, history: Any = None
) -> Any:
    """Build the live console, or return None where one cannot run.

    Records WHY on `_LIVE_CONSOLE_OFF_REASON` when it returns None, because
    "the new interface is not showing up" and "this terminal cannot host it"
    look identical from the outside. See `_announce_live_console`.
    """
    from shamsu.agents.simple_feedback import FeedbackQueue, TaskQueue
    from shamsu.cli.live_console import LiveConsole

    global _LIVE_CONSOLE_OFF_REASON
    _LIVE_CONSOLE_OFF_REASON = ""

    if os.environ.get("SHAMSU_LIVE_FEEDBACK", "").strip() == "0":
        _LIVE_CONSOLE_OFF_REASON = "SHAMSU_LIVE_FEEDBACK=0"
        return None
    if os.environ.get("SHAMSU_LIVE_FEEDBACK", "").strip() != "1":
        blocked = _terminal_cannot_host_a_prompt(console)
        if blocked:
            _LIVE_CONSOLE_OFF_REASON = blocked
            return None

    def notify(message: str) -> None:
        console.print(f"[dim]{message}[/dim]")

    live = LiveConsole(
        session_factory=lambda toolbar: _make_prompt_session(
            workspace, toolbar, history
        ),
        feedback=FeedbackQueue(),
        tasks=TaskQueue(),
        on_command=lambda text: _midturn_command(text, workspace, console),
        notify=notify,
        prompt_is_active=prompt_is_active,
        on_interrupt=_interrupt_current_request,
    )
    # Hand the terminal over the moment an approval wants it, rather than at
    # the next poll. Two prompt_toolkit applications on one console is the
    # run_in_executor+stdin trap that used to hang turns on Windows.
    on_prompt_open(live.stand_down)
    on_prompt_close(live.resume)
    live.history = history
    return live


def _dispatch_turn(
    dispatch_input: str,
    workspace: Path,
    console: Console,
    web_tool: Any,
    browser_tool: Any,
    *,
    previous_user_prompt: str,
    session_logger: Any,
    user_input: str,
) -> bool:
    """Run one turn, with the live console where the terminal can host one.

    Two displays, one turn. `console.status` is a rich `Live` and it cannot
    coexist with a pinned prompt - both want the last row of the terminal - so
    the choice is made once, here, and the whole turn runs under one of them.
    The fallback is not a degraded mode: it is exactly what every turn did
    before this, which is what a piped stdin and a CI runner still need.
    """
    live = active_live_console()

    def turn(thinking: Any) -> Any:
        return _handle_request(
            dispatch_input,
            workspace,
            console,
            web_tool,
            browser_tool,
            previous_user_prompt=previous_user_prompt,
            session_logger=session_logger,
            thinking_status=thinking,
        )

    if live is None:
        with console.status(
            _thinking_status_for_input(user_input), spinner="dots"
        ) as thinking:
            return _run_request(turn(thinking))

    if active_frame() is not None:
        return _frame_turn(turn, live, user_input)

    from prompt_toolkit.patch_stdout import patch_stdout

    thinking = live.status()
    live.telemetry.reset()
    live.telemetry.active = True
    live.telemetry.started = time.monotonic()
    thinking.update(_thinking_status_for_input(user_input))
    try:
        # `patch_stdout` is what lifts the agent's output ABOVE the prompt.
        # Rich resolves `sys.stdout` at write time, so the console picks up the
        # patched stream without being rebuilt.
        with patch_stdout(raw=True):
            return _run_request(_with_live_input(turn(thinking), live))
    finally:
        live.telemetry.active = False


#: The framed TUI while the mode is on, else None. Session-scoped: the first
#: version built one per turn and tore it down at the end, so it flashed up and
#: dropped back to the ordinary prompt after every turn, with an empty pane
#: each time because it was a NEW pane. A frame is a mode, not a decoration on
#: one turn.
_FRAME: Any = None

#: The console's real destination, kept so the frame can put it back.
_FRAME_CONSOLE_STATE: tuple[Any, int] | None = None

#: Detaches the frame from the process-wide turn-stream observer list.
_FRAME_OBSERVER: Any = None


def active_frame() -> Any:
    """The framed TUI, or None. Every caller must handle None."""
    frame = _FRAME
    if frame is not None and not frame.running:
        return None
    return frame


def _handle_tui(
    user_input: str, console: Console, workspace: Path | None = None
) -> None:
    """`/tui` toggles the framed layout; `/tui on` and `/tui off` are explicit.

    Takes effect immediately, because the frame is where the session lives -
    arming it for "the next turn" was the bug that made it flash.
    """
    argument = ""
    parts = user_input.split()
    if len(parts) > 1:
        argument = parts[1].lower()

    wanted = argument == "on" if argument in {"on", "off"} else active_frame() is None
    if wanted:
        _start_frame(console, workspace)
    else:
        _stop_frame(console)


def _start_frame(console: Console, workspace: Path | None = None) -> bool:
    """Bring the frame up and point the session's output into it."""
    global _FRAME, _FRAME_CONSOLE_STATE
    from shamsu.cli.tui import FrameHost, PaneWriter, TuiApp
    from shamsu.runtime.turn_stream import TurnStream

    live_workspace = workspace if workspace is not None else Path.cwd()

    if active_frame() is not None:
        return True
    live = active_live_console()
    if live is None:
        console.print(
            "[yellow]The framed TUI needs an interactive terminal - "
            f"{_LIVE_CONSOLE_OFF_REASON or 'this one cannot host it'}.[/yellow]"
        )
        return False

    app = TuiApp(
        telemetry=live.telemetry,
        on_submit=lambda text: _FRAME.submit(text) if _FRAME is not None else None,
        history=getattr(live, "history", None),
        # The same completer the idle prompt uses. It was simply not passed:
        # the frame's box had no completions and no history suggestions, which
        # made it a downgrade from the prompt it replaced.
        completer=SlashCommandCompleter(live_workspace),
        on_interrupt=_interrupt_current_request,
        on_exit=lambda: _stop_frame(console),
        workspace=live_workspace,
    )
    frame = FrameHost(app)
    frame.on_route = live.route
    if not frame.start():
        console.print("[yellow]The framed TUI could not start; staying on the stream.[/yellow]")
        return False

    _FRAME = frame
    live.set_frame(app)
    live._loop = frame.loop
    # Watch EVERY stream in this process, not just the ones the REPL builds.
    # The web portal runs in here too and makes its own; without this a prompt
    # sent from the browser ran to completion with the terminal showing
    # nothing at all.
    global _FRAME_OBSERVER
    _FRAME_OBSERVER = TurnStream.add_observer(app.absorb_for_display)
    # Everything the SESSION prints now goes into the pane - not just a turn's
    # output. That is what makes the scrollback the conversation.
    _FRAME_CONSOLE_STATE = (console.file, console.width)
    console.file = PaneWriter(app.pane, app.invalidate)
    # The frame owns the width from here: rich pads to the console width, and
    # the pane then adds a gutter, so the console gets the pane's width MINUS
    # that gutter. Handed over rather than set once, because a terminal resize
    # moves it and a stale width wraps every line of every answer.
    app.adopt_console(console)
    app.echo("SHAMSU - framed mode. PgUp/PgDn or the wheel scrolls this pane,")
    app.echo("F2 toggles mouse capture, Ctrl+D or /tui off returns to the stream.")
    app.echo("F4 starts Whisper voice input; F5 submits it; F6 skips a spoken reply.")
    app.echo("Replies speak back in this CLI. Set SHAMSU_VOICE_OUTPUT=off to mute.")
    app.echo("")
    return True


def _stop_frame(console: Console) -> None:
    """Take the frame down and give the console its real destination back."""
    global _FRAME, _FRAME_CONSOLE_STATE, _FRAME_OBSERVER
    frame, _FRAME = _FRAME, None
    if _FRAME_OBSERVER is not None:
        with contextlib.suppress(Exception):
            _FRAME_OBSERVER()
        _FRAME_OBSERVER = None
    if _FRAME_CONSOLE_STATE is not None:
        console.file, console.width = _FRAME_CONSOLE_STATE
        _FRAME_CONSOLE_STATE = None
    live = active_live_console()
    if live is not None:
        live.set_frame(None)
        live._loop = None
    if frame is not None:
        with contextlib.suppress(Exception):
            frame.stop()
        console.print("[dim]Framed TUI closed - back to the scrolling log.[/dim]")


def _frame_turn(turn: Callable[[Any], Any], live: Any, user_input: str) -> bool:
    """Run one turn inside the frame that is already up.

    The frame is NOT created or destroyed here. It belongs to the session, and
    the console is already pointing into its pane, so this only has to mark the
    turn active - which is what tells the input box that a typed line is now a
    steer rather than the next prompt.
    """
    frame = active_frame()
    thinking = live.status()
    live.telemetry.reset()
    live.telemetry.active = True
    live.telemetry.started = time.monotonic()
    thinking.update(_thinking_status_for_input(user_input))
    frame.turn_active = True
    try:
        return _run_request(turn(thinking))
    finally:
        frame.turn_active = False
        live.telemetry.active = False
        frame.app.invalidate()


def _interrupt_current_request() -> None:
    """Ctrl+C inside the frame cancels the turn, exactly as it does outside."""
    runner = _REQUEST_RUNNER
    if runner is None:
        return
    with contextlib.suppress(Exception):
        runner.interrupt()


async def _with_live_input(turn: Any, live: Any) -> Any:
    """Run the turn with the input line up alongside it.

    The prompt is a task on the same event loop the turn runs on - not a
    thread. That is the whole difference from the raw `msvcrt` reader this
    replaces: one owner of the console, cancelled cleanly when the turn ends,
    and no second stdin reader to race the approval prompt.
    """
    reader = asyncio.ensure_future(live.input_loop())
    try:
        return await turn
    finally:
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await reader


async def _run_simple_chat(
    user_input: str,
    workspace: Path,
    console: Console,
    session_logger: SessionLogger | None = None,
    thinking_status: Any = None,
) -> None:
    """Every request comes here: one conversation, a few tools, no routing."""
    async with _one_job(workspace, console, session_logger):
        await _simple_chat_turn(
            user_input, workspace, console, session_logger, thinking_status
        )


def _one_job(workspace: Path, console: Console, session_logger: SessionLogger | None) -> Any:
    """Wait for whatever the web page, Telegram or another terminal is running."""

    def say(text: str) -> None:
        hint = " Press Ctrl+C to cancel." if text.startswith("Waiting") else ""
        console.print(f"[yellow]{text}[/yellow][dim]{hint}[/dim]")

    session_id = str(getattr(session_logger, "session_id", "") or "")
    return job_slot("cli", workspace, session_id, say)


async def _simple_chat_turn(
    user_input: str,
    workspace: Path,
    console: Console,
    session_logger: SessionLogger | None,
    thinking_status: Any,
) -> None:
    """Nothing runs before the model sees the message. It answers, and reaches
    for a tool when it needs one."""
    from rich.markdown import Markdown

    from shamsu.agents.chat_loop import _default_ollama_client
    from shamsu.agents.simple_chat import SimpleChatLoop, build_simple_tools
    from shamsu.llm.manager import OLLAMA_BASE_URL
    from shamsu.runtime.timeouts import TimeoutConfig

    user_input = _simple_build_seed(user_input, workspace) or user_input
    action_ledger = get_current_run()
    timeouts = TimeoutConfig()
    tools = build_simple_tools(
        workspace,
        # Tools run on a worker thread; the approval prompt must not. See
        # `make_approval_func`.
        main_loop=asyncio.get_running_loop(),
        # Published to the shared store as well as asked here, so the same
        # question reaches the browser and the phone - and so an answer given
        # there ends this prompt instead of leaving the turn waiting on a
        # keystroke nobody owes any more.
        console_approval=_shared_console_approval(
            workspace, session_logger, console
        ),
        session_logger=session_logger,
        action_ledger=action_ledger,
    )
    from shamsu.agents.simple_feedback import FeedbackQueue
    from shamsu.cli.turn_render import CliTurnRenderer
    from shamsu.runtime.turn_stream import TurnStream

    # The queue the live console pushes into, so a steer typed at the pinned
    # prompt reaches THIS loop. A private queue here would be a prompt that
    # accepts input and quietly drops it, which is worse than no prompt.
    live = active_live_console()
    frame = active_frame()
    feedback = live.feedback if live is not None else FeedbackQueue()
    session_id = str(getattr(session_logger, "session_id", "") or "")
    stream = TurnStream(workspace, session_id, persist=bool(session_id))
    # The CLI is the reference surface, so it renders off the same stream the
    # phone and the browser read - not off private callbacks nobody else can
    # see. That is what makes "every line reaches every surface" testable:
    # `tests/test_turn_stream_parity.py` compares the two lists.
    #
    # Same lines, same order, same dim styling as the two lambdas this
    # replaces. A model call is still silent for as long as it runs, and at the
    # 600s timeout that is ten minutes that look exactly like a hang - so the
    # status still ticks the spinner's own text rather than costing a line.
    stream.add_renderer(
        CliTurnRenderer(
            console,
            status_updater=_status_updater(thinking_status),
            verbosity=saved_verbosity(),
        )
    )
    # The toolbar reads the SAME events, registered right here beside the
    # renderer rather than fed from the status callback. The callback carries
    # only the composed text; `data` carries the numbers - rounds, context,
    # which file a write landed on - and those are the whole point of the
    # telemetry row.
    if live is not None:
        stream.add_renderer(live.absorb)
    # A turn begun in the web portal or on Telegram is still this session's
    # work, and the terminal is where someone is watching it - so its prompt is
    # echoed here too, in that surface's own colour.
    if frame is not None:
        stream.add_renderer(frame.app.absorb_for_display)
    loop = SimpleChatLoop(
        workspace,
        client=_default_ollama_client(OLLAMA_BASE_URL, timeouts),
        # Anything typed while the turn runs reaches the model at the next
        # round. A 24-round turn was previously watch-only.
        feedback=feedback,
        tools=tools,
        session_logger=session_logger,
        action_ledger=action_ledger,
        emit=stream.publish,
        source="cli",
    )
    result = await loop.run(user_input)
    body = result.final.strip() or "No response returned."
    # The answer is the thing you scroll back to find, and in a pane of forty
    # action rows it was indistinguishable from them.
    frame = active_frame()
    if frame is not None:
        with frame.app.answering():
            console.print(Markdown(body))
        frame.app.speak_reply(body)
    else:
        console.print(Markdown(body))
    _log_assistant_message(session_logger, body, workflow_id="simple-chat")


async def _simple_pending_run(
    instruction: str,
    workspace: Path,
    console: Console,
    session_logger: SessionLogger | None,
) -> None:
    """Send a stored pending action - `proceed`, a bare "yes", a resumed plan,
    a pending PRD plan - to the same chat loop as a typed message."""
    text = (instruction or "").strip()
    if not text:
        console.print("[yellow]There is nothing pending to continue.[/yellow]")
        return
    await _run_simple_chat(text, workspace, console, session_logger)


def _pending_plan_instruction(pending_action: dict[str, Any], *, skip: int = 0) -> str:
    """The stored plan, as the one instruction that restarts it."""
    task = str(
        pending_action.get("created_from_prompt") or pending_action.get("task") or ""
    ).strip()
    steps = [str(step).strip() for step in (pending_action.get("steps") or []) if str(step).strip()]
    steps = steps[skip:]
    if not steps:
        return task
    listed = chr(10).join(f"{index}. {step}" for index, step in enumerate(steps, 1))
    lead = task or "Continue the plan we agreed."
    return (
        f"{lead}\n\nWork through these steps in order, one at a time. After each "
        f"one, check it works and say what you finished:\n{listed}"
    )


def _point_counters_at(session_id: str) -> None:
    """Best-effort: a decorative counter must never break a session switch."""
    try:
        from shamsu.agents.simple_chat import set_active_session

        set_active_session(session_id)
    except Exception:
        pass


def _resumed_context_estimate(workspace: Path) -> str:
    """What this conversation weighs, measured from the transcript on disk.

    A resumed thread has a real answer to "how full is my context?" before it
    has made a single call, because the messages that will be sent already
    exist. Reporting "no model calls yet" was true about the PROCESS and
    useless about the thread.

    Deliberately NOT rendered as a percentage of the window. The archive is
    routinely larger than the window and that is normal - `select_for_budget`
    carries the most recent messages that fit and elides the rest - so a
    "505% full" gauge would be alarming and wrong. What is worth saying is the
    ratio: a thread several times the window is one where most of every prompt
    is spent re-sending history, which is the condition elision fires under.
    """
    from shamsu.agents.simple_chat import active_session_id, max_ctx

    # The same pointer the counters follow, so the estimate and the measurement
    # can never be about different conversations.
    session_id = active_session_id()
    if not session_id:
        return "[dim]No conversation open.[/dim]"
    path = Path(workspace) / ".shamsu" / "sessions" / session_id / "messages.jsonl"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return "[dim]No model calls yet, and no transcript to estimate from.[/dim]"
    messages = [line for line in text.splitlines() if line.strip()]
    if not messages:
        return "[dim]No model calls yet in this conversation.[/dim]"
    try:
        from shamsu.context.budget import count_tokens

        tokens = count_tokens("\n".join(messages))
    except Exception:
        # ~4 chars per token, the same fallback the budget module uses.
        tokens = sum(len(line) for line in messages) // 4
    window = max_ctx()
    lines = [
        "[dim]No model calls yet in this process - estimated from the "
        "transcript rather than measured:[/dim]",
        "",
        f"  thread on disk : {len(messages):,} messages, ~{tokens:,} tokens",
        f"  window         : {window:,} tokens",
    ]
    if window and tokens > window:
        over = tokens / window
        colour = "red" if over >= 3 else "yellow"
        lines += [
            "",
            f"  [{colour}]This thread is {over:.1f}x the window.[/{colour}] Only the most "
            "recent messages that fit",
            "  are sent; the rest are elided every call. A thread several times the",
            "  window spends most of each prompt re-sending history.",
            "  [dim]`/new` starts a fresh one and keeps the project memory.[/dim]",
        ]
    else:
        lines += ["", "  [green]The whole thread fits in the window.[/green]"]
    lines += [
        "",
        "[dim]Real numbers replace these after the first model call - only "
        "Ollama can measure a prompt.[/dim]",
    ]
    return "\n".join(lines)


def _status_updater(thinking_status: Any) -> Any:
    """A callback that REPLACES the live status line, or None if there is none."""
    if thinking_status is None or not hasattr(thinking_status, "update"):
        return None

    def update(message: str) -> None:
        # Never paint while a prompt is waiting on the user. Rich renders a
        # status update even when the Live is stopped, so a heartbeat tick
        # lands straight on top of the approval question and whatever has been
        # typed so far.
        if prompt_is_active():
            return
        with contextlib.suppress(Exception):
            # Passed through as-is. The renderer composes its own markup now -
            # the context meter goes yellow at 60% and red at 80% - and
            # wrapping the whole line in `[dim]` again would mute exactly the
            # warning it is there to give.
            thinking_status.update(message)

    return update


def _shared_console_approval(
    workspace: Path, session_logger: Any, console: Console
) -> Any:
    """Ask wherever the human actually IS, and close the store row either way.

    Three surfaces can answer one question - this terminal, the browser, the
    phone - and the row in the control store is what they race over. Two rules
    follow from that, and both were broken:

    **The row must close on every exit.** `resolve_approval` used to be
    reachable only down the happy path, so the fallback prompt and a Ctrl+C
    both left the row at `decision = ''` for ever. Live 2026-08-24: 131 of 176
    rows in one install were orphans. Fifteen minutes later each fell off the
    pending list unstamped, and the watcher announced it as somebody's answer -
    `Approval resolved on another surface.` in a terminal whose user had
    touched nothing. The resolve is in a `finally` now, and it catches
    `BaseException`, because `CancelledError` is the exit that was leaking.

    **The frame must not be torn down to ask.** Handing the raw terminal to a
    second prompt_toolkit application ejects the user from the TUI into the
    plain CLI mid-turn, and writes the question into the pane it just took
    away. Inside a frame the card is drawn in the pane and answered by a key
    the frame already owns - no handover, no second application.
    """

    def ask(request: Any) -> bool:
        from shamsu.control.store import ALLOW, DENY, ControlStore

        try:
            from shamsu.control.console import forget_raised_here, mark_raised_here

            store = ControlStore()
            approval_id = store.raise_approval(
                workspace=workspace,
                session_id=str(getattr(session_logger, "session_id", "") or ""),
                action_type=str(getattr(request, "action_type", "") or ""),
                description=str(getattr(request, "description", "") or ""),
                risk_level=str(getattr(request, "risk_level", "") or ""),
                preview=str(getattr(request, "preview", "") or ""),
            )
            # Before anything is drawn: the watcher polls the store on its own
            # thread and would otherwise announce this question as if another
            # process had asked it.
            mark_raised_here(approval_id)
        except Exception:  # noqa: BLE001 - no shared store, no shared answer
            return bool(ask_approval(request, console=console))

        decision = DENY
        try:
            decision = _ask_approval_somewhere(store, approval_id, request, console)
            return decision == ALLOW
        finally:
            # Closes here or nowhere. Whatever happened above - answered, fell
            # back to the local menu, raised, or was cancelled out from under
            # us - the store must not keep holding a question with nobody left
            # waiting on it. A losing write is a no-op, so this cannot
            # overwrite an answer that came from the phone.
            with contextlib.suppress(Exception):
                store.resolve_approval(approval_id, decision, "cli")
            with contextlib.suppress(Exception):
                forget_raised_here(approval_id)

    return ask


def _ask_approval_somewhere(
    store: Any, approval_id: str, request: Any, console: Console
) -> str:
    """Put one question in front of the user, on whichever surface they have.

    Returns the decision that actually won, which may have come from the web
    or Telegram rather than from here.
    """
    from shamsu.control.console import (
        ask_here_or_anywhere,
        render_request,
        run_coroutine_blocking,
    )
    from shamsu.control.store import ALLOW, DENY
    from shamsu.safety.approval import (
        _pause_console_live,
        _resume_console_live,
        reading_input,
    )

    record = store.approval(approval_id)
    frame = active_frame()

    if frame is not None:
        app = frame.app
        app.open_approval(record)
        try:
            # No `reading_input()` on this path, and that is the whole point:
            # it is what fires `LiveConsole.stand_down`, which suspends the
            # frame and drops the user into the bare terminal. Nothing needs
            # to stand down when the asker is the frame itself.
            return run_coroutine_blocking(
                lambda: ask_here_or_anywhere(
                    store,
                    approval_id,
                    console,
                    read_line=lambda: asyncio.to_thread(app.await_approval),
                )
            )
        except Exception:  # noqa: BLE001 - never turn a question into a crash
            return DENY
        finally:
            # Also wakes the reader thread when a remote surface won the race.
            with contextlib.suppress(Exception):
                app.close_approval()

    render_request(record, console)
    # Stop the live spinner before reading: it repaints over the question and
    # over what is being typed. The return value is KEPT - dropping it left
    # the status stopped for the rest of the turn, which is the "is it stuck?"
    # the pause exists to prevent, moved later.
    paused = _pause_console_live(console)
    try:
        # `run_coroutine_blocking`, not `asyncio.run`: this runs on whichever
        # thread the tool did, and `asyncio.run` from a thread a loop already
        # owns raises without awaiting the coroutine it was handed.
        with reading_input():
            return run_coroutine_blocking(
                lambda: ask_here_or_anywhere(
                    store, approval_id, console, on_interrupt=_interrupt_current_request
                )
            )
    except Exception:  # noqa: BLE001 - never turn a question into a crash
        # The question is already on screen; asking it again would draw a
        # second panel for the same action.
        return ALLOW if ask_approval(request, console=console, render=False) else DENY
    finally:
        _resume_console_live(paused)


_APPROVAL_WATCHER: Any = None


def _approval_watcher(console: Console) -> Any:
    """One watcher per REPL, started the first time anything needs it.

    It exists so a question raised by a run in ANOTHER process - the web
    portal, the Telegram bot - still reaches the terminal you happen to be
    sitting in front of. Without it, "answer from anywhere" quietly excluded
    the place you were already looking.
    """
    global _APPROVAL_WATCHER
    if _APPROVAL_WATCHER is None:
        from shamsu.control.console import ApprovalWatcher
        from shamsu.control.store import ControlStore

        _APPROVAL_WATCHER = ApprovalWatcher(ControlStore(), console)
        _APPROVAL_WATCHER.start()
    return _APPROVAL_WATCHER


def _handle_approval_command(user_input: str, console: Console) -> None:
    parts = (user_input or "").split()
    approved = parts[0].lower() == "approve"
    approval_id = parts[1] if len(parts) > 1 else ""
    ok, message = _approval_watcher(console).resolve(approved, approval_id)
    console.print(f"[{'green' if ok else 'yellow'}]{message}[/]")


async def _handle_request(
    user_input: str,
    workspace: Path,
    console: Console,
    web_tool: WebTool,
    browser_tool: BrowserTool,
    previous_user_prompt: str = "",
    session_logger: SessionLogger | None = None,
    thinking_status: Any = None,
) -> None:
    await _run_simple_chat(
        user_input, workspace, console, session_logger, thinking_status=thinking_status
    )


async def _route_prompt(user_input: str, llm: LLMManager) -> RoutingDecision:
    forced = _forced_decision(user_input)
    if forced is not None:
        return forced
    try:
        decision = await llm.route(user_input, "Indexed workspace selected in SHAMSU CLI.")
        if (
            decision.intent in {"qa", "explain"}
            and decision.confidence < 0.6
            and (
                _looks_like_command_like_prompt(user_input)
                or _looks_like_trouble_report(user_input)
            )
        ):
            return _keyword_decision(user_input)
        return decision
    except Exception:
        return _keyword_decision(user_input)


def _forced_decision(user_input: str) -> RoutingDecision | None:
    lowered = user_input.lower()
    command_to_intent = {
        "edit ": "code_edit",
        "fix ": "bug_fix",
        "test-gen ": "test_gen",
        "audit ": "audit",
        "docs ": "doc_gen",
    }
    for prefix, intent in command_to_intent.items():
        if lowered.startswith(prefix):
            return RoutingDecision(
                intent=intent,
                complexity="single",
                steps=[{"id": 1, "specialist": intent, "task": user_input[len(prefix) :]}],
                needs_tools=["search"],
                confidence=1.0,
            )
    return None


def _keyword_decision(user_input: str) -> RoutingDecision:
    text = user_input.lower()
    intent = "qa"
    if _looks_like_django_generation_request(user_input):
        intent = "generate"
    elif _looks_like_prd_plan_request(user_input):
        intent = "generate"
    elif _looks_like_trouble_report(user_input) or any(
        word in text for word in ("traceback", "exception", "error:", "failing", "fix ", "repair")
    ):
        intent = "bug_fix"
    elif any(
        word in text
        for word in ("write tests", "generate tests", "test for", "pytest", "run tests", "test ")
    ):
        intent = "test_gen"
    elif any(word in text for word in ("audit", "review", "security issue")):
        intent = "audit"
    elif any(word in text for word in ("readme", "documentation", "docs")):
        intent = "doc_gen"
    elif _looks_like_code_edit_request(user_input):
        intent = "code_edit"
    return RoutingDecision(
        intent=intent,
        complexity="single",
        steps=[{"id": 1, "specialist": intent, "task": user_input}],
        needs_tools=["search"],
        confidence=0.35,
    )


def _explicitly_read_only(user_input: str) -> bool:
    # Canonical definition lives in shamsu/safety/read_only.py. The local copy
    # this replaced missed "do not modify any OTHER files" (it required a
    # literal "any files"), so run 3 of the dogfood never registered a
    # constraint at all.
    return read_only.applies(user_input)


# A request to PLAN, not to build. "plan the implementation", "make a step by
# step plan", "outline the approach" - the user wants the plan first, and must
# not be dropped into a full build because "implementation" happens to contain
# "implement". Distinct from `proceed`/`run the plan`, which execute one.
_PLAN_INTENT_RE = re.compile(
    r"\b(?:make|write|draft|create|give\s+me|outline|sketch|propose)\s+"
    r"(?:a\s+|an\s+|the\s+)?(?:step[\s-]?by[\s-]?step\s+)?"
    r"(?:(?:implementation|development|devolopment)\s+)?plan\b"
    r"|\bplan\s+(?:out\s+)?(?:the\s+|a\s+|how\s+)"
    r"|\boutline\s+(?:the\s+)?(?:steps|approach|plan)\b"
    r"|^\s*plan\b(?!\s*(?:mode|is|was))",
    re.IGNORECASE,
)


def _looks_like_plan_intent(user_input: str) -> bool:
    """True when the user is asking for a PLAN, not asking to build now."""
    return bool(_PLAN_INTENT_RE.search(user_input or ""))


def _looks_like_prd_plan_request(user_input: str) -> bool:
    text = user_input.lower()
    has_prd = bool(_extract_prd_path_from_prompt(user_input)) or "prd" in text
    if not has_prd:
        return False
    return _looks_like_plan_intent(user_input) or any(
        phrase in text for phrase in ("plan project", "project plan", "plan-prd")
    )


_PRD_SCHEMA_BUILD_RE = re.compile(
    r"\b(?:build|implement|create|write|generate|configure|setup|set\s+up|make)\b",
    re.IGNORECASE,
)
_PRD_SCHEMA_TARGET_RE = re.compile(
    r"\b(?:schema|ddl|database|db|postgres|postgresql|model|models|migration|migrations)\b",
    re.IGNORECASE,
)


def _looks_like_prd_schema_build_request(user_input: str) -> bool:
    """Use the PRD as source material to implement database/schema files."""
    text = user_input.lower()
    has_prd = bool(_extract_prd_path_from_prompt(user_input)) or "prd" in text
    if not has_prd or _looks_like_plan_intent(user_input):
        return False
    return bool(_PRD_SCHEMA_BUILD_RE.search(user_input) and _PRD_SCHEMA_TARGET_RE.search(text))


def _looks_like_django_generation_request(user_input: str) -> bool:
    text = user_input.lower()
    return any(
        phrase in text for phrase in ("generate django", "generate project", "build django")
    ) and bool(_extract_prd_path_from_prompt(user_input))


# -- Git request routing override -------------------------------------------
# Git/repo requests must be classified BEFORE web-search, QA, and code-edit
# routing. Otherwise phrasing like "commit the current changes" trips the
# web-search keyword ("current "), "can you stage the files?" falls into
# low-confidence QA, and "what are the unstaged changes" trips the code-edit
# heuristic ("change"). These deterministic helpers give a Git prompt a hard
# override so it always reaches the Git tools instead.

def _extract_prd_path_from_prompt(user_input: str) -> str:
    return extract_document_reference(user_input)


def _looks_like_code_edit_request(user_input: str) -> bool:
    text = user_input.lower().strip()
    if any(word in text for word in ("change", "edit", "update")):
        return True
    if text.startswith("remove "):
        return True
    if text.startswith("add "):
        code_targets = (
            "function",
            "class",
            "test",
            "endpoint",
            "route",
            "model",
            "view",
            "serializer",
            "field",
            "button",
            "banner",
            "readme",
            "docstring",
            "logging",
            "validation",
        )
        return any(target in text for target in code_targets)
    return False


def _find_workspace_prd_files(workspace: Path) -> list[Path]:
    candidates: list[Path] = []
    for path in walk_workspace_files(workspace):
        if not (is_prd_filename(path.name) or path.name.lower() == "requirements.md"):
            continue
        try:
            candidates.append(path.relative_to(workspace))
        except ValueError:
            continue
    return sorted(candidates)


_PRD_BUILD_VERBS = ("build", "finish", "implement", "generate", "make", "create", "develop")
_PRD_BUILD_NOUNS = (
    "product",
    "app",
    "application",
    "game",
    "project",
    "website",
    "site",
    "it",
    "this",
    "prd",
)
# Matched on WORD boundaries, not as substrings. The plain `noun in text` this
# replaced meant the "it" entry matched inside with/quit/write/site/edit - so
# the noun half of the build test was satisfied by almost any English sentence,
# leaving `_resolve_build_prd` as the only thing standing between an ordinary
# prompt and a full product build.
_PRD_BUILD_NOUN_RE = re.compile(r"\b(?:" + "|".join(_PRD_BUILD_NOUNS) + r")s?\b", re.IGNORECASE)

# Terse imperative "just do it" style commands. These carry no task detail of
# their own, so they must be routed to something that can actually act (the
# PRD build when a PRD is present, otherwise the tool-having agent loop) - never
# the tool-less QA brain, which would hallucinate "I cannot access files".
_VAGUE_ACTION_WORDS = {"go", "start", "build", "continue", "proceed", "run", "do"}
_VAGUE_ACTION_PHRASES = (
    "do the task",
    "do this task",
    "do that task",
    "do the tasks",
    "do that",
    "do it",
    "do this",
    "do them",
    "get it done",
    "get this done",
    "keep going",
    "go ahead",
    "carry on",
    "finish it",
    "finish the task",
    "finish this",
    "complete it",
    "complete the task",
    "start building",
    "start the build",
    "make it happen",
    "just do it",
    "make it",
    "build it",
    "run it",
)


def _looks_like_vague_action_request(user_input: str) -> bool:
    text = re.sub(r"[^\w\s]", "", user_input.lower()).strip()
    words = text.split()
    if not words or len(words) > 6:
        return False
    if text in _VAGUE_ACTION_WORDS:
        return True
    return any(phrase in text for phrase in _VAGUE_ACTION_PHRASES)


# Leading phrasing that marks a genuine question/explanation: keep it on QA.
_QUESTION_PREFIXES = (
    "what",
    "why",
    "how",
    "when",
    "where",
    "who",
    "which",
    "whose",
    "explain",
    "tell me",
    "show me",
    "describe",
    "list ",
    "summarize",
    "is ",
    "are ",
    "was ",
    "were ",
    "does ",
    "do you",
    "did you",
    "should i",
    "can you explain",
    "could you explain",
    "whats",
    "hows",
)


# "It's broken" reports and pasted error/stack-trace logs. These are implicit
# fix requests: the user is showing a problem, not asking a question, so they
# must reach the tool-having agent loop, which can read the files and repair,
# not the tool-less QA brain that returns a troubleshooting checklist.
_TROUBLE_SIGNALS = (
    "not working",
    "cant see",
    "can't see",
    "cannot see",
    "doesnt work",
    "doesn't work",
    "does not work",
    "not showing",
    "nothing happens",
    "nothing shows",
    "still broken",
    "still not",
    "blank page",
    "blank screen",
    "white screen",
    "wont run",
    "won't run",
    "crashes",
    "not rendering",
    "isnt working",
    "isn't working",
    "no game",
    "page is blank",
)
_ERROR_LOG_SIGNALS = (
    "error:",
    "cannot find",
    "is not exported",
    "has no exported member",
    "failed to compile",
    "uncaught",
    "syntaxerror",
    "referenceerror",
    "typeerror",
    "module not found",
    "cannot find module",
    "unexpected token",
    "traceback (most recent",
    "does not exist on type",
    "does not provide an export named",
    "no exported member",
    "stack trace",
    " at ",
    "ts2305",
    "ts2724",
    "ts2339",
    "ts2307",
    "ts(",
    "vite:",
    "[plugin:",
)


def _looks_like_trouble_report(user_input: str) -> bool:
    low = user_input.lower()
    return any(s in low for s in _TROUBLE_SIGNALS) or any(s in low for s in _ERROR_LOG_SIGNALS)


_FILE_WRITE_VERBS = {
    "build",
    "create",
    "write",
    "save",
    "generate",
    "implement",
    "make",
    "add",
    "edit",
    "update",
    "modify",
    "overwrite",
    "fix",
    "repair",
    "change",
}

_FILE_HINT_WORDS = {
    "file",
    "files",
    "script",
    "component",
    "module",
    "readme",
    "gitignore",
    "dockerfile",
    "makefile",
    "procfile",
    "env",
    "npmrc",
    "config",
    "app",
    "game",
    "site",
    "website",
    "tool",
    "page",
    "class",
    "test",
    "tests",
}

_ACTION_QUESTION_RE = re.compile(
    r"^\s*(?:can|could|would)\s+you\s+"
    r"(?:please\s+)?"
    r"(?:build|create|write|save|generate|implement|make|add|edit|update|modify|"
    r"overwrite|fix|repair|change)\b",
    re.IGNORECASE,
)

_FILELIKE_RE = re.compile(
    r"(?:^|\s|['\"`@])(?:[A-Za-z0-9_. -]+[/\\])*[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,12}(?:\s|$|['\"`,.;:])"
)
_SPECIAL_FILELIKE_RE = re.compile(
    r"(?:^|\s|['\"`@])(?:[A-Za-z0-9_. -]+[/\\])*(?:"
    r"Dockerfile(?:\.[A-Za-z0-9_.-]+)?|"
    r"Makefile(?:\.[A-Za-z0-9_.-]+)?|"
    r"Procfile|"
    r"\.env(?:\.[A-Za-z0-9_.-]+)?|"
    r"\.dockerignore|\.gitignore|\.gitattributes|\.npmrc|\.nvmrc|"
    r"\.prettierrc|\.eslintrc|\.babelrc|\.editorconfig"
    r")(?:\s|$|['\"`,.;:])",
    re.IGNORECASE,
)


def _has_filelike_token(user_input: str) -> bool:
    return bool(_FILELIKE_RE.search(user_input) or _SPECIAL_FILELIKE_RE.search(user_input))


def _looks_like_file_write_request(user_input: str) -> bool:
    """Route explicit file-creation/edit prompts to the ReAct tool loop.

    This avoids handing "create hello.py" to the router/specialist stack, where
    a small model may produce prose or an invalid diff instead of using the
    safe write_file tool. Questions still stay on QA.
    """
    raw = user_input.strip().lower()
    if not raw:
        return False
    if raw.endswith("?") and not _ACTION_QUESTION_RE.search(user_input):
        return False
    if any(raw.startswith(prefix) for prefix in _QUESTION_PREFIXES):
        return False
    # "Make a step by step plan for PRD.md" is a plan request, not a file write -
    # but "make" is a write verb and "PRD.md" is file-like, so it matched here
    # and skipped planning entirely. A plan intent is never a raw file write.
    if _looks_like_plan_intent(user_input):
        return False
    words = set(re.sub(r"[^\w\s]", " ", raw).split())
    if not (_FILE_WRITE_VERBS & words):
        return False
    if _has_filelike_token(user_input):
        return True
    return bool(words & _FILE_HINT_WORDS)


def _looks_like_dev_server_prompt(user_input: str) -> bool:
    normalized = _normalize_command_input(user_input).strip()
    text = normalized.lower()
    if is_dev_server_command(normalized):
        return True
    return any(
        phrase in text
        for phrase in (
            "run dev",
            "start dev",
            "dev server",
            "start server",
            "run the code in dev",
            "open dev",
            "launch dev",
        )
    )


def _looks_like_command_like_prompt(user_input: str) -> bool:
    text = user_input.lower()
    return _looks_like_dev_server_prompt(user_input) or any(
        phrase in text
        for phrase in (
            "run ",
            "repair",
            "fix",
            "compile",
            "build",
            "test",
            "one part at a time",
            "start server",
            "dev server",
        )
    )


def _looks_like_affirmative_continue(user_input: str) -> bool:
    text = strip_filler_prefix(re.sub(r"[^\w\s]", " ", user_input.lower()).strip())
    if not text:
        return False
    return text in {
        "yes",
        "yes please",
        "yeah",
        "yep",
        "ok",
        "okay",
        "sure",
        "continue",
        "go ahead",
        "do it",
        "proceed",
    }


def _looks_like_prd_build_request(user_input: str, workspace: Path) -> bool:
    """Detect a natural-language "build the product from this PRD" request.

    Conservative: requires BOTH a build verb + product noun AND a real PRD
    signal (the word prd/product requirements, or a doc named in the prompt).
    This keeps narrow prompts like "build the navbar" or "fix the build" from
    triggering a full autonomous product build.
    A terse "do the task"/"continue" also counts when exactly one PRD is present
    - in a PRD workspace that almost always means "build that PRD", and the
    build is approval-gated anyway so it is safe to route here.

    Detection is INTENT-only: it deliberately does not require the PRD file to
    resolve. Resolving is `_handle_prd_build_request`'s job, and it reports
    honestly (which of several PRDs? none found?). Gating detection on
    resolution used to drop an unambiguous "build the app from the PRD" through
    ~15 further rules into the tool-less QA brain - which then just *talks*
    about building instead of building. A PRD that exists but isn't *named*
    "prd" (e.g. `spec.md`) hit this on every prompt.
    """
    # "Plan the implementation from PRD.md" asks for a PLAN. It used to reach
    # here and match a build because "implementation" contains "implement" - so
    # a plan request kicked off a full autonomous build (and, pre-fix, wrote a
    # .gitignore). A plan intent is never a build.
    if _looks_like_plan_intent(user_input):
        return False
    if _looks_like_prd_schema_build_request(user_input):
        return True
    if _looks_like_prd_milestone_execution_request(user_input):
        return True
    if (
        _looks_like_vague_action_request(user_input)
        and _resolve_build_prd(user_input, workspace) is not None
    ):
        return True
    explicit_path = _extract_prd_path_from_prompt(user_input)
    if (
        explicit_path
        and _looks_like_file_write_request(user_input)
        and _resolve_build_prd(user_input, workspace) is None
    ):
        # "Create NOTES.md from the PRD" names an output file, not the PRD to
        # build. The explicit "prd" word used to bypass _resolve_build_prd's
        # named-output protection and launch the full autonomous builder.
        return False
    text = user_input.lower()
    words = re.sub(r"[^\w\s]", " ", text).split()
    has_build_verb = any(verb in text for verb in _PRD_BUILD_VERBS) or _has_fuzzy_word(
        words, _PRD_BUILD_VERBS
    )
    has_product_noun = bool(_PRD_BUILD_NOUN_RE.search(text))
    if not (has_build_verb and has_product_noun):
        return False
    if "prd" in text or "product requirements" in text or "requirements document" in text:
        return True
    # No PRD wording, but the prompt names a doc directly ("build the app from
    # spec.md"): still a build-from-spec request, even though the filename would
    # never pass `is_prd_filename`. Requires it to actually resolve, since
    # there is no explicit "prd" in the prompt to vouch for the intent.
    if _extract_prd_path_from_prompt(user_input):
        return _resolve_build_prd(user_input, workspace) is not None
    return False


def _has_fuzzy_word(words: list[str], targets: tuple[str, ...], cutoff: float = 0.78) -> bool:
    for word in words:
        if difflib.get_close_matches(word, targets, n=1, cutoff=cutoff):
            return True
    return False


def _resolve_build_prd(user_input: str, workspace: Path) -> Path | None:
    """Resolve which PRD a build request refers to (relative to workspace).

    Order: explicit path in the prompt -> a resolved @-mention that is a PRD
    -> the single workspace PRD if exactly one exists. Returns None when
    ambiguous (multiple) or nothing is found.
    """
    explicit = _extract_prd_path_from_prompt(user_input)
    if explicit:
        try:
            resolved = _resolve_workspace_file(explicit, workspace)
        except SecurityError:
            return None
        if resolved.exists() and resolved.is_file():
            return resolved
        # The prompt named a document that does NOT exist - almost always the
        # file the user is asking us to CREATE ("create shamsu_smoke_note.md").
        # Falling through to "the single workspace PRD" below made every such
        # prompt resolve to an unrelated PRD, so a one-line file request routed
        # to prd.build and built somebody else's product instead. If the user
        # named a doc, that doc is the subject; not finding it is an answer.
        #
        # Exception: an unquoted @-mention whose filename contains spaces is
        # truncated by the bare-document pattern (`@canvas lite.pdf` yields
        # `lite.pdf`, which of course does not exist). An `@` means the user is
        # pointing AT an existing workspace file, never asking to create one,
        # so let the mention resolver - which reassembles the spaced name - have
        # its turn instead of failing on the truncated token.
        if "@" not in user_input:
            return None

    for mention in MentionResolver(workspace).resolve_all(user_input):
        # Identification, not readability: a mention that pinned down a real
        # file still names the PRD even when reading its CONTENT failed (an
        # unreadable/corrupt PDF must route here and report the parse error,
        # not fall back to generic file.write on a truncated name).
        if mention.path is None or not (workspace / mention.path).is_file():
            continue
        if (
            is_prd_filename(mention.path.name)
            # A document the user explicitly @-mentions in a build request IS
            # the requirements document, whatever it is named - PDFs and Word
            # files are inputs SHAMSU reads, never code it writes. The name
            # heuristic alone rejected `canvas lite.pdf` and derailed the
            # 2026-08-01 dogfood into generic file.write.
            or mention.path.suffix.lower() in DOCUMENT_EXTENSIONS
        ):
            return workspace / mention.path

    if explicit:
        # A named-but-unresolvable document stays the subject of the request:
        # never silently substitute the workspace's single PRD for it.
        return None

    candidates = _find_workspace_prd_files(workspace)
    if len(candidates) == 1:
        return workspace / candidates[0]
    return None


_PRD_AUTONOMOUS_PHRASES = (
    "build all",
    "build everything",
    "execute all",
    "run all",
    "implement all",
    "full autonomous",
    "autonomous build",
    "autonomously",
    "without asking",
)

_PRD_SLICE_COMMAND_RE = re.compile(
    r"\b(?:start|begin|execute|run|implement(?:ed|ing)?|proceed|porceed|continue|do|"
    r"ensure|configure|complete|finish|scaffold|bootstrap|initiate|initiali[sz]e)\b",
    re.IGNORECASE,
)

_PRD_SLICE_SCAFFOLD_HINTS = (
    "boilerplate",
    "boilerplates",
    "scaffold",
    "folder structure",
    "project structure",
    "backend",
    "frontend",
    "postgres",
    "docker",
)


def _prd_autonomous_execution_requested(user_input: str) -> bool:
    lowered = user_input.lower().strip()
    if _explicitly_read_only(user_input):
        return False
    return any(phrase in lowered for phrase in _PRD_AUTONOMOUS_PHRASES)


def _looks_like_prd_slice_execution_reply(user_input: str) -> bool:
    text = user_input.lower().strip()
    if not text:
        return False
    if _prd_autonomous_execution_requested(text):
        return True
    if _looks_like_affirmative_continue(text):
        return True
    if re.fullmatch(r"yes\s+(?:please\s+)?porceed", text):
        return True
    if is_affirmative(text):
        return True
    if text in {
        "continue",
        "proceed",
        "start",
        "start it",
        "do it",
        "run it",
        "execute it",
        "implement it",
    }:
        return True
    if not _PRD_SLICE_COMMAND_RE.search(text):
        return False
    if any(hint in text for hint in _PRD_SLICE_SCAFFOLD_HINTS):
        return True
    return any(
        token in text
        for token in (
            "plan",
            "milestone",
            "slice",
            "phase",
            "step",
            "first",
            "next",
            "m-",
            "m ",
        )
    )


_PRD_MILESTONE_EXECUTION_RE = re.compile(
    r"\b(?:m-\d{3}|milestone\s+\d{1,3})\b",
    re.IGNORECASE,
)
_PRD_MILESTONE_EXECUTION_ACTION_RE = re.compile(
    r"\b(?:start|begin|execute|run|implement(?:ed|ing)?|make\s+sure|ensure|"
    r"configure|complete|finish|build|do|proceed)\b",
    re.IGNORECASE,
)


def _looks_like_prd_milestone_execution_request(user_input: str) -> bool:
    """A request to implement a named PRD milestone, not to make another plan."""
    text = user_input.lower()
    if _looks_like_plan_intent(user_input):
        return False
    if "prd" not in text and "plan" not in text:
        return False
    return bool(
        _PRD_MILESTONE_EXECUTION_RE.search(user_input)
        and _PRD_MILESTONE_EXECUTION_ACTION_RE.search(user_input)
    )


async def _execute_pending_prd_plan(
    pending_action: dict[str, Any],
    reply: str,
    workspace: Path,
    console: Console,
    session_logger: SessionLogger | None = None,
) -> None:
    origin = str(pending_action.get("created_from_prompt") or "").strip()
    prd_path = str(pending_action.get("prd_path") or "").strip()
    if not origin:
        origin = f"build the product from {prd_path}" if prd_path else "build the product from the PRD"
    await _simple_pending_run(origin, workspace, console, session_logger)


# --- Plan mode: plan -> review -> proceed -------------------------------------

_FOLLOW_PLAN_PHRASES = (
    "follow the plan",
    "proceed with the plan",
    "execute the plan",
    "run the plan",
    "do the plan",
    "go with the plan",
    "start the plan",
    "implement the plan",
    "build the plan",
    "let's proceed",
    "lets proceed",
)


def _looks_like_follow_plan(text: str) -> bool:
    lowered = text.lower().strip()
    return any(phrase in lowered for phrase in _FOLLOW_PLAN_PHRASES)


def _plan_autonomous_execution_requested(text: str) -> bool:
    lowered = text.lower().strip()
    return any(
        phrase in lowered
        for phrase in (
            "build all autonomously",
            "run all autonomously",
            "execute all autonomously",
            "finish all autonomously",
            "run the rest autonomously",
            "build the rest autonomously",
        )
    )


async def _resolve_plan_route(task: str, workspace: Path, llm: LLMManager) -> str:
    """Classify the task the same way _handle_request routes it, so the plan (and
    later its execution) fit the kind of work: a PRD build, a code edit, a bugfix, etc."""
    if _looks_like_prd_build_request(task, workspace):
        return "prd_build"
    try:
        decision = await _route_prompt(task, llm)
        return decision.intent or "code_edit"
    except Exception:
        return "code_edit"


# Natural ways of asking for a plan in ordinary chat. Without these, only the
# literal `plan <task>` prefix planned anything, so "make me a plan to add auth"
# fell through to QA and got chatted at instead of planned.
_PLAN_REQUEST_PHRASES = (
    "make a plan",
    "make me a plan",
    "create a plan",
    "write a plan",
    "draft a plan",
    "draw up a plan",
    "come up with a plan",
    "put together a plan",
    "give me a plan",
    "build me a plan",
    "plan out",
    "plan how",
    "plan first",
)

# Questions ABOUT an existing plan are not requests for a new one.
_PLAN_QUESTION_PREFIXES = (
    "what is the plan",
    "what's the plan",
    "whats the plan",
    "show me the plan",
    "show the plan",
    "explain the plan",
    "read the plan",
)

_PLAN_MODE_OFF_COMMANDS = frozenset(
    {"plan off", "exit plan", "exit plan mode", "cancel plan", "leave plan mode", "plan mode off"}
)


def _looks_like_plan_request(user_input: str) -> bool:
    """True for a natural-language "plan this for me" request.

    Deliberately phrase-based rather than a bare "plan" keyword: "what's the
    plan" and "explain the plan" are questions about a plan that already exists.
    """
    text = user_input.lower().strip()
    if any(text.startswith(prefix) for prefix in _PLAN_QUESTION_PREFIXES):
        return False
    if re.match(r"^plan\s+(?:a|an|the|this|that|how|out)\b", text):
        return True
    return any(phrase in text for phrase in _PLAN_REQUEST_PHRASES)


def _run_plan_with_ledger(
    task: str,
    user_input: str,
    workspace: Path,
    console: Console,
    session_logger: SessionLogger | None,
) -> None:
    """Run `_handle_plan` inside a tracked run, like any other acting route."""
    ledger = start_run(workspace, user_input, session_logger=session_logger)
    set_current_run(ledger)
    try:
        with console.status(_thinking_status_for_input(user_input), spinner="dots"):
            _run_request(_handle_plan(task, workspace, console, session_logger=session_logger))
    except Exception as exc:
        ledger.fail(str(exc))
        clear_current_run()
        _report_request_error(exc, console, session_logger)
        return
    _finish_current_run(workspace, ledger)
    clear_current_run()


def _print_plan_mode_banner(console: Console) -> None:
    console.print(
        Panel(
            "Tell me what you want built, changed, or fixed.\n\n"
            "I'll research the workspace and write a step-by-step plan to "
            "`.shamsu/plans/` for you to review - [bold]I won't touch any project "
            "files yet[/bold]. Reply `proceed` once it looks right, or edit the file first.\n\n"
            "[dim]/plan off to leave plan mode.[/dim]",
            title="Plan mode",
            border_style="cyan",
        )
    )


async def _handle_plan(
    task: str,
    workspace: Path,
    console: Console,
    session_logger: SessionLogger | None = None,
) -> None:
    """Produce a reviewable plan for `task`, save it under .shamsu/plans/, and store
    it as a pending action so a later `proceed` executes it step by step."""
    task = task.strip()
    if not task:
        console.print("[yellow]Usage: plan <what you want built, changed, or fixed>[/yellow]")
        return
    llm = _make_llm_manager(session_logger, console, workspace)
    route = await _resolve_plan_route(task, workspace, llm)
    search, _uses_real_index = _build_search_agent(workspace, session_logger)
    workflow = PlanningWorkflow(workspace, llm=llm, search=search, session_logger=session_logger)
    try:
        plan = await workflow.run(task, route=route)
    except Exception as exc:
        console.print(f"[red]Could not build a plan: {exc}[/red]")
        return
    console.print(Panel(plan.markdown, title=f"Plan ({route}) - {len(plan.steps)} step(s)"))
    try:
        rel = plan.path.relative_to(workspace).as_posix()
    except ValueError:
        rel = str(plan.path)
    console.print(
        f"[dim]Saved to {rel} - edit it if you like, then reply `proceed` "
        "(or run /proceed) to execute it, or `no` to discard.[/dim]"
    )
    if session_logger is not None:
        session_logger.set_pending_action(
            {
                "type": "plan",
                "awaiting": "plan_approval",
                "plan_id": plan.plan_id,
                "route": route,
                "created_from_prompt": task,
            }
        )


async def _execute_pending_plan(
    pending_action: dict[str, Any],
    workspace: Path,
    console: Console,
    session_logger: SessionLogger | None = None,
    *,
    run_all: bool | None = None,
) -> None:
    await _simple_pending_run(
        _pending_plan_instruction(pending_action), workspace, console, session_logger
    )


def _take_paused_plan(session_logger: SessionLogger | None) -> dict[str, Any] | None:
    """Pop a plan paused on a question, if this reply is answering one."""
    if session_logger is None:
        return None
    try:
        pending = session_logger.get_pending_action()
    except Exception:
        return None
    if pending.get("awaiting") != "plan_resume":
        return None
    try:
        session_logger.clear_pending_action()
    except Exception:
        pass
    return pending


async def _resume_paused_plan(
    paused: dict[str, Any],
    answer_prompt: str,
    workspace: Path,
    console: Console,
    session_logger: SessionLogger | None = None,
) -> None:
    """Re-enter plan execution at the step that asked, with the answer in hand.

    The remaining steps go out as one request that starts at the one that
    stopped.
    """
    resume_index = int(paused.get("resume_index", 0) or 0)
    instruction = _pending_plan_instruction(paused, skip=resume_index)
    answer = (answer_prompt or "").strip()
    await _simple_pending_run(
        f"{answer}\n\n{instruction}".strip() if answer else instruction,
        workspace,
        console,
        session_logger,
    )


def _resolve_proceed(
    workspace: Path, console: Console, session_logger: SessionLogger | None
) -> bool:
    """Run the pending approved plan (the /proceed command). Returns False when
    there is no plan awaiting approval so the caller can tell the user."""
    if session_logger is None:
        return False
    pending = session_logger.get_pending_action()
    if pending.get("awaiting") not in {"plan_approval", "plan_continue"}:
        return False
    session_logger.clear_pending_action()
    ledger = start_run(workspace, "proceed", session_logger=session_logger)
    set_current_run(ledger)
    try:
        _run_request(
            _execute_pending_plan(
                pending,
                workspace,
                console,
                session_logger,
                run_all=is_long_running_enabled(workspace),
            )
        )
    except Exception as exc:
        ledger.fail(str(exc))
        clear_current_run()
        # True: there WAS a plan to proceed with - it failed, and that's been
        # reported. Returning False would make the caller claim nothing was
        # pending, which is worse than the truth.
        _report_request_error(exc, console, session_logger)
        return True
    _finish_current_run(workspace, ledger)
    clear_current_run()
    return True


async def _print_web_answer(
    query: str,
    result: WebSearchResult | WebSearchFetchResult,
    fetches: list[WebFetchResult],
    console: Console,
    llm: LLMManager,
    session_logger: SessionLogger | None = None,
) -> None:
    if result.error:
        console.print(f"[yellow]Web search failed: {result.error}[/yellow]")
        return
    if not result.hits:
        console.print("[yellow]No web results found.[/yellow]")
        return
    if isinstance(result, WebSearchFetchResult):
        if not fetches:
            sources = "\n".join(f"- {hit.title}: {hit.url}" for hit in result.hits[:5])
            message = (
                "I found search results, but I could not fetch readable page evidence. "
                "I cannot verify the answer from snippets alone.\n\n"
                f"Sources searched:\n{sources}"
            )
            console.print(Panel(message, title="Web Answer"))
            _log_assistant_message(session_logger, message, workflow_id="web")
            return
        prompt = build_evidence_answer_prompt(query, result)
        pack = ContextPack(
            task_id="web-qa",
            step_id=1,
            specialist="qa",
            user_request=query,
            prd_context=prompt,
        )
        response = await llm.run_specialist("qa", pack)
        body = response.raw.strip()
    elif fetches:
        context = "\n\n".join(
            f"Source: {item.url}\nTitle: {item.title}\n{item.text[:2500]}" for item in fetches
        )
        pack = ContextPack(
            task_id="web-qa",
            step_id=1,
            specialist="qa",
            user_request=query,
            prd_context=(
                "Answer the user's question first. Use these web sources. "
                "Cite the sources by URL in a brief source list.\n\n"
                f"{context}"
            ),
        )
        response = await llm.run_specialist("qa", pack)
        body = response.raw.strip()
    else:
        context = "\n".join(
            f"Source: {hit.url}\nTitle: {hit.title}\nSnippet: {hit.snippet or '(no snippet)'}"
            for hit in result.hits[:5]
        )
        pack = ContextPack(
            task_id="web-qa-snippets",
            step_id=1,
            specialist="qa",
            user_request=query,
            prd_context=(
                "SHAMSU could not extract readable page bodies from the web results. "
                "Answer the user's question from the search result titles/snippets and general knowledge. "
                "Be direct, mention uncertainty when snippets are insufficient, and cite the URLs.\n\n"
                f"{context}"
            ),
        )
        response = await llm.run_specialist("qa", pack)
        body = (
            response.raw.strip()
            or "I found sources, but could not synthesize an answer from the snippets."
        )
    body = re.split(
        r"\n\s*(?:#{1,4}\s*)?(?:sources?\s+used|sources?\s+searched(?:/fetched)?|sources?)\s*:?[ \t]*\n",
        body,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0].strip()
    grounded = _grounded_release_answer(query, fetches)
    if grounded:
        body = grounded
    source_items: list[tuple[str, str]] = []
    for page in fetches:
        item = (page.title or page.url, getattr(page, "final_url", "") or page.url)
        if item[1] and item[1] not in {url for _title, url in source_items}:
            source_items.append(item)
    for hit in result.hits:
        item = (hit.title, hit.url)
        if item[1] and item[1] not in {url for _title, url in source_items}:
            source_items.append(item)
    official_domains = _official_domains_for_query(query) if "official" in query.lower() else ()
    if official_domains:
        official_items = [
            item
            for item in source_items
            if any(
                (urlparse(item[1]).hostname or "") == domain
                or (urlparse(item[1]).hostname or "").endswith("." + domain)
                for domain in official_domains
            )
        ]
        if official_items:
            source_items = official_items
    sources = "\n".join(f"- {title}: {url}" for title, url in source_items[:5])
    provider_note = ""
    if getattr(result, "fallback_used", False):
        provider_note = "\n\nNote: SearXNG was unavailable, so SHAMSU fell back to DuckDuckGo."
    message = f"{body}{provider_note}\n\nSources:\n{sources}"
    console.print(Panel(message, title="Web Answer"))
    _log_assistant_message(session_logger, message, workflow_id="web")


def _official_domains_for_query(query: str) -> tuple[str, ...]:
    text = query.lower()
    if "python" in text:
        return ("python.org",)
    if "node.js" in text or "nodejs" in text:
        return ("nodejs.org",)
    if "django" in text:
        return ("djangoproject.com",)
    if "react" in text:
        return ("react.dev",)
    return ()


def _grounded_release_answer(query: str, fetches: list[WebFetchResult]) -> str:
    """Resolve simple latest-version facts directly from first-party evidence."""
    text = query.lower()
    if not re.search(r"\b(current|latest|stable)\b", text) or not re.search(
        r"\b(version|release)\b", text
    ):
        return ""
    domains = _official_domains_for_query(query)
    if domains != ("python.org",):
        return ""
    candidates: set[tuple[int, int, int]] = set()
    for page in fetches:
        host = urlparse(getattr(page, "final_url", "") or page.url).hostname or ""
        if not any(host == domain or host.endswith("." + domain) for domain in domains):
            continue
        for match in re.finditer(r"\bPython\s+(\d+)\.(\d+)\.(\d+)\b", page.text):
            candidates.add(tuple(int(part) for part in match.groups()))
    if not candidates:
        return ""
    version = ".".join(str(part) for part in max(candidates))
    return f"The current stable Python release is **Python {version}**, according to Python.org."


def _print_web_fetch(fetch: WebFetchResult, console: Console) -> None:
    if not fetch.approved:
        console.print("[yellow]Web fetch denied by user.[/yellow]")
        return
    if fetch.error:
        console.print(Panel(fetch.error, title="Web Fetch Failed", border_style="red"))
        return
    preview = fetch.text[:3000] if fetch.text else "(no visible text extracted)"
    console.print(Panel(f"URL: {fetch.url}\nTitle: {fetch.title}\n\n{preview}", title="Web Page"))


def _print_browser_result(result, console: Console) -> None:
    if not result.ok:
        console.print(Panel(result.message, title="Browser Action Failed", border_style="red"))
        return
    body = result.message or result.visible_text[:3000] or "Browser action completed."
    if result.screenshot_path:
        body = f"{body}\n\nScreenshot: {result.screenshot_path}"
    if result.url:
        body = f"URL: {result.url}\nTitle: {result.title}\n\n{body}"
    if getattr(result, "console_errors", ()):
        body = f"{body}\n\nConsole/page errors:\n" + "\n".join(
            f"- {item}" for item in result.console_errors
        )
    console.print(Panel(body, title="Browser"))


def _warn_if_dirty_before_edit(workspace: Path, console: Console) -> None:
    warning = GitTool(workspace).warn_if_dirty()
    if warning and warning != "Workspace is not a git repository.":
        console.print(f"[yellow]{warning}[/yellow]")


async def _handle_django_fix_tests(
    user_input: str,
    workspace: Path,
    console: Console,
    session_logger: SessionLogger | None = None,
) -> None:
    parts = user_input.split(maxsplit=2)
    project_dir = parts[2].strip() if len(parts) > 2 else "."
    async with _one_job(workspace, console, session_logger):
        search, _uses_real_index = _build_search_agent(workspace, session_logger)
        llm = _make_llm_manager(session_logger, console)
        result = await ErrorFeedbackLoop(
            workspace,
            search=search,
            llm=llm,
            patch_engine=PatchEngine(
                workspace,
                session_logger=session_logger,
                approval_manager=_make_approval_manager(workspace, session_logger, console),
                action_ledger=get_current_run(),
            ),
            session_logger=session_logger,
            long_running=is_long_running_enabled(workspace),
        ).run(project_dir)
    _print_django_test_result(result.final_result, console)
    if result.success:
        console.print(
            f"[green]Django tests passed after {len(result.iterations)} fix attempt(s).[/green]"
        )
        return
    console.print(
        Panel(
            result.error or "Django tests still failing.",
            title="Fix Loop Stopped",
            border_style="red",
        )
    )


def _normalize_command_input(user_input: str) -> str:
    stripped = user_input.strip()
    if stripped.startswith("/"):
        return stripped[1:].strip()
    return stripped


def _thinking_status_for_input(user_input: str) -> str:
    # Deliberately says nothing specific: a guessed label ("Checking workspace
    # PRD files...") once sat there for ten minutes while the model was simply
    # answering, and read as the thing that was stuck.
    return "[dim]Working...[/dim]"


def _install_console_status_tracker(console: Console) -> None:
    """Track active Rich statuses so blocking prompts can pause them."""
    if getattr(console, "_shamsu_status_tracker_installed", False):
        return
    original_status = console.status

    class _TrackedStatus:
        def __init__(self, status) -> None:
            self._status = status

        def __enter__(self):
            active = getattr(console, "_shamsu_active_statuses", None)
            if active is None:
                active = []
                setattr(console, "_shamsu_active_statuses", active)
            active.append(self._status)
            return self._status.__enter__()

        def __exit__(self, exc_type, exc_val, exc_tb):
            try:
                return self._status.__exit__(exc_type, exc_val, exc_tb)
            finally:
                active = getattr(console, "_shamsu_active_statuses", [])
                if self._status in active:
                    active.remove(self._status)

        def __getattr__(self, name: str):
            return getattr(self._status, name)

    def tracked_status(*args, **kwargs):
        return _TrackedStatus(original_status(*args, **kwargs))

    console.status = tracked_status
    setattr(console, "_shamsu_status_tracker_installed", True)


def _print_startup_banner(workspace: Path, console: Console) -> None:
    from shamsu import __version__

    model = model_for_role("qa")
    tier = active_tier().value
    autonomy = "on" if is_long_running_enabled(workspace) else "off"
    runtime = status_text(collect_status())
    body = Text()
    body.append(f"SHAMSU v{__version__}", style="bold")
    body.append("  |  Local AI coding agent\n", style="dim")
    body.append("Workspace: ", style="dim")
    body.append(f"{workspace}\n")
    body.append("Model: ", style="dim")
    body.append(f"{model}", style="cyan")
    body.append(f"  ({tier} tier)", style="dim")
    body.append("  |  Autonomy: ", style="dim")
    body.append(autonomy, style=("green" if autonomy == "on" else "yellow"))
    body.append("\nRuntime: ", style="dim")
    body.append(runtime, style="dim")
    console.print(Panel(body, title="SHAMSU", border_style="cyan"))
    _warn_about_legacy_chat_logs(workspace, console)


def _warn_about_legacy_chat_logs(workspace: Path, console: Console) -> None:
    """Say once, at startup, that an old unredacted log folder is still here.

    At startup rather than per turn: it is a fact about the workspace, not
    about anything the agent is doing, and a line repeated after every turn is
    a line nobody reads. Best-effort - a warning must never be the reason a
    session fails to open.
    """
    try:
        from shamsu.ui.turnlog import legacy_chat_logs_warning

        warning = legacy_chat_logs_warning(workspace)
    except Exception:
        return
    if warning:
        console.print(
            Panel(Text(warning), title="Unredacted logs", border_style="yellow")
        )


def _bottom_toolbar(workspace: Path, plan_mode: bool = False) -> str:
    autonomy = "on" if is_long_running_enabled(workspace) else "off"
    model = model_for_role("qa")
    # Plan mode changes what the NEXT prompt does (plan instead of act), so it
    # has to be visible - an invisible mode is a trap.
    mode = "  |  PLAN MODE (next prompt gets planned, not built)" if plan_mode else ""
    return f" {workspace}  |  model: {model}  |  autonomy: {autonomy}{mode}  |  /help  /exit "


class CachedBottomToolbar:
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.plan_mode = False
        self.value = _bottom_toolbar(workspace)

    def refresh(self) -> None:
        self.value = _bottom_toolbar(self.workspace, self.plan_mode)

    def set_plan_mode(self, enabled: bool) -> None:
        self.plan_mode = enabled
        self.refresh()

    def __call__(self) -> str:
        return self.value


def _make_input_key_bindings() -> KeyBindings:
    """Enter submits; Alt+Enter (Meta+Enter) inserts a newline for deliberate
    multi-line input. Combined with multiline=True this also lets pasted,
    multi-line text (tracebacks, PRDs) land intact without submitting early."""
    kb = KeyBindings()

    @kb.add("enter")
    def _(event) -> None:
        buffer = event.current_buffer
        completion_state = buffer.complete_state
        if completion_state is not None and completion_state.current_completion is not None:
            buffer.apply_completion(completion_state.current_completion)
            return
        buffer.validate_and_handle()

    @kb.add("escape", "enter")
    def _(event) -> None:
        event.current_buffer.insert_text("\n")

    return kb


def _make_prompt_session(
    workspace: Path,
    bottom_toolbar: Callable[[], str] | None = None,
    history: InMemoryHistory | None = None,
) -> PromptSession | None:
    """`history` is shared between the idle prompt and the mid-turn one.

    They are two `PromptSession`s - they never run at the same time, but they
    are still two - and with a history each, something typed while the agent
    was working could not be recalled with Up at the next prompt. One history
    makes them read as the single input line they look like.
    """
    style = Style.from_dict(
        {
            "prompt": "ansigreen bold",
            "workspace": "ansiblue",
            "bottom-toolbar": "bg:#222222 #aaaaaa",
        }
    )
    try:
        return PromptSession(
            history=history if history is not None else InMemoryHistory(),
            style=style,
            # THREADED, and this is the load-bearing part. A plain `Completer`
            # runs on the event loop thread, so for as long as it works nothing
            # reads the keyboard or repaints - keystrokes queue in the OS buffer
            # and arrive in a burst, which is what "the TUI lags" was. Wrapping
            # it means a slow completion delays only the dropdown.
            completer=ThreadedCompleter(SlashCommandCompleter(workspace)),
            complete_while_typing=True,
            bottom_toolbar=bottom_toolbar or CachedBottomToolbar(workspace),
            multiline=True,
            key_bindings=_make_input_key_bindings(),
            prompt_continuation=lambda width, line_number, is_soft_wrap: "".ljust(width),
        )
    except NoConsoleScreenBufferError:
        return None


def _handle_clear(session_logger: Any, console: Any) -> None:
    """`/clear` - the model starts fresh; the transcript keeps everything.

    The half of context control that was missing. `/compact` shows the digest of
    older turns and `/compact clear` forgets the DIGEST, which only makes the
    next prompt rebuild one from the same turns. Neither could answer "stop
    carrying this conversation" - and the workaround, `/sessions new`, changes
    which thread you are in, so resuming the work meant resuming the confusion.

    Deliberately not a delete. `/sessions show`, `history_search` and the
    archive all still reach every cleared message; only the prompt starts later.
    Someone asking to clear a context wants the MODEL to forget, not the record.
    """
    try:
        forgotten = session_logger.clear_context()
    except Exception as exc:  # noqa: BLE001 - a failed clear must say so
        console.print(f"[red]Could not clear the context: {exc}[/red]")
        return
    if not forgotten:
        console.print("[dim]Nothing to clear - this session has no history yet.[/dim]")
        return
    console.print(
        f"[dim]Cleared. The model starts fresh from here; {forgotten} earlier "
        "message(s) stay in the transcript and are still searchable with "
        "`/sessions show` and history_search.[/dim]"
    )


def _handle_compact(user_input: str, session_logger: Any, console: Any) -> None:
    """`/compact` shows the running summary; `/compact clear` forgets it.

    Compaction is otherwise invisible: it decides what the model still knows
    about earlier work, and until now there was no way to read it or correct it.
    """
    argument = user_input.split(None, 1)[1].strip().lower() if " " in user_input else ""
    try:
        summary, upto = session_logger.load_summary()
    except Exception as exc:  # noqa: BLE001 - a broken read is worth showing
        console.print(f"[red]Could not read the summary: {exc}[/red]")
        return

    if argument == "clear":
        try:
            session_logger.save_summary("", 1)
        except Exception as exc:  # noqa: BLE001
            console.print(f"[red]Could not clear it: {exc}[/red]")
            return
        console.print("[dim]Summary cleared. Earlier turns still exist in the transcript.[/dim]")
        return

    if not summary.strip():
        console.print(
            "[dim]Nothing compacted yet - the whole conversation still fits in the "
            "window. This fills in once older turns stop fitting.[/dim]"
        )
        return

    console.print(f"[dim]What the model is told about earlier work (through message {upto}):[/dim]")
    console.print(summary)
    console.print("[dim]`/compact clear` to forget it and rebuild from the transcript.[/dim]")


def _session_prompt_label(session_logger: Any, max_chars: int = TITLE_MAX_CHARS) -> str:
    """`shamsu (asteroids) cli> ` - which thread, and which surface.

    Thin wrapper kept for the call sites; the rule itself lives in
    `cli/prompt_label.py`, shared with the Telegram and web echoes so all three
    surfaces cannot drift into three different-looking prompts.
    """
    return session_prompt_label(session_logger, SURFACE_CLI, max_chars=max_chars)


def _force_utf8_stdio() -> None:
    """Best-effort: make stdout/stderr UTF-8 so non-ASCII output (arrow/box glyphs)
    never crashes on a Windows console, even if PYTHONUTF8 wasn't set by the
    launcher (e.g. run directly via `python -m shamsu.cli.repl`)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> None:
    _force_utf8_stdio()
    args = parse_args(argv)
    if args.command == "run":
        from shamsu.cli.noninteractive import run_cli

        exit_code = run_cli(args)
        if exit_code:
            raise SystemExit(exit_code)
        return
    if args.command == "web":
        # Before the REPL banner, the model tier prompt and the session
        # registration: serving a read-only view of files on disk needs none of
        # them, and a portal that paused to ask which model to download would
        # be absurd.
        from shamsu.webui.cli import DEFAULT_PORT, serve

        web_console = Console()
        # The workspace is optional here: the portal lists every workspace this
        # install has used. Passing one only decides which is offered first.
        web_workspace = None
        if args.workspace:
            try:
                web_workspace = resolve_workspace(args.workspace)
            except ValueError as exc:
                web_console.print(f"[red]{exc}[/red]", soft_wrap=True)
                raise SystemExit(2) from exc
        exit_code = serve(
            web_workspace,
            DEFAULT_PORT if args.port is None else args.port,
            console=web_console,
            scan=args.scan,
        )
        if exit_code:
            raise SystemExit(exit_code)
        return
    console = Console()
    _install_console_status_tracker(console)

    try:
        workspace = resolve_workspace(args.workspace)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]", soft_wrap=True)
        sys.exit(2)

    # Approvals raised anywhere on this machine surface here from now on.
    with contextlib.suppress(Exception):
        _approval_watcher(console)

    # Record it the moment a REPL opens here. This is what makes the web
    # portal's workspace list real: the REPL knows which projects you work in,
    # the portal does not, and asking the portal to find out was why its list
    # was empty until you had already opened it somewhere.
    from shamsu.runtime.workspaces import remember_workspace

    remember_workspace(workspace)

    from shamsu.runtime.state_upgrade import upgrade_workspace_state

    upgrade_report = upgrade_workspace_state(workspace)
    for warning in upgrade_report.warnings:
        console.print(f"[yellow]State upgrade warning: {warning}[/yellow]")

    # Resolve the active model tier (env var > persisted workspace choice >
    # default) before anything reads model_for_role(), including the banner.
    initialize_model_tier(workspace)
    # First run in this workspace: ask which tier, then download it here (with
    # progress) rather than at install time or silently mid-conversation.
    _maybe_prompt_first_run_tier(workspace, console)

    # Track this session so the last one to exit *can* free SHAMSU's Ollama
    # footprint. By default we now KEEP Ollama and its loaded models warm across
    # exits - repeatedly unloading/reloading an 8B model is what made the next
    # session stall for a long time on first use. Opt back into shutdown with
    # SHAMSU_SHUTDOWN_OLLAMA_ON_EXIT=1.
    session_pid = register_session()
    atexit.register(flush_memory_queues)
    if _os_env_flag("SHAMSU_SHUTDOWN_OLLAMA_ON_EXIT"):
        atexit.register(shutdown_if_last_session, session_pid)

    _print_startup_banner(workspace, console)
    _ensure_graphiti_ready_at_startup(workspace, console)
    _ensure_code_memory_ready_at_startup(workspace, console)
    if upgrade_report.initialized:
        from shamsu.runtime.doctor import run_first_run_checks, write_first_run_report

        first_run_report = run_first_run_checks(workspace)
        report_path = write_first_run_report(workspace, first_run_report)
        ready_count = sum(check.ok for check in first_run_report.checks)
        console.print(
            f"[dim]First-run checks: {ready_count}/{len(first_run_report.checks)} ready; "
            f"report: {report_path}[/dim]"
        )
    ancestor_workspace = find_ancestor_workspace(workspace)
    if ancestor_workspace is not None:
        console.print(
            f"[yellow]Note: a parent directory already has a SHAMSU workspace at "
            f"{ancestor_workspace}. Continuing here will create a separate workspace at "
            f"{workspace}. Pass --workspace {ancestor_workspace} to use the existing one "
            f"instead, or run `/doctor` for more detail.[/yellow]"
        )
    session_manager = SessionManager(workspace)
    try:
        session_logger = _start_session(args, workspace, console)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]", soft_wrap=True)
        sys.exit(2)
    console.print(f"[dim]Trace: {read_trace_mode(workspace)}[/dim]")
    # What a previous session left running. The sweep also FORGETS the dead
    # ones, so this is the only thing that keeps `.shamsu/processes` from
    # becoming a graveyard - and it is the first moment anyone could have been
    # told, since the old registry lived only in the memory of a process that
    # had already exited.
    with contextlib.suppress(Exception):
        _report_stranded_processes(workspace, console)
    console.print("[dim]Type a prompt, or `/help` for commands.[/dim]\n")
    web_tool = WebTool(
        workspace=workspace,
        session_logger=session_logger,
        approval_manager=_make_approval_manager(workspace, session_logger, console),
    )
    browser_tool = BrowserTool(
        workspace,
        session_logger=session_logger,
        approval_manager=_make_approval_manager(workspace, session_logger, console),
    )
    bottom_toolbar = CachedBottomToolbar(workspace)
    prompt_history = InMemoryHistory()
    session = _make_prompt_session(workspace, bottom_toolbar, prompt_history)
    command_router = CommandRouter(SYSTEM_COMMANDS)
    # One event loop for the whole session, so a cancelled request returns to
    # this prompt instead of ending the process (see _RequestRunner).
    global _REQUEST_RUNNER
    _REQUEST_RUNNER = _RequestRunner(console)
    # The pinned input line, the telemetry toolbar and the side dispatcher.
    # None on a pipe or a console that cannot host a prompt, and every caller
    # handles that: the turn runs identically either way.
    global _LIVE_CONSOLE
    _LIVE_CONSOLE = _build_live_console(workspace, console, prompt_history)
    _announce_live_console(console)
    if _LIVE_CONSOLE is not None:
        from shamsu.cli.tui import tui_enabled

        if tui_enabled():
            _start_frame(console, workspace)
    # Plan mode: `/plan` with no task arms this, and the NEXT natural prompt is
    # planned instead of executed. Deliberately per-session (not persisted): a
    # mode that silently survives a restart would plan when you meant to build.
    plan_mode = False

    while True:
        try:
            # Name the thread in the prompt. `/sessions current` existed, but
            # nobody runs it every turn, so which conversation you were in was
            # invisible - and after a restart silently forked a new session it
            # was the difference between "resumed" and "everything is gone".
            prompt_label = _session_prompt_label(session_logger)
            # A task queued mid-turn runs itself, here, instead of waiting for
            # someone to notice it and retype it. This is the point of the
            # split: "next, write the tests" was never a correction to the job
            # in flight, and delivering it as one made the model abandon what
            # it was doing.
            queued = _next_queued_task()
            frame = active_frame()
            if queued:
                console.print(f"[dim]starting queued task:[/dim] {queued}")
                raw_input_text = queued
            elif frame is not None:
                # The frame owns the terminal, so the prompt comes from its
                # input box. Same box the turn steers through - idle it is the
                # next request, mid-turn it is a correction.
                raw_input_text = frame.read_line()
            elif session is None:
                raw_input_text = input(prompt_label)
            else:
                raw_input_text = session.prompt([("class:prompt", prompt_label)])
        except EOFError:
            print("\nGoodbye.")
            break
        except KeyboardInterrupt:
            # Ctrl+C at an idle prompt clears the line; it does not quit. Ctrl+D
            # (EOF) and /exit are how you leave, which is the convention every
            # other shell the user is already in follows.
            console.print("[dim]Use /exit or Ctrl+D to leave.[/dim]")
            continue

        # Strip a stray leading BOM that piped stdin can prepend; it is
        # not whitespace, so .strip() alone leaves it and it would break slash
        # commands and pollute previews.
        user_input = raw_input_text.lstrip("\ufeff").strip()
        if not user_input:
            continue
        previous_user_prompt = session_logger.metadata.last_user_prompt
        logged_user_input = redact_remote_control_command(user_input)
        session_logger.log(
            "user.prompt",
            {"prompt": logged_user_input},
            "User submitted prompt",
            workflow_id="repl",
        )
        # Auto-name a still-placeholder session from its first meaningful,
        # natural-language prompt (slash commands never name a session).
        if not user_input.startswith("/"):
            session_manager.maybe_auto_title(session_logger, user_input)
        # A pending clarification question takes priority: interpret this reply
        # as its answer instead of routing it as a brand-new prompt. A slash
        # command clearly changes topic, so we let it clear the question below.
        if not user_input.startswith("/"):
            pending_question = session_logger.get_pending_question()
            if pending_question.get("question"):
                rewritten = _resolve_pending_question(
                    pending_question, user_input, workspace, console, session_logger
                )
                if rewritten is None:
                    # Declined/cancelled: a plan paused on this question must not
                    # linger and silently resume on some later, unrelated prompt.
                    _take_paused_plan(session_logger)
                    continue
                # If a plan stopped on that question, the answer resumes the plan
                # rather than starting an unrelated new request (gap J5).
                paused_plan = _take_paused_plan(session_logger)
                if paused_plan is not None:
                    ledger = start_run(workspace, user_input, session_logger=session_logger)
                    set_current_run(ledger)
                    try:
                        _run_request(
                            _resume_paused_plan(
                                paused_plan, rewritten, workspace, console, session_logger
                            )
                        )
                    except Exception as exc:
                        ledger.fail(str(exc))
                        clear_current_run()
                        _report_request_error(exc, console, session_logger)
                        continue
                    _finish_current_run(workspace, ledger)
                    clear_current_run()
                    continue
                user_input = rewritten
            else:
                continuation_message = _continuation_clarification(user_input, previous_user_prompt)
                if continuation_message is not None:
                    console.print(f"[yellow]{continuation_message}[/yellow]")
                    _log_assistant_message(
                        session_logger, continuation_message, workflow_id="clarification"
                    )
                    continue
        elif session_logger.get_pending_question().get("question"):
            # Topic change via slash command: drop the stale pending question,
            # and any plan paused on it - otherwise the plan would sit armed and
            # resume off some later, unrelated answer.
            session_logger.clear_pending_question()
            _take_paused_plan(session_logger)
        if user_input.startswith("/"):
            route = command_router.route(user_input)
            if not route.valid:
                console.print(f"[red]{route.error}[/red]")
                if route.suggestions:
                    console.print("Did you mean: " + ", ".join(route.suggestions))
                continue
            normalized_input = route.normalized
        else:
            normalized_input = _normalize_command_input(user_input)
        lowered_input = normalized_input.lower()
        if not _memory_command_allowed(lowered_input):
            # Degraded, not hard-blocking: when Graphiti isn't set up for this
            # workspace, fall back to the local SQLite memory store so editing,
            # QA, and PRD builds still work instead of every prompt hitting a
            # "run /memory setup" wall. The startup banner already warned once;
            # only a hard rejection (e.g. a non-local URI) still stops here.
            memory_gate = MemoryService(workspace).ensure_ready_degraded()
            if not memory_gate.allowed:
                console.print(
                    Panel(
                        memory_gate.reason or REQUIRED_MEMORY_MESSAGE,
                        title="Graphiti Memory Required",
                        border_style="red",
                    )
                )
                continue
        if lowered_input in {"exit", "quit"}:
            print("Goodbye.")
            break
        if lowered_input == "help":
            _print_help(console)
            continue
        if lowered_input == "remote_control" or lowered_input.startswith("remote_control "):
            handle_remote_control_command(normalized_input, workspace, console)
            continue
        if lowered_input == "web" or lowered_input.startswith("web "):
            from shamsu.webui.local import handle_web_command

            handle_web_command(normalized_input, workspace, console)
            continue
        if lowered_input in {"approve", "deny"} or lowered_input.startswith(
            ("approve ", "deny ")
        ):
            _handle_approval_command(normalized_input, console)
            continue
        if lowered_input == "doctor":
            _handle_doctor(workspace, console)
            continue
        if lowered_input.startswith("memory"):
            _handle_memory(normalized_input, workspace, console, session_logger=session_logger)
            continue
        if lowered_input.startswith("abstract"):
            _handle_abstract(normalized_input, workspace, console)
            continue
        if lowered_input.startswith("diagnostics"):
            _handle_diagnostics(normalized_input, workspace, console)
            continue
        if lowered_input.startswith("parse-prd "):
            with console.status(_thinking_status_for_input(user_input), spinner="dots"):
                _handle_parse_prd(normalized_input, workspace, console)
            continue
        if lowered_input.startswith("plan-prd "):
            _handle_plan_prd(normalized_input, workspace, console, session_logger=session_logger)
            continue
        if lowered_input == "proceed":
            if not _resolve_proceed(workspace, console, session_logger):
                console.print(
                    "[yellow]Nothing to proceed - make a plan first with `plan <task>`.[/yellow]"
                )
            continue
        if lowered_input in _PLAN_MODE_OFF_COMMANDS:
            if plan_mode:
                plan_mode = False
                bottom_toolbar.set_plan_mode(False)
                console.print("[dim]Plan mode off.[/dim]")
            else:
                console.print("[dim]Plan mode is already off.[/dim]")
            continue
        if plan_mode and not user_input.startswith("/"):
            # Armed by a bare `/plan`: this prompt is the task to plan, whatever
            # it looks like. Slash commands still run normally (checked above),
            # so /help, /exit and friends keep working inside plan mode.
            # One plan per arming: a plan is now pending `proceed`, so drop back
            # to normal mode rather than planning every subsequent prompt.
            plan_mode = False
            bottom_toolbar.set_plan_mode(False)
            _run_plan_with_ledger(normalized_input, user_input, workspace, console, session_logger)
            continue
        if lowered_input == "plan" or lowered_input.startswith("plan "):
            # `/plan <task>` plans that task right away. Bare `/plan` turns plan
            # MODE on instead, so the task can be typed as the next prompt -
            # bare `/plan` used to just print a usage error.
            _, _, plan_task = normalized_input.partition(" ")
            if not plan_task.strip():
                plan_mode = True
                bottom_toolbar.set_plan_mode(True)
                _print_plan_mode_banner(console)
                continue
            plan_mode = False
            bottom_toolbar.set_plan_mode(False)
            _run_plan_with_ledger(plan_task, user_input, workspace, console, session_logger)
            continue
        if _looks_like_plan_request(lowered_input):
            # "make me a plan to add auth" in ordinary chat. The whole sentence
            # is the task: the planner reads it better than a stripped fragment.
            plan_mode = False
            bottom_toolbar.set_plan_mode(False)
            _run_plan_with_ledger(normalized_input, user_input, workspace, console, session_logger)
            continue
        if lowered_input.startswith("generate-django "):
            _handle_generate_django(
                normalized_input, workspace, console, session_logger=session_logger
            )
            continue
        if lowered_input.startswith("generate-prd "):
            with _keep_session_alive(console, session_logger):
                _run_request(
                    _handle_generate_prd(normalized_input, workspace, console, session_logger)
                )
            continue
        if lowered_input.startswith("models"):
            _handle_models(normalized_input, console, workspace)
            continue
        if lowered_input.startswith("web "):
            with _keep_session_alive(console, session_logger):
                _handle_web(
                    normalized_input,
                    console,
                    web_tool,
                    _make_llm_manager(session_logger, console, workspace),
                )
            continue
        if lowered_input.startswith("browse "):
            _handle_browse(normalized_input, console, browser_tool)
            continue
        if lowered_input.startswith("django"):
            if lowered_input.startswith("django fix-tests"):
                with _keep_session_alive(console, session_logger):
                    _run_request(
                        _handle_django_fix_tests(
                            normalized_input, workspace, console, session_logger
                        )
                    )
            else:
                _handle_django(normalized_input, workspace, console, session_logger=session_logger)
            continue
        if lowered_input.startswith("clear"):
            _handle_clear(session_logger, console)
            continue
        if lowered_input.startswith("compact"):
            _handle_compact(normalized_input, session_logger, console)
            continue
        if lowered_input.startswith("sessions"):
            with console.status(_thinking_status_for_input(user_input), spinner="dots"):
                session_logger = _handle_sessions(
                    normalized_input, session_manager, session_logger, console
                )
                web_tool.session_logger = session_logger
                browser_tool.session_logger = session_logger
            continue
        if lowered_input.startswith("permissions"):
            _handle_permissions(normalized_input, workspace, console)
            continue
        if lowered_input == "skills" or lowered_input.startswith("skills "):
            handle_skills_command(normalized_input, workspace, console)
            continue
        if lowered_input == "mcp" or lowered_input.startswith("mcp "):
            from shamsu.mcp.cli import handle_mcp_command

            handle_mcp_command(normalized_input, workspace, console, session_logger)
            continue
        if lowered_input.startswith("milestones"):
            _handle_milestones(normalized_input, workspace, console)
            continue
        if lowered_input.startswith("taskmaster"):
            _handle_taskmaster(normalized_input, workspace, console)
            continue
        if lowered_input.startswith("prd "):
            # Parsing/reparsing calls Taskmaster and the local model, so it
            # gets its own ActionLedger run - same reasoning as /tasks
            # execute|continue below (Taskmaster.md section 12).
            ledger = start_run(workspace, user_input, session_logger=session_logger)
            set_current_run(ledger)
            try:
                _handle_prd_command(normalized_input, workspace, console)
            except Exception as exc:
                ledger.fail(str(exc))
                clear_current_run()
                _report_request_error(exc, console, session_logger)
                continue
            _finish_current_run(workspace, ledger)
            clear_current_run()
            continue
        if lowered_input.startswith("context"):
            _handle_context(normalized_input, workspace, console)
            continue
        if lowered_input == "set" or lowered_input.startswith("set "):
            _handle_set(normalized_input, console)
            continue
        if lowered_input == "processes" or lowered_input.startswith("processes "):
            _handle_processes(normalized_input, workspace, console)
            continue
        if lowered_input == "queue" or lowered_input.startswith("queue "):
            _handle_queue(f"/{normalized_input}", console)
            continue
        if lowered_input == "tui" or lowered_input.startswith("tui "):
            _handle_tui(normalized_input, console, workspace)
            continue
        if lowered_input == "tasks" or lowered_input.startswith("tasks "):
            _tasks_tokens = lowered_input.split(maxsplit=2)
            if len(_tasks_tokens) > 1 and _tasks_tokens[1] in {"execute", "continue"}:
                search, _ = _build_search_agent(workspace, session_logger)
                llm = _make_llm_manager(session_logger, console, workspace)
                # Task execution goes through model calls, Codebase-Memory
                # queries, and PatchEngine mutations just like the natural-
                # language fallback path below - it needs the same active
                # ActionLedger run so those get recorded (see Taskmaster.md
                # section 12), not just its own `.shamsu/taskmaster/` bookkeeping.
                ledger = start_run(workspace, user_input, session_logger=session_logger)
                set_current_run(ledger)
                try:
                    _run_request(
                        _handle_tasks_execute(
                            normalized_input,
                            workspace,
                            console,
                            search,
                            llm,
                            session_logger=session_logger,
                        )
                    )
                except Exception as exc:
                    ledger.fail(str(exc))
                    clear_current_run()
                    _report_request_error(exc, console, session_logger)
                    continue
                _finish_current_run(workspace, ledger)
                clear_current_run()
            else:
                _handle_tasks(normalized_input, workspace, console)
            continue
        if lowered_input.startswith("autonomy"):
            _handle_autonomy(normalized_input, workspace, console)
            bottom_toolbar.refresh()
            continue
        if lowered_input.startswith("trace"):
            _handle_trace(normalized_input, workspace, console)
            continue
        if lowered_input == "debug" or lowered_input.startswith("debug "):
            _handle_debug(normalized_input, workspace, console)
            continue
        if lowered_input == "audit-log" or lowered_input.startswith("audit-log "):
            _handle_audit_log(normalized_input, workspace, console, session_logger=session_logger)
            continue
        if lowered_input.startswith("diagnostics"):
            _handle_diagnostics(normalized_input, workspace, console)
            continue
        if lowered_input == "undo":
            _handle_undo(workspace, console, session_logger=session_logger)
            continue
        if lowered_input.startswith("patch"):
            _handle_patch(normalized_input, workspace, console, session_logger=session_logger)
            continue
        # Checked before "log": /logs is the signpost to the log files on disk,
        # /log tails this session's event stream. Two different things.
        if lowered_input == "logs" or lowered_input.startswith("logs "):
            _handle_logs(normalized_input, workspace, console)
            continue
        if lowered_input == "log" or lowered_input.startswith("log "):
            with console.status(_thinking_status_for_input(user_input), spinner="dots"):
                _handle_log(normalized_input, session_logger, console)
            continue
        if lowered_input == "runs" or lowered_input.startswith("runs "):
            _handle_runs(normalized_input, workspace, console)
            continue
        _run_tokens = lowered_input.split(maxsplit=2)
        if lowered_input == "run" or (
            lowered_input.startswith("run ")
            and len(_run_tokens) > 1
            and _run_tokens[1] in _RUN_SUBCOMMANDS
        ):
            # "run" is also an ordinary English verb ("run the tests"), so only
            # claim it here when the next token is a recognized /run subcommand -
            # everything else falls through to the normal agent request path.
            _handle_run(normalized_input, workspace, console)
            continue

        # Follow-up resolution against a stored pending action: a bare
        # "yes"/"no"/"do it" resolves the prior action instead of entering the
        # model/tool loop as a fresh, context-free prompt. Dispatching a
        # confirmed action still passes through the normal approval gates, so
        # this never bypasses safety.
        dispatch_input = user_input
        pending_action = session_logger.get_pending_action()
        if pending_action.get("awaiting") == "prd_plan_selection":
            if is_negative(user_input):
                session_logger.clear_pending_action()
                console.print("[yellow]Cancelled the pending PRD plan execution.[/yellow]")
                continue
            if _looks_like_prd_slice_execution_reply(user_input):
                session_logger.clear_pending_action()
                ledger = start_run(workspace, user_input, session_logger=session_logger)
                set_current_run(ledger)
                try:
                    _run_request(
                        _execute_pending_prd_plan(
                            pending_action,
                            user_input,
                            workspace,
                            console,
                            session_logger,
                        )
                    )
                except Exception as exc:
                    ledger.fail(str(exc))
                    clear_current_run()
                    _report_request_error(exc, console, session_logger)
                    continue
                _finish_current_run(workspace, ledger)
                clear_current_run()
                continue
            # The user may be asking a side question while a PRD plan is pending.
            # Leave it armed unless they explicitly start, continue, run all, or cancel.
        if pending_action.get("awaiting") == "plan_continue":
            if is_negative(user_input):
                session_logger.clear_pending_action()
                console.print("[yellow]Cancelled the remaining plan steps.[/yellow]")
                continue
            if is_affirmative(user_input) or _looks_like_follow_plan(user_input) or _plan_autonomous_execution_requested(user_input):
                session_logger.clear_pending_action()
                ledger = start_run(workspace, user_input, session_logger=session_logger)
                set_current_run(ledger)
                try:
                    _run_request(
                        _execute_pending_plan(
                            pending_action,
                            workspace,
                            console,
                            session_logger,
                            run_all=(
                                is_long_running_enabled(workspace)
                                or _plan_autonomous_execution_requested(user_input)
                            ),
                        )
                    )
                except Exception as exc:
                    ledger.fail(str(exc))
                    clear_current_run()
                    _report_request_error(exc, console, session_logger)
                    continue
                _finish_current_run(workspace, ledger)
                clear_current_run()
                continue
            # The user may be asking a side question while plan steps remain.
        if pending_action.get("awaiting") == "plan_approval":
            # A plan is awaiting the user's go-ahead: "proceed"/"follow the plan"
            # executes it step by step; "no" discards it (the file is kept).
            if is_negative(user_input):
                session_logger.clear_pending_action()
                console.print(
                    "[yellow]Discarded the pending plan. The plan file is kept under .shamsu/plans/.[/yellow]"
                )
                continue
            if is_affirmative(user_input) or _looks_like_follow_plan(user_input) or _plan_autonomous_execution_requested(user_input):
                session_logger.clear_pending_action()
                ledger = start_run(workspace, user_input, session_logger=session_logger)
                set_current_run(ledger)
                try:
                    _run_request(
                        _execute_pending_plan(
                            pending_action,
                            workspace,
                            console,
                            session_logger,
                            run_all=(
                                is_long_running_enabled(workspace)
                                or _plan_autonomous_execution_requested(user_input)
                            ),
                        )
                    )
                except Exception as exc:
                    ledger.fail(str(exc))
                    clear_current_run()
                    _report_request_error(exc, console, session_logger)
                    continue
                _finish_current_run(workspace, ledger)
                clear_current_run()
                continue
            # Neither approval nor rejection: leave the plan pending and answer the
            # message normally (the user may be asking something else meanwhile).
        if pending_action:
            if is_negative(user_input):
                session_logger.clear_pending_action()
                console.print("[yellow]Cancelled the pending action.[/yellow]")
                continue
            if is_affirmative(user_input) and pending_action.get("awaiting") == "confirmation":
                origin = str(pending_action.get("created_from_prompt", "")).strip()
                session_logger.clear_pending_action()
                if origin:
                    dispatch_input = f"{origin}\n\n[User confirmed: proceed with this request.]"
                console.print("[dim]Resolving your confirmation against the pending action.[/dim]")

        ledger = start_run(workspace, dispatch_input, session_logger=session_logger)
        set_current_run(ledger)
        try:
            completed = _dispatch_turn(
                dispatch_input,
                workspace,
                console,
                web_tool,
                browser_tool,
                previous_user_prompt=previous_user_prompt,
                session_logger=session_logger,
                user_input=user_input,
            )
        except Exception as exc:
            ledger.fail(str(exc))
            clear_current_run()
            _report_request_error(exc, console, session_logger)
            continue
        if not completed:
            # Record the interrupt on the run itself, so a cancelled turn reads
            # as cancelled rather than as whatever partial evidence it left.
            with contextlib.suppress(Exception):
                ledger.log_run_cancelled()
        _finish_current_run(workspace, ledger)
        clear_current_run()

    _stop_frame(console)
    flush_memory_queues()
    browser_tool.close()
    if _REQUEST_RUNNER is not None:
        _REQUEST_RUNNER.close()


if __name__ == "__main__":
    main()
