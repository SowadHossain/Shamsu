from __future__ import annotations

from pathlib import Path


from shamsu.plans.contracts import TaskContract, request_scope_expansion
from shamsu.tools.agent_tools import AgentToolRegistry
from shamsu.types import ToolResult


def _contract(**overrides) -> TaskContract:
    data = {
        "task_id": "task-001",
        "run_id": "plan-001",
        "objective": "Modify game.py",
        "allowed_write_paths": ["game.py"],
        "expected_write_paths": ["game.py"],
        "planner_proposed_files": ["game.py"],
        "acceptance_criteria": ["score increments on asteroid collision"],
        "verification_requirements": ["python -m py_compile game.py"],
    }
    data.update(overrides)
    return TaskContract(**data)


def test_allowed_write_scope_blocks_unlisted_file(tmp_path: Path):
    (tmp_path / "game.py").write_text("SCORE = 0\n", encoding="utf-8")
    registry = AgentToolRegistry(tmp_path, approval_func=lambda _request: True)
    registry.set_allowed_write_paths(["game.py"])

    allowed = registry.write_file("game.py", "SCORE = 1\n", overwrite=True)
    blocked = registry.write_file("backend/core/forms.py", "class F: pass\n", overwrite=True)

    assert allowed.ok is True
    assert blocked.ok is False
    assert blocked.data["out_of_contract_write"] is True
    assert not (tmp_path / "backend" / "core" / "forms.py").exists()


def test_multiple_allowed_files_work_and_third_file_is_rejected(tmp_path: Path):
    (tmp_path / "game.py").write_text("SCORE = 0\n", encoding="utf-8")
    (tmp_path / "bullet.py").write_text("class Bullet: pass\n", encoding="utf-8")
    registry = AgentToolRegistry(tmp_path, approval_func=lambda _request: True)
    registry.set_allowed_write_paths(["game.py", "bullet.py"])

    assert registry.write_file("game.py", "SCORE = 1\n", overwrite=True).ok is True
    assert registry.write_file("bullet.py", "class Bullet:\n    speed = 2\n", overwrite=True).ok is True
    blocked = registry.write_file("asteroid.py", "class Asteroid: pass\n", overwrite=True)

    assert blocked.ok is False
    assert not (tmp_path / "asteroid.py").exists()


def test_scope_expansion_explicitly_updates_contract(tmp_path: Path):
    contract = _contract()

    result = request_scope_expansion(contract, tmp_path, "collision.py", "existing collision helpers live here")

    assert result.ok is True
    assert "collision.py" in result.contract.allowed_write_paths
    assert result.contract.file_selection_rationale[-1].source == "scope_expansion"


def test_scope_expansion_rejects_missing_reason(tmp_path: Path):
    contract = _contract()

    result = request_scope_expansion(contract, tmp_path, "collision.py", "")

    assert result.ok is False
    assert "collision.py" not in result.contract.allowed_write_paths


def test_scope_expansion_tool_uses_registered_handler(tmp_path: Path):
    contract = _contract()
    registry = AgentToolRegistry(tmp_path, approval_func=lambda _request: True)

    def handler(filepath: str, reason: str) -> ToolResult:
        expanded = request_scope_expansion(contract, tmp_path, filepath, reason)
        return ToolResult(expanded.ok, expanded.message, {"allowed": expanded.contract.allowed_write_paths})

    registry.set_scope_expansion_handler(handler)

    result = registry.execute(
        "request_scope_expansion",
        {"filepath": "collision.py", "reason": "collision helper belongs here"},
    )

    assert result.ok is True
    assert "collision.py" in result.data["allowed"]
