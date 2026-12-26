from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from shamsu.runtime.task_state import (
    CorruptRuntimeState,
    RuntimeStateStore,
)


def test_missing_task_returns_none(tmp_path: Path):
    assert RuntimeStateStore(tmp_path).load_task("missing") is None


def test_corrupt_task_without_recovery_can_raise(tmp_path: Path):
    store = RuntimeStateStore(tmp_path)
    with sqlite3.connect(store.db_path) as conn:
        conn.execute(
            """
            INSERT INTO tasks (
                task_id, run_id, status, current_phase, current_step_id,
                updated_at, last_checkpoint, payload
            )
            VALUES ('corrupt', 'run', 'running', 'running', '', '', '', ?)
            """,
            ("{not-json",),
        )

    assert store.load_task("corrupt") is None
    with pytest.raises(CorruptRuntimeState):
        store.load_task("corrupt", recover=False)
