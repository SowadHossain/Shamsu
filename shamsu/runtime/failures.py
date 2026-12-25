"""Normalized runtime failure records and deterministic recovery policy."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class FailureType(str, Enum):
    TOOL_NOT_CALLED = "TOOL_NOT_CALLED"
    WRONG_TOOL = "WRONG_TOOL"
    TOOL_SCHEMA_ERROR = "TOOL_SCHEMA_ERROR"
    REPEATED_ACTION = "REPEATED_ACTION"
    PREMATURE_COMPLETION = "PREMATURE_COMPLETION"
    PHASE_VIOLATION = "PHASE_VIOLATION"
    RETRIEVAL_NOISE = "RETRIEVAL_NOISE"
    STALE_MEMORY = "STALE_MEMORY"
    ENVIRONMENT_MISMATCH = "ENVIRONMENT_MISMATCH"
    VERIFICATION_FAILURE = "VERIFICATION_FAILURE"
    MODEL_TIMEOUT = "MODEL_TIMEOUT"
    TOOL_TIMEOUT = "TOOL_TIMEOUT"
    CONNECT_TIMEOUT = "CONNECT_TIMEOUT"
    FIRST_TOKEN_TIMEOUT = "FIRST_TOKEN_TIMEOUT"
    TOKEN_IDLE_TIMEOUT = "TOKEN_IDLE_TIMEOUT"
    TOTAL_GENERATION_TIMEOUT = "TOTAL_GENERATION_TIMEOUT"
    STEP_TIMEOUT = "STEP_TIMEOUT"
    TASK_TIMEOUT = "TASK_TIMEOUT"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    UNKNOWN_FAILURE = "UNKNOWN_FAILURE"


@dataclass
class FailureRecord:
    failure_type: FailureType
    task_id: str
    step_id: str = ""
    action: str = ""
    error_signature: str = ""
    evidence: list[str] = field(default_factory=list)
    retry_count: int = 0
    first_seen: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    last_seen: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["failure_type"] = self.failure_type.value
        return payload


def normalize_failure_type(value: FailureType | str) -> FailureType:
    if isinstance(value, FailureType):
        return value
    try:
        return FailureType(str(value))
    except ValueError:
        return FailureType.UNKNOWN_FAILURE


def make_error_signature(
    failure_type: FailureType | str,
    *,
    action: str = "",
    evidence: list[str] | tuple[str, ...] | None = None,
    detail: Any = None,
) -> str:
    payload = {
        "failure_type": normalize_failure_type(failure_type).value,
        "action": action,
        "evidence": list(evidence or []),
        "detail": detail,
    }
    raw = json.dumps(payload, ensure_ascii=True, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
