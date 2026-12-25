from __future__ import annotations

from shamsu.tasks.state import create_task, list_task_ids, save_task
from shamsu.types import TaskStep, TaskStepStatus


def _steps(phase: str = "default") -> list[TaskStep]:
    return [
        TaskStep(id=1, description="write models", type="file_create", phase=phase),
        TaskStep(id=2, description="write views", type="file_create", depends_on=[1], phase=phase),
    ]


def test_fresh_task_has_deterministic_pending_steps():
    task = create_task("build a todo app", _steps())

    assert task.phase == "default"
    assert all(step.status == TaskStepStatus.PENDING for step in task.steps)
    assert task.blocked_steps == []


def test_list_task_ids_returns_saved_tasks(tmp_path):
    first = create_task("first request", _steps())
    second = create_task("second request", _steps())
    save_task(first, tmp_path)
    save_task(second, tmp_path)

    ids = list_task_ids(tmp_path)

    assert sorted(ids) == sorted([first.task_id, second.task_id])
