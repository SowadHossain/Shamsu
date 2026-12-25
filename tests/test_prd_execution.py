from __future__ import annotations

import json
from pathlib import Path


from shamsu.cli import repl
from shamsu.prd.contract import extract_contract
from shamsu.prd.execution import (
    checkpoint_milestone,
    first_incomplete_milestone_index,
    initialize_prd_execution,
    record_milestone_repair,
    record_milestone_rollback,
)
from shamsu.prd.parser import parse_prd_text


def _contract():
    return extract_contract(
        parse_prd_text(
            "# Demo\n\n"
            "## Features\n- Search tasks\n\n"
            "## Acceptance\n- `npm test` exits 0.\n",
            markdown=True,
        )
    )


def test_prd_execution_without_acceptance_criteria_hard_stops(tmp_path: Path):
    contract = extract_contract(
        parse_prd_text(
            "# Demo\n\n"
            "## Features\n"
            "- Search tasks\n",
            markdown=True,
        )
    )

    root, state = initialize_prd_execution(tmp_path, "build from PRD", contract)
    matrix = json.loads((root / "acceptance-matrix.json").read_text(encoding="utf-8"))

    assert matrix["criteria"] == []
    assert state["status"] == "blocked"
    assert state["current_milestone_id"] == ""
    assert state["blockers"][0]["kind"] == "missing_acceptance_criteria"


def test_missing_acceptance_reinitialize_preserves_verified_checkpoint(tmp_path: Path):
    contract = extract_contract(
        parse_prd_text(
            "# Demo\n\n"
            "## Features\n"
            "- Search tasks\n",
            markdown=True,
        )
    )

    root, state = initialize_prd_execution(tmp_path, "build from PRD", contract)
    milestone_id = str(state["milestones"][0]["id"])
    state = checkpoint_milestone(
        root,
        state,
        milestone_id,
        changed_files=["demo/src/App.tsx"],
        evidence=["changed:demo/src/App.tsx"],
        status="verified",
    )
    _root, reloaded = initialize_prd_execution(tmp_path, "resume build from PRD", contract)

    assert reloaded["milestones"][0]["status"] == "verified"
    assert reloaded["milestones"][0]["changed_files"] == ["demo/src/App.tsx"]
    assert first_incomplete_milestone_index(reloaded) == len(reloaded["milestones"])


def test_prd_execution_isolated_by_target_project_root(tmp_path: Path):
    first_root, first_state = initialize_prd_execution(
        tmp_path,
        "build in first-app",
        _contract(),
        execution_key="first-app",
    )
    first_state = checkpoint_milestone(
        first_root,
        first_state,
        "M-002",
        changed_files=["first-app/src/App.tsx"],
        evidence=["changed:first-app/src/App.tsx"],
    )

    second_root, second_state = initialize_prd_execution(
        tmp_path,
        "build in second-app",
        _contract(),
        execution_key="second-app",
    )

    assert second_root != first_root
    assert first_incomplete_milestone_index(first_state) == 1
    assert first_incomplete_milestone_index(second_state) == 0
    assert second_state["execution_key"] == "second-app"


def test_prd_execution_records_milestone_verification(tmp_path: Path):
    root, state = initialize_prd_execution(tmp_path, "build from PRD", _contract())

    state = checkpoint_milestone(
        root,
        state,
        "M-002",
        changed_files=["app.py"],
        evidence=["changed:app.py", "verification:verified:python -m py_compile app.py"],
        status="verified",
        message="Verification passed.",
        verification={
            "status": "verified",
            "verified": True,
            "unverifiable": False,
            "exit_code": 0,
            "command": "python -m py_compile app.py",
            "files": ["app.py"],
            "summary": "Verification passed.",
        },
    )
    reloaded = json.loads((root / "state.json").read_text(encoding="utf-8"))
    verification_lines = (root / "verification.jsonl").read_text(encoding="utf-8").splitlines()

    assert state["milestones"][0]["last_verification"]["status"] == "verified"
    assert reloaded["verifications"][0]["command"] == "python -m py_compile app.py"
    assert json.loads(verification_lines[0])["files"] == ["app.py"]


def test_failed_checkpoint_keeps_execution_failed_and_resumable(tmp_path: Path):
    root, state = initialize_prd_execution(tmp_path, "build from PRD", _contract())

    state = checkpoint_milestone(
        root,
        state,
        "M-002",
        status="failed",
        message="Verification failed.",
    )

    assert state["status"] == "failed"
    assert state["current_milestone_id"] == "M-002"
    assert first_incomplete_milestone_index(state) == 0


def test_prd_execution_records_milestone_repair_attempt(tmp_path: Path):
    root, state = initialize_prd_execution(tmp_path, "build from PRD", _contract())

    state = record_milestone_repair(
        root,
        state,
        "M-002",
        attempt=1,
        phase="started",
        status="repairing",
        changed_files=["app.py"],
        verification={
            "status": "failed",
            "verified": False,
            "unverifiable": False,
            "exit_code": 1,
            "command": "python -m py_compile app.py",
            "files": ["app.py"],
            "summary": "Verification failed.",
        },
        message="Verification failed.",
    )
    reloaded = json.loads((root / "state.json").read_text(encoding="utf-8"))
    repair = json.loads((root / "repairs.jsonl").read_text(encoding="utf-8"))

    assert state["status"] == "running"
    assert reloaded["repairs"][0]["phase"] == "started"
    assert reloaded["milestones"][0]["status"] == "repairing"
    assert reloaded["milestones"][0]["last_repair"]["verification"]["status"] == "failed"
    assert repair["changed_files"] == ["app.py"]


def test_prd_execution_records_milestone_rollback(tmp_path: Path):
    root, state = initialize_prd_execution(tmp_path, "build from PRD", _contract())
    state["changed_files"] = ["src/App.tsx", "app.py"]

    state = record_milestone_rollback(
        root,
        state,
        "M-002",
        phase="finished",
        status="rolled_back",
        transaction_ids=["tx-1"],
        restored_files=["app.py"],
        policy="rollback changed files on failed verifier",
        message="Rolled back one transaction.",
        preserved_changed_files=["src/App.tsx"],
    )
    reloaded = json.loads((root / "state.json").read_text(encoding="utf-8"))
    rollback = json.loads((root / "rollbacks.jsonl").read_text(encoding="utf-8"))

    assert state["status"] == "running"
    assert state["changed_files"] == ["src/App.tsx"]
    assert reloaded["rollbacks"][0]["status"] == "rolled_back"
    assert reloaded["milestones"][0]["last_rollback"]["restored_files"] == ["app.py"]
    assert rollback["transaction_ids"] == ["tx-1"]


def test_pending_prd_plan_accepts_natural_boilerplate_start_reply():
    assert repl._looks_like_prd_slice_execution_reply(
        "okay perfect lets begin with importing the boilerplates for nodejs backend and react frontend with postgres database"
    )
    assert repl._looks_like_prd_slice_execution_reply(
        "initiate the folder stucture for the project use boilerplates we mede"
    )
    assert repl._looks_like_prd_slice_execution_reply("yes please")
    assert repl._looks_like_prd_slice_execution_reply("yes porceed")


def test_named_prd_milestone_request_executes_instead_of_replanning(tmp_path: Path):
    (tmp_path / "OpenBazaar_Marketplace_PRD.docx").write_bytes(b"placeholder")
    prompt = "please make sure M-001 is implemented and the db model is properly configured based off of prd"

    assert repl._looks_like_prd_milestone_execution_request(prompt)
    assert repl._looks_like_prd_build_request(prompt, tmp_path)
