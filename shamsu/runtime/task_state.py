"""SQLite-backed runtime state for resumable production agent tasks.

This is the authoritative task execution state. Chat history, action-ledger
events, and Graphiti memories may help explain a run, but they are not the
source of truth for whether a task is running, cancelled, completed, or what
evidence and file changes have landed.
"""
from __future__ import annotations

import contextvars
import json
import sqlite3
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from shamsu.runtime.failures import FailureRecord, FailureType, make_error_signature, normalize_failure_type
from shamsu.safety.sandbox import Sandbox
from shamsu.types import RunStatus

RUNTIME_STATE_DB = "runtime-state.db"
SCHEMA_VERSION = 1


class RuntimeStateError(RuntimeError):
    pass


class InvalidStateTransition(RuntimeStateError):
    pass


class CorruptRuntimeState(RuntimeStateError):
    pass


class EvidenceType(str, Enum):
    FILE_CHANGED = "file_changed"
    GIT_DIFF_REVIEWED = "git_diff_reviewed"
    TEST_PASSED = "test_passed"
    TYPECHECK_PASSED = "typecheck_passed"
    LINT_PASSED = "lint_passed"
    BUILD_PASSED = "build_passed"
    SERVICE_HEALTHY = "service_healthy"
    MIGRATION_PASSED = "migration_passed"
    SMOKE_TEST_PASSED = "smoke_test_passed"


class EvidenceStatus(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    STALE = "stale"


class PlanStepStatus(str, Enum):
    PENDING = "pending"
    ACTIVE = "active"
    BLOCKED = "blocked"
    VERIFYING = "verifying"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RiskLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _json_default(value: Any) -> Any:
    if hasattr(value, "value"):
        return value.value
    return str(value)


def _dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=True, sort_keys=True, default=_json_default)


def _loads(raw: str, *, label: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as exc:
        raise CorruptRuntimeState(f"Corrupt {label}: {exc}") from exc
    if not isinstance(payload, dict):
        raise CorruptRuntimeState(f"Corrupt {label}: expected JSON object")
    return payload


@dataclass
class RunState:
    run_id: str
    status: RunStatus = RunStatus.CREATED
    task_ids: list[str] = field(default_factory=list)
    current_task_id: str = ""
    started_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)
    deadline_at: float | None = None
    last_checkpoint: str = ""


@dataclass
class EvidenceRecord:
    evidence_id: str
    task_id: str
    step_id: str
    evidence_type: EvidenceType
    source_tool: str
    timestamp: str = field(default_factory=_now)
    status: EvidenceStatus = EvidenceStatus.PASSED
    details: dict[str, Any] = field(default_factory=dict)
    related_files: list[str] = field(default_factory=list)
    related_command: str = ""
    exit_code: int | None = None
    checkpoint_id: str = ""


@dataclass
class PlanStep:
    step_id: str
    title: str
    goal: str
    inputs: list[str] = field(default_factory=list)
    expected_outputs: list[str] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    allowed_tools: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    required_evidence: list[str] = field(default_factory=list)
    risk_level: RiskLevel = RiskLevel.LOW
    approval_required: bool = False
    status: PlanStepStatus = PlanStepStatus.PENDING
    dependencies: list[str] = field(default_factory=list)


@dataclass
class ExecutionPlan:
    plan_id: str
    task_id: str
    run_id: str
    title: str
    summary: str
    steps: list[PlanStep]
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)

@dataclass
class TaskState:
    task_id: str
    run_id: str
    project_id: str
    user_request: str
    status: RunStatus = RunStatus.CREATED
    current_phase: str = "initialized"
    current_step_id: str = ""
    plan_id: str = ""
    action_count: int = 0
    repair_count: int = 0
    replan_count: int = 0
    changed_files: list[str] = field(default_factory=list)
    required_evidence: list[str] = field(default_factory=list)
    collected_evidence: list[str] = field(default_factory=list)
    pending_approvals: list[dict[str, Any]] = field(default_factory=list)
    last_tool_call: dict[str, Any] = field(default_factory=dict)
    last_tool_result: dict[str, Any] = field(default_factory=dict)
    last_checkpoint: str = ""
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)


