"""Structured executable contracts for approved plan steps."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from shamsu.indexer.policy import SOURCE_SUFFIXES, walk_workspace_files
from shamsu.runtime.phase_contracts import ExecutionPhase
from shamsu.safety.sandbox import Sandbox, SecurityError


CONTRACTS_SUFFIX = ".contracts.json"
@dataclass
class ScopeDecision:
    path: str
    reason: str
    source: str = "preflight"


@dataclass
class FilePreflightResult:
    inspected_paths: list[str] = field(default_factory=list)
    candidate_files: list[str] = field(default_factory=list)
    planner_proposed_files: list[str] = field(default_factory=list)
    selected_files: list[str] = field(default_factory=list)
    allowed_write_paths: list[str] = field(default_factory=list)
    expected_write_paths: list[str] = field(default_factory=list)
    relevant_symbols: list[str] = field(default_factory=list)
    rationale: list[ScopeDecision] = field(default_factory=list)
    confidence: str = "medium"
    unresolved_ambiguity: str = ""


@dataclass
class TaskContract:
    task_id: str
    run_id: str
    objective: str
    requirement_refs: list[str] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)
    allowed_read_paths: list[str] = field(default_factory=list)
    candidate_files: list[str] = field(default_factory=list)
    allowed_write_paths: list[str] = field(default_factory=list)
    expected_write_paths: list[str] = field(default_factory=list)
    forbidden_paths: list[str] = field(default_factory=list)
    relevant_symbols: list[str] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    verification_requirements: list[str] = field(default_factory=list)
    phase: str = ExecutionPhase.AUTHOR.value
    status: str = "pending"
    attempt_id: str = "attempt-001"
    attempt_index: int = 1
    evidence_refs: list[str] = field(default_factory=list)
    planner_proposed_files: list[str] = field(default_factory=list)
    file_selection_rationale: list[ScopeDecision] = field(default_factory=list)
    preflight: FilePreflightResult | None = None

    def to_dict(self) -> dict[str, Any]:
        return _contract_to_dict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskContract":
        return _contract_from_dict(data)

@dataclass(frozen=True)
class ScopeExpansionResult:
    ok: bool
    contract: TaskContract
    message: str
    path: str = ""


def contracts_path(workspace: Path, plan_id: str) -> Path:
    return Sandbox(workspace).validate(Path(".shamsu") / "plans" / f"{plan_id}{CONTRACTS_SUFFIX}")


def write_plan_contracts(workspace: Path, plan_id: str, contracts: list[TaskContract]) -> Path:
    path = contracts_path(workspace, plan_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"plan_id": plan_id, "contracts": [_contract_to_dict(contract) for contract in contracts]}
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    return path


def contracts_from_planner_data(plan_id: str, data: dict[str, Any], plan_steps: list[Any], task: str) -> list[TaskContract]:
    verification = _listify(data.get("verification"))
    plan_files = _dedupe(_normalize_hint(path) for path in _listify(data.get("files")))
    contracts: list[TaskContract] = []
    previous_step_id = ""
    for index, step in enumerate(plan_steps, 1):
        step_id = f"{plan_id}-task-{index:03d}"
        target_file = _normalize_hint(getattr(step, "target_file", ""))
        proposed = _dedupe([target_file, *plan_files])
        verify = _listify(getattr(step, "verify", "")) or verification
        acceptance = _listify(getattr(step, "acceptance_criteria", "")) or [
            f"Complete step: {getattr(step, 'description', '').strip()}"
        ]
        constraints = _listify(getattr(step, "constraints", ""))
        contracts.append(
            TaskContract(
                task_id=step_id,
                run_id=plan_id,
                objective=str(getattr(step, "description", "")).strip(),
                requirement_refs=[task.strip()] if task.strip() else [],
                dependencies=[previous_step_id] if previous_step_id else [],
                expected_write_paths=[target_file] if target_file else [],
                allowed_write_paths=[target_file] if target_file else [],
                planner_proposed_files=proposed,
                constraints=constraints,
                acceptance_criteria=acceptance,
                verification_requirements=verify,
            )
        )
        previous_step_id = step_id
    return contracts


def request_scope_expansion(contract: TaskContract, workspace: Path, path: str, reason: str) -> ScopeExpansionResult:
    normalized = _normalize_hint(path)
    if not normalized:
        return ScopeExpansionResult(False, contract, "Scope expansion rejected: missing path.")
    errors: list[str] = []
    normalized_list = _normalize_paths([normalized], workspace, errors, "scope_expansion")
    if errors:
        return ScopeExpansionResult(False, contract, "Scope expansion rejected: " + "; ".join(errors), normalized)
    normalized = normalized_list[0]
    if normalized in contract.forbidden_paths:
        return ScopeExpansionResult(False, contract, f"Scope expansion rejected: {normalized} is forbidden.", normalized)
    if not reason.strip():
        return ScopeExpansionResult(False, contract, "Scope expansion rejected: reason is required.", normalized)
    if normalized in contract.allowed_write_paths:
        return ScopeExpansionResult(True, contract, f"{normalized} is already in the locked write scope.", normalized)
    contract.allowed_write_paths = _dedupe([*contract.allowed_write_paths, normalized])
    contract.expected_write_paths = _dedupe([*contract.expected_write_paths, normalized])
    contract.candidate_files = _dedupe([*contract.candidate_files, normalized])
    contract.file_selection_rationale.append(
        ScopeDecision(path=normalized, reason=reason.strip()[:300], source="scope_expansion")
    )
    if contract.preflight is not None:
        contract.preflight.allowed_write_paths = list(contract.allowed_write_paths)
        contract.preflight.expected_write_paths = list(contract.expected_write_paths)
        contract.preflight.selected_files = list(contract.allowed_write_paths)
        contract.preflight.rationale = list(contract.file_selection_rationale)
    return ScopeExpansionResult(True, contract, f"Scope expansion approved for {normalized}.", normalized)


def _contract_to_dict(contract: TaskContract) -> dict[str, Any]:
    return asdict(contract)


def _contract_from_dict(data: dict[str, Any]) -> TaskContract:
    data = dict(data)
    if isinstance(data.get("preflight"), dict):
        preflight = dict(data["preflight"])
        preflight["rationale"] = [
            ScopeDecision(**item) for item in preflight.get("rationale", []) if isinstance(item, dict)
        ]
        data["preflight"] = FilePreflightResult(**preflight)
    else:
        data["preflight"] = None
    data["file_selection_rationale"] = [
        ScopeDecision(**item) for item in data.get("file_selection_rationale", []) if isinstance(item, dict)
    ]
    for key in (
        "requirement_refs",
        "dependencies",
        "allowed_read_paths",
        "candidate_files",
        "allowed_write_paths",
        "expected_write_paths",
        "forbidden_paths",
        "relevant_symbols",
        "constraints",
        "acceptance_criteria",
        "verification_requirements",
        "evidence_refs",
        "planner_proposed_files",
    ):
        value = data.get(key)
        data[key] = value if isinstance(value, list) else []
    data.setdefault("attempt_id", "attempt-001")
    data.setdefault("attempt_index", 1)
    data.setdefault("phase", ExecutionPhase.AUTHOR.value)
    data.setdefault("status", "pending")
    return TaskContract(**data)


def _listify(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


def _dedupe(values: Any) -> list[str]:
    out: list[str] = []
    for value in values:
        text = _normalize_hint(str(value))
        if text and text not in out:
            out.append(text)
    return out


def _normalize_hint(path: str) -> str:
    return str(path or "").strip().replace("\\", "/").lstrip("./")


def _normalize_paths(paths: list[str], workspace: Path, errors: list[str], label: str) -> list[str]:
    sandbox = Sandbox(workspace)
    out: list[str] = []
    for raw in paths:
        path = _normalize_hint(raw)
        if not path:
            continue
        try:
            resolved = sandbox.validate(path)
            normalized = resolved.relative_to(Path(workspace).resolve()).as_posix()
        except (SecurityError, ValueError) as exc:
            errors.append(f"{label}: {path} is outside workspace ({exc})")
            continue
        if normalized not in out:
            out.append(normalized)
    return out


def _workspace_source_files(workspace: Path, limit: int = 160) -> list[str]:
    found: list[tuple[float, str]] = []
    try:
        for path in walk_workspace_files(workspace, suffixes=SOURCE_SUFFIXES, indexable_only=True):
            try:
                found.append((path.stat().st_mtime, path.relative_to(workspace).as_posix()))
            except OSError:
                continue
    except OSError:
        return []
    found.sort(reverse=True)
    return [name for _mtime, name in found[:limit]]
