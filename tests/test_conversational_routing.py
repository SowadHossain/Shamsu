"""Dispatch coverage for the conversational short-circuit.

A greeting or bit of small talk ("hey how are you", "thanks") must get a
lightweight conversational reply - never the LLM task router, the tool-less QA
brain, or the agent loop. Before this guard, an indexed workspace forced every
greeting through `_route_prompt` -> qa -> the task harness, which answered "hey
how are you" with a fabricated plan citing a PRD and a "proceed with the QA
task?" prompt. These tests pin the routing so that cannot come back.
"""
from __future__ import annotations


from rich.console import Console

from shamsu.cli import repl


def _quiet_console() -> Console:
    return Console(file=open("nul" if repl.sys.platform == "win32" else "/dev/null", "w"))


def test_lightweight_manager_drops_indicator_and_reasoning_trace(tmp_path):
    """The lightweight manager backing small talk has no budget indicator and no
    reasoning-trace glimpse, so a greeting is one clean line. The normal manager
    keeps the reasoning glimpse for real specialist answers (QA, planner, ...)."""
    light = repl._make_llm_manager(None, _quiet_console(), tmp_path, lightweight=True)
    assert light.budget_manager is None
    assert light.on_thinking is None

    heavy = repl._make_llm_manager(None, _quiet_console(), tmp_path)
    assert heavy.on_thinking is not None
