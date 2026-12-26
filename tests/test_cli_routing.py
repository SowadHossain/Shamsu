from __future__ import annotations

import asyncio
from io import StringIO
from pathlib import Path

from rich.console import Console

from shamsu.cli import repl
from shamsu.tools.django import DjangoCommandResult, DjangoSetupResult
from shamsu.types import ContextPack, LLMResponse, TestRunResult as ShamsuTestRunResult


class FakeLLM:
    async def route(self, prompt: str, project_summary: str):
        raise RuntimeError("router offline")

    async def run_specialist(self, specialist: str, pack: ContextPack) -> LLMResponse:
        return LLMResponse(raw="", model_used="fake")


def _console_output() -> tuple[Console, StringIO]:
    output = StringIO()
    return Console(file=output, force_terminal=False, width=120), output


def test_forced_decision_routes_explicit_commands():
    decision = repl._forced_decision("fix Traceback here")

    assert decision is not None
    assert decision.intent == "bug_fix"
    assert decision.confidence == 1.0


def test_keyword_decision_routes_common_agent_prompts():
    assert repl._keyword_decision("write tests for parser").intent == "test_gen"
    assert repl._keyword_decision("audit this for security issues").intent == "audit"
    assert repl._keyword_decision("update the README").intent == "doc_gen"
    assert repl._keyword_decision("change the banner").intent == "code_edit"
    assert repl._keyword_decision("how does auth work?").intent == "qa"


def test_route_prompt_falls_back_to_keyword_router_when_llm_is_down():
    decision = asyncio.run(repl._route_prompt("write tests for parser", FakeLLM()))

    assert decision.intent == "test_gen"
    assert decision.confidence == 0.35


def test_django_setup_command_prints_runner_result(monkeypatch, tmp_path):
    console, output = _console_output()
    project = tmp_path / "generated"
    project.mkdir()

    class FakeDjangoSetupRunner:
        def __init__(self, workspace_root: Path, session_logger=None) -> None:
            assert workspace_root == tmp_path
            assert session_logger is None

        def run(self, project_dir: str) -> DjangoSetupResult:
            assert project_dir == "generated"
            return DjangoSetupResult(
                project_cwd=project,
                commands=[
                    DjangoCommandResult(
                        step="install_requirements",
                        command="pip install -r requirements.txt",
                        cwd=project,
                        exit_code=0,
                        stdout="installed",
                    )
                ],
            )

    monkeypatch.setattr(repl, "DjangoSetupRunner", FakeDjangoSetupRunner)

    repl._handle_django("django setup generated", tmp_path, console)

    rendered = output.getvalue()
    assert "Django Setup" in rendered
    assert "install_requirements" in rendered
    assert "dependencies installed" in rendered


def test_django_test_command_prints_runner_result(monkeypatch, tmp_path):
    console, output = _console_output()

    class FakeDjangoTestRunner:
        def __init__(self, workspace_root: Path, session_logger=None) -> None:
            assert workspace_root == tmp_path
            assert session_logger is None

        def run(self, project_dir: str) -> ShamsuTestRunResult:
            assert project_dir == "generated"
            return ShamsuTestRunResult(passed=3, failed=0, raw_output="OK")

    monkeypatch.setattr(repl, "DjangoTestRunner", FakeDjangoTestRunner)

    repl._handle_django("django test generated", tmp_path, console)

    rendered = output.getvalue()
    assert "Django Tests" in rendered
    assert "3" in rendered