@dataclass(frozen=True)
class RuntimeTaskContext:
    store: "RuntimeStateStore"
    task_id: str


_CURRENT_TASK: contextvars.ContextVar[RuntimeTaskContext | None] = contextvars.ContextVar(
    "shamsu_runtime_task",
    default=None,
)


def current_task_context() -> RuntimeTaskContext | None:
    return _CURRENT_TASK.get()


class RuntimeStateStore:
    def __init__(self, workspace: Path, db_path: Path | None = None) -> None:
        self.workspace = Path(workspace).resolve()
        self.db_path = Path(db_path) if db_path is not None else self._default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _default_db_path(self) -> Path:
        return Sandbox(self.workspace).validate(Path(".shamsu") / RUNTIME_STATE_DB)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    current_phase TEXT NOT NULL,
                    current_step_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_checkpoint TEXT NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_runtime_tasks_run ON tasks(run_id)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS steps (
                    step_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY (task_id, step_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS repairs (
                    repair_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS evidence (
                    evidence_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    step_id TEXT NOT NULL,
                    evidence_type TEXT NOT NULL,
                    source_tool TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    status TEXT NOT NULL,
                    related_command TEXT NOT NULL,
                    exit_code INTEGER,
                    checkpoint_id TEXT NOT NULL,
                    signature TEXT NOT NULL UNIQUE,
                    payload TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_evidence_task_step ON evidence(task_id, step_id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS execution_plans (
                    plan_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_execution_plans_task ON execution_plans(task_id)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS failures (
                    task_id TEXT NOT NULL,
                    error_signature TEXT NOT NULL,
                    failure_type TEXT NOT NULL,
                    step_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    retry_count INTEGER NOT NULL,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY (task_id, error_signature)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_failures_task_type ON failures(task_id, failure_type)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS checkpoints (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    checkpoint_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    task_payload TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_checkpoints_task ON checkpoints(task_id, id)")
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def create_run(
        self,
        run_id: str,
        *,
        status: RunStatus = RunStatus.CREATED,
        deadline_at: float | None = None,
    ) -> RunState:
        state = RunState(run_id=run_id, status=status, deadline_at=deadline_at)
        self.save_run(state)
        return state

    def save_run(self, state: RunState) -> RunState:
        state.updated_at = _now()
        payload = _state_to_dict(state)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (run_id, status, started_at, updated_at, payload)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    status=excluded.status,
                    updated_at=excluded.updated_at,
                    payload=excluded.payload
                """,
                (
                    state.run_id,
                    state.status.value,
                    state.started_at,
                    state.updated_at,
                    _dumps(payload),
                ),
            )
        return state

    def load_run(self, run_id: str) -> RunState | None:
        with self._connect() as conn:
            row = conn.execute("SELECT payload FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        return _run_from_dict(_loads(row["payload"], label=f"run {run_id}"))

    def create_task(
        self,
        *,
        run_id: str,
        user_request: str,
        project_id: str = "",
        task_id: str | None = None,
        plan_id: str = "",
    ) -> TaskState:
        state = TaskState(
            task_id=task_id or _new_id("task"),
            run_id=run_id,
            project_id=project_id,
            user_request=user_request,
            plan_id=plan_id,
            status=RunStatus.CREATED,
            current_phase="initialized",
        )
        self.save_task(state, checkpoint_kind="task_initialized")
        run = self.load_run(run_id) or self.create_run(run_id)
        if state.task_id not in run.task_ids:
            run.task_ids.append(state.task_id)
        run.current_task_id = state.task_id
        run.last_checkpoint = state.last_checkpoint
        self.save_run(run)
        return state

    def load_task(self, task_id: str, *, recover: bool = True) -> TaskState | None:
        with self._connect() as conn:
            row = conn.execute("SELECT payload FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            return self.recover_latest_checkpoint(task_id) if recover else None
        try:
            return _task_from_dict(_loads(row["payload"], label=f"task {task_id}"))
        except CorruptRuntimeState:
            if recover:
                return self.recover_latest_checkpoint(task_id)
            raise

    def save_task(
        self,
        state: TaskState,
        *,
        checkpoint_kind: str | None = None,
        expected_previous: RunStatus | None = None,
        allow_completion: bool = False,
    ) -> TaskState:
        existing = self.load_task(state.task_id, recover=False)
        if state.status == RunStatus.COMPLETED and not allow_completion:
            raise InvalidStateTransition(
                "Task completion must go through request_task_complete()."
            )
        if existing is not None:
            if expected_previous is not None and existing.status != expected_previous:
                raise InvalidStateTransition(
                    f"Expected {expected_previous.value}, found {existing.status.value}"
                )
            _validate_transition(existing.status, state.status)
            if not state.created_at:
                state.created_at = existing.created_at
        state.updated_at = _now()
        if checkpoint_kind:
            state.last_checkpoint = f"{checkpoint_kind}:{state.updated_at}"
        payload = _state_to_dict(state)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, run_id, status, current_phase, current_step_id,
                    updated_at, last_checkpoint, payload
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    run_id=excluded.run_id,
                    status=excluded.status,
                    current_phase=excluded.current_phase,
                    current_step_id=excluded.current_step_id,
                    updated_at=excluded.updated_at,
                    last_checkpoint=excluded.last_checkpoint,
                    payload=excluded.payload
                """,
                (
                    state.task_id,
                    state.run_id,
                    state.status.value,
                    state.current_phase,
                    state.current_step_id,
                    state.updated_at,
                    state.last_checkpoint,
                    _dumps(payload),
                ),
            )
            if checkpoint_kind:
                conn.execute(
                    """
                    INSERT INTO checkpoints (
                        task_id, run_id, checkpoint_id, kind, created_at, task_payload
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        state.task_id,
                        state.run_id,
                        state.last_checkpoint,
                        checkpoint_kind,
                        state.updated_at,
                        _dumps(payload),
                    ),
                )
        return state

    def require_task(self, task_id: str) -> TaskState:
        state = self.load_task(task_id)
        if state is None:
            raise RuntimeStateError(f"Task state not found: {task_id}")
        return state

    def load_execution_plan(self, plan_id: str) -> ExecutionPlan | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload FROM execution_plans WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
        if row is None:
            return None
        return _execution_plan_from_dict(_loads(row["payload"], label=f"plan {plan_id}"))

    def load_task_plan(self, task_id: str) -> ExecutionPlan | None:
        state = self.load_task(task_id)
        if state is not None and state.plan_id:
            return self.load_execution_plan(state.plan_id)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT payload FROM execution_plans
                WHERE task_id = ?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (task_id,),
            ).fetchone()
        if row is None:
            return None
        return _execution_plan_from_dict(_loads(row["payload"], label=f"plan for {task_id}"))

    def list_evidence(
        self,
        task_id: str,
        *,
        step_id: str | None = None,
    ) -> list[EvidenceRecord]:
        sql = "SELECT payload FROM evidence WHERE task_id = ?"
        params: list[Any] = [task_id]
        if step_id is not None:
            sql += " AND step_id = ?"
            params.append(step_id)
        sql += " ORDER BY timestamp, evidence_id"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            _evidence_from_dict(_loads(row["payload"], label=f"evidence for {task_id}"))
            for row in rows
        ]

    def record_approval_requested(self, task_id: str, request: dict[str, Any]) -> TaskState:
        state = self.require_task(task_id)
        state.status = RunStatus.WAITING_FOR_APPROVAL
        state.current_phase = "approval"
        state.pending_approvals.append(request)
        return self.save_task(state, checkpoint_kind="approval_requested")

    def record_approval_resolved(self, task_id: str, approved: bool) -> TaskState:
        state = self.require_task(task_id)
        state.status = RunStatus.RUNNING
        state.current_phase = "running"
        if state.pending_approvals:
            state.pending_approvals[-1] = {
                **state.pending_approvals[-1],
                "approved": approved,
                "resolved_at": _now(),
            }
        return self.save_task(state, checkpoint_kind="approval_resolved")

    def record_failure(self, failure: FailureRecord) -> FailureRecord:
        failure.failure_type = normalize_failure_type(failure.failure_type)
        if not failure.error_signature:
            failure.error_signature = make_error_signature(
                failure.failure_type,
                action=failure.action,
                evidence=failure.evidence,
            )
        existing = self.load_failure(failure.task_id, failure.error_signature)
        if existing is not None:
            failure.first_seen = existing.first_seen
            failure.retry_count = existing.retry_count + 1
        payload = failure.to_dict()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO failures (
                    task_id, error_signature, failure_type, step_id, action,
                    retry_count, first_seen, last_seen, payload
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id, error_signature) DO UPDATE SET
                    failure_type=excluded.failure_type,
                    step_id=excluded.step_id,
                    action=excluded.action,
                    retry_count=excluded.retry_count,
                    last_seen=excluded.last_seen,
                    payload=excluded.payload
                """,
                (
                    failure.task_id,
                    failure.error_signature,
                    failure.failure_type.value,
                    failure.step_id,
                    failure.action,
                    failure.retry_count,
                    failure.first_seen,
                    failure.last_seen,
                    _dumps(payload),
                ),
            )
        return failure

    def load_failure(self, task_id: str, error_signature: str) -> FailureRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload FROM failures WHERE task_id = ? AND error_signature = ?",
                (task_id, error_signature),
            ).fetchone()
        if row is None:
            return None
        return _failure_from_dict(_loads(row["payload"], label=f"failure {error_signature}"))

    def list_failures(self, task_id: str, failure_type: FailureType | str | None = None) -> list[FailureRecord]:
        params: list[Any] = [task_id]
        where = "task_id = ?"
        if failure_type is not None:
            where += " AND failure_type = ?"
            params.append(normalize_failure_type(failure_type).value)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT payload FROM failures WHERE {where} ORDER BY last_seen DESC",
                params,
            ).fetchall()
        return [_failure_from_dict(_loads(row["payload"], label=f"failure for {task_id}")) for row in rows]

    def recover_latest_checkpoint(self, task_id: str) -> TaskState | None:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT task_payload FROM checkpoints
                WHERE task_id = ?
                ORDER BY id DESC
                """,
                (task_id,),
            ).fetchall()
        for row in rows:
            try:
                return _task_from_dict(_loads(row["task_payload"], label=f"checkpoint {task_id}"))
            except CorruptRuntimeState:
                continue
        return None

def _validate_transition(previous: RunStatus, next_status: RunStatus) -> None:
    if previous == next_status:
        return
    allowed = {
        RunStatus.CREATED: {
            RunStatus.RUNNING,
            RunStatus.WAITING_FOR_APPROVAL,
            RunStatus.CANCELLED,
            RunStatus.TIMED_OUT,
            RunStatus.FAILED,
        },
        RunStatus.QUEUED: {RunStatus.RUNNING, RunStatus.CANCELLED, RunStatus.FAILED},
        RunStatus.RUNNING: {
            RunStatus.WAITING_FOR_APPROVAL,
            RunStatus.CANCELLING,
            RunStatus.CANCELLED,
            RunStatus.TIMED_OUT,
            RunStatus.FAILED,
            RunStatus.COMPLETED,
        },
        RunStatus.WAITING_FOR_APPROVAL: {
            RunStatus.RUNNING,
            RunStatus.CANCELLING,
            RunStatus.CANCELLED,
            RunStatus.TIMED_OUT,
            RunStatus.FAILED,
        },
        RunStatus.CANCELLING: {RunStatus.CANCELLED, RunStatus.FAILED},
        RunStatus.CANCELLED: set(),
        RunStatus.TIMED_OUT: set(),
        RunStatus.FAILED: set(),
        RunStatus.COMPLETED: set(),
    }
    if next_status not in allowed.get(previous, set()):
        raise InvalidStateTransition(
            f"Invalid task transition: {previous.value} -> {next_status.value}"
        )


def _state_to_dict(state: Any) -> dict[str, Any]:
    return _normalize_for_json(asdict(state))


def _normalize_for_json(value: Any) -> Any:
    if hasattr(value, "value"):
        return value.value
    if isinstance(value, dict):
        return {str(key): _normalize_for_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_for_json(item) for item in value]
    return value


def _run_from_dict(data: dict[str, Any]) -> RunState:
    data = dict(data)
    data["status"] = RunStatus(data.get("status", RunStatus.CREATED))
    data.setdefault("task_ids", [])
    data.setdefault("current_task_id", "")
    data.setdefault("started_at", _now())
    data.setdefault("updated_at", _now())
    data.setdefault("deadline_at", None)
    data.setdefault("last_checkpoint", "")
    return RunState(**data)


def _evidence_from_dict(data: dict[str, Any]) -> EvidenceRecord:
    data = dict(data)
    data["evidence_type"] = EvidenceType(data.get("evidence_type"))
    data["status"] = EvidenceStatus(data.get("status", EvidenceStatus.PASSED))
    data.setdefault("timestamp", _now())
    data.setdefault("details", {})
    data.setdefault("related_files", [])
    data.setdefault("related_command", "")
    data.setdefault("exit_code", None)
    data.setdefault("checkpoint_id", "")
    return EvidenceRecord(**data)


def _failure_from_dict(data: dict[str, Any]) -> FailureRecord:
    data = dict(data)
    data["failure_type"] = normalize_failure_type(data.get("failure_type", FailureType.UNKNOWN_FAILURE))
    data.setdefault("step_id", "")
    data.setdefault("action", "")
    data.setdefault("error_signature", "")
    data.setdefault("evidence", [])
    data.setdefault("retry_count", 0)
    data.setdefault("first_seen", _now())
    data.setdefault("last_seen", _now())
    return FailureRecord(**data)


def _plan_step_from_dict(data: dict[str, Any]) -> PlanStep:
    data = dict(data)
    data["risk_level"] = RiskLevel(data.get("risk_level", RiskLevel.LOW))
    data["status"] = PlanStepStatus(data.get("status", PlanStepStatus.PENDING))
    for key in (
        "inputs",
        "expected_outputs",
        "constraints",
        "allowed_tools",
        "acceptance_criteria",
        "required_evidence",
        "dependencies",
    ):
        value = data.get(key)
        data[key] = value if isinstance(value, list) else []
    data.setdefault("approval_required", False)
    return PlanStep(**data)


def _execution_plan_from_dict(data: dict[str, Any]) -> ExecutionPlan:
    data = dict(data)
    raw_steps = data.get("steps", [])
    data["steps"] = [
        _plan_step_from_dict(step) for step in raw_steps if isinstance(step, dict)
    ]
    data.setdefault("title", "")
    data.setdefault("summary", "")
    data.setdefault("created_at", _now())
    data.setdefault("updated_at", _now())
    return ExecutionPlan(**data)


def _task_from_dict(data: dict[str, Any]) -> TaskState:
    data = dict(data)
    data["status"] = RunStatus(data.get("status", RunStatus.CREATED))
    for key in (
        "changed_files",
        "required_evidence",
        "collected_evidence",
        "pending_approvals",
    ):
        value = data.get(key)
        data[key] = value if isinstance(value, list) else []
    for key in ("last_tool_call", "last_tool_result"):
        value = data.get(key)
        data[key] = value if isinstance(value, dict) else {}
    defaults = {
        "project_id": "",
        "current_phase": "initialized",
        "current_step_id": "",
        "plan_id": "",
        "action_count": 0,
        "repair_count": 0,
        "replan_count": 0,
        "last_checkpoint": "",
        "created_at": _now(),
        "updated_at": _now(),
    }
    for key, value in defaults.items():
        data.setdefault(key, value)
    return TaskState(**data)
