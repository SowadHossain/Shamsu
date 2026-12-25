"""Workspace-local, general-purpose multi-milestone task tracker.

Generalizes the pattern already proven in prd/state.py's Django-specific
GenerationState to any long-running, multi-phase task, per
REQUIREMENTS.md section 20 ("Long-Running Task Support"): phases, blocked
steps with a reason (distinct from a transient FAILED step worth retrying),
files touched, commands run, test results, and a next_action hint.

This is additive, not a replacement for prd/state.py's GenerationState —
the Django pipeline keeps its own state file. generation_state_to_milestone_task
in this module projects that state into a MilestoneTask for unified
`/tasks` visibility without changing how the Django pipeline itself works.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from shamsu.safety.sandbox import Sandbox
from shamsu.types import TaskStep, TaskStepStatus, TestFailure, TestRunResult

TASKS_DIRNAME = "tasks"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class MilestoneTask:
    task_id: str
    user_request: str
    steps: list[TaskStep]
    phase: str = "default"
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    files_created: list[str] = field(default_factory=list)
    files_edited: list[str] = field(default_factory=list)
    commands_executed: list[dict] = field(default_factory=list)
    test_results: list[TestRunResult] = field(default_factory=list)
    next_action: str = ""

    @property
    def blocked_steps(self) -> list[TaskStep]:
        return [step for step in self.steps if step.status == TaskStepStatus.BLOCKED]

def tasks_dir(workspace: Path) -> Path:
    directory = Sandbox(workspace).validate(Path(".shamsu") / TASKS_DIRNAME)
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def task_path(workspace: Path, task_id: str) -> Path:
    return tasks_dir(workspace) / f"{task_id}.json"


def create_task(user_request: str, steps: list[TaskStep], phase: str = "default") -> MilestoneTask:
    return MilestoneTask(
        task_id=f"task-{uuid.uuid4().hex[:12]}",
        user_request=user_request,
        steps=steps,
        phase=phase,
    )


def save_task(task: MilestoneTask, workspace: Path) -> Path:
    path = task_path(workspace, task.task_id)
    task.updated_at = _now()
    path.write_text(json.dumps(_task_to_dict(task), indent=2), encoding="utf-8")
    return path


def load_task(workspace: Path, task_id: str) -> MilestoneTask:
    path = task_path(workspace, task_id)
    return _task_from_dict(json.loads(path.read_text(encoding="utf-8")))


def list_task_ids(workspace: Path) -> list[str]:
    directory = tasks_dir(workspace)
    return sorted(p.stem for p in directory.glob("*.json"))


def _task_to_dict(task: MilestoneTask) -> dict:
    data = asdict(task)
    for step in data["steps"]:
        status = step["status"]
        step["status"] = status.value if hasattr(status, "value") else str(status)
    return data


def _task_from_dict(data: dict) -> MilestoneTask:
    steps = [
        TaskStep(
            id=step["id"],
            description=step["description"],
            type=step["type"],
            specialist=step.get("specialist", "coder"),
            status=TaskStepStatus(step.get("status", TaskStepStatus.PENDING)),
            depends_on=step.get("depends_on", []),
            target_file=step.get("target_file"),
            result=step.get("result"),
            error=step.get("error"),
            phase=step.get("phase", "default"),
        )
        for step in data["steps"]
    ]
    test_results = [
        TestRunResult(
            passed=result["passed"],
            failed=result["failed"],
            failures=[TestFailure(**failure) for failure in result.get("failures", [])],
            raw_output=result.get("raw_output", ""),
        )
        for result in data.get("test_results", [])
    ]
    return MilestoneTask(
        task_id=data["task_id"],
        user_request=data["user_request"],
        steps=steps,
        phase=data.get("phase", "default"),
        created_at=data.get("created_at", _now()),
        updated_at=data.get("updated_at", _now()),
        files_created=data.get("files_created", []),
        files_edited=data.get("files_edited", []),
        commands_executed=data.get("commands_executed", []),
        test_results=test_results,
        next_action=data.get("next_action", ""),
    )
