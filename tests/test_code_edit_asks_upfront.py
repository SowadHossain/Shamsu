"""Gap J1 (code-edit half): the mutating workflows computed the planner's
"this needs the user's decision" verdict and silently ignored it - only the
chat loop ever acted on it. CodeEditWorkflow now stops BEFORE generating a
diff against a guess, and the REPL turns that into the same cross-turn
pending question every other ask uses.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path


from shamsu.agents.code_edit_workflow import CodeEditWorkflow
from shamsu.types import LLMResponse


class _DecidingLLM:
    """Free-text planner + a decision call that says: ask the user."""

    def __init__(self, needs_input: bool) -> None:
        self._needs_input = needs_input
        self.coder_calls = 0

    async def run_specialist(self, specialist, pack):  # noqa: ANN001
        if specialist == "coder":
            self.coder_calls += 1
            return LLMResponse(raw="--- a/x.py\n+++ b/x.py\n", model_used="fake")
        return LLMResponse(raw="short plan", model_used="fake")

    async def generate_structured(self, role, system, prompt, schema, **kwargs):  # noqa: ANN001
        return json.dumps(
            {
                "needs_input": self._needs_input,
                "question": "Sessions or JWT?",
                "options": [{"label": "Sessions"}, {"label": "JWT"}],
            }
        )


class _NoHitsSearch:
    def search(self, query, top_k=8, boost_paths=None):  # noqa: ANN001
        return []


def test_workflow_stops_before_the_coder_when_a_decision_is_needed(tmp_path: Path):
    llm = _DecidingLLM(needs_input=True)
    result = asyncio.run(
        CodeEditWorkflow(tmp_path, search=_NoHitsSearch(), llm=llm).run("add auth")
    )

    assert result.needs_input is True
    assert result.question == "Sessions or JWT?"
    assert llm.coder_calls == 0, "no diff may be generated against a guess"
    assert result.applied is False


def test_workflow_proceeds_when_no_decision_is_needed(tmp_path: Path):
    from shamsu.patch.engine import PatchEngine
    from shamsu.safety.approval_manager import ApprovalManager

    llm = _DecidingLLM(needs_input=False)
    # Deny-all approvals: this test only asserts the CODER ran (i.e. the
    # decision gate let the work proceed), not that a patch applied - a real
    # approval prompt would block on stdin under pytest.
    engine = PatchEngine(tmp_path, approval_manager=ApprovalManager(lambda _r: False, None))
    result = asyncio.run(
        CodeEditWorkflow(tmp_path, search=_NoHitsSearch(), llm=llm, patch_engine=engine).run(
            "add JWT auth"
        )
    )

    assert result.needs_input is False
    # >= 1: a denied patch legitimately falls back to a second coder call
    # (full rewrite); the point here is only that the gate let work START.
    assert llm.coder_calls >= 1
