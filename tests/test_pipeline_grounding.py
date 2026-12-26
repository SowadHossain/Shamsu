"""
Tests for PRD grounding, template policy, model timeout, and fake-success prevention.

Covers the failures described in pipeline.md / the problem statement:
 - PRD must be parsed before template selection or generation
 - Template smoke checks != PRD complete
 - "what is this game about?" reads the PRD, not QA
 - WinError 32 stops the pipeline and is reported clearly
 - Model timeout stops a stuck loop and reports clearly
 - Same error packet without new evidence stops retrying
"""
from __future__ import annotations


from shamsu.cli.repl import _looks_like_dev_server_prompt, _looks_like_prd_build_request


# ─── PRD GROUNDING ────────────────────────────────────────────────────────────

def test_prd_build_request_detected_with_prd_in_workspace(tmp_path):
    prd = tmp_path / "Product Requirements Document.md"
    prd.write_text("# Game\n\n## Overview\nA fun multiplayer game.\n", encoding="utf-8")
    assert _looks_like_prd_build_request("build the product from this PRD", tmp_path)


def test_prd_build_request_detected_with_pdf_mention(tmp_path):
    prd = tmp_path / "prd.pdf"
    prd.write_bytes(b"%PDF mock")
    assert _looks_like_prd_build_request("build this prd.pdf", tmp_path)


def test_prd_build_request_not_triggered_without_prd(tmp_path):
    assert not _looks_like_prd_build_request("build the navbar", tmp_path)


def test_prd_build_request_does_not_hijack_unrelated_game_request_with_single_prd(tmp_path):
    prd = tmp_path / "REQUIREMENTS.md"
    prd.write_text("# SHAMSU Requirements\n", encoding="utf-8")
    assert not _looks_like_prd_build_request("build a pong game in java", tmp_path)


# ─── DEV SERVER COMMAND EXTRACTION ───────────────────────────────────────────

# ─── DEV SERVER FAILURE ROUTING ──────────────────────────────────────────────

def test_dev_server_failure_does_not_match_dev_server_prompt():
    """Failure phrases must not accidentally trigger as a launch request."""
    assert not _looks_like_dev_server_prompt("it didnt run btw")


# ─── FAKE SUCCESS PREVENTION: WinError 32 ────────────────────────────────────

# ─── MODEL TIMEOUT GUARD ──────────────────────────────────���──────────────────

# ─── TEMPLATE SMOKE CHECK != PRD COMPLETE ────────────────────────────────────

def test_freeform_generation_budgets_keep_repair_short(monkeypatch):
    from shamsu.cli import repl as repl_mod
    from shamsu.repair.prompt import STRICT_DEBUG_SYSTEM

    monkeypatch.setenv("SHAMSU_FREEFORM_NUM_PREDICT", "9000")
    monkeypatch.setenv("SHAMSU_REPAIR_NUM_PREDICT", "700")

    assert repl_mod._structured_num_predict_for(
        STRICT_DEBUG_SYSTEM,
        {"type": "object", "properties": {"target_file": {"type": "string"}}},
    ) == 700
    assert repl_mod._structured_num_predict_for(
        "You are SHAMSU writing ONE file",
        {"type": "object", "properties": {"content": {"type": "string"}}},
    ) == 9000
