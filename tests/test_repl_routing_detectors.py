"""Characterization tests for the REPL routing detectors (G7).

`repl._handle_request` dispatches on a long, order-dependent chain of
`_looks_like_*` predicates that had NO test coverage — the doc flags them as
brittle ("the plan-prose dead-loop slipped through"). These tests pin the
current behavior of each detector so the pile can be trimmed/reordered later
behind a safety net, instead of "by feel". They assert only stable,
unambiguous cases (not implementation minutiae)."""
from __future__ import annotations

from pathlib import Path

import pytest

from shamsu.cli.repl import (
    _extract_prd_path_from_prompt,
    _looks_like_code_edit_request,
    _looks_like_django_generation_request,
    _looks_like_file_write_request,
    _looks_like_prd_build_request,
    _looks_like_prd_plan_request,
    _looks_like_vague_action_request,
    _resolve_build_prd,
)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("change the header color", True),
        ("edit the config", True),
        ("update the readme", True),
        ("remove the old test", True),
        ("add a function to parse dates", True),
        ("add a route for login", True),
        ("add two numbers", False),          # 'add ' with no code target
        ("what does this function do", False),
    ],
)
def test_code_edit_request(text, expected):
    assert _looks_like_code_edit_request(text) is expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("go", True),
        ("just do it", True),
        ("finish the task", True),
        ("keep going", True),
        ("build a full authentication system with tests and docs", False),  # > 6 words
        ("what should i do next", False),
    ],
)
def test_vague_action_request(text, expected):
    assert _looks_like_vague_action_request(text) is expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("create hello.py", True),
        ("create a config file", True),
        ("write a new test", True),
        ("Can you build me a snake game?", True),
        ("try again and make me a snake game", True),
        ("build me an app", True),
        ("what is hello.py", False),          # question prefix
        ("do we need to update config?", False),
        ("how are you", False),
        ("explain the build script", False),  # question prefix, no write intent
    ],
)
def test_file_write_request(text, expected):
    assert _looks_like_file_write_request(text) is expected


def test_prd_path_extraction_and_dependent_detectors():
    # Path extraction underpins the PRD-plan / django-generation detectors.
    assert _extract_prd_path_from_prompt("plan from spec.md") == "spec.md"
    assert (
        _extract_prd_path_from_prompt("build from `requirements/Product Brief.pdf`")
        == "requirements/Product Brief.pdf"
    )
    assert _extract_prd_path_from_prompt('summarize @"docs/Release Notes.txt"') == "docs/Release Notes.txt"
    assert _extract_prd_path_from_prompt("read @docs/spec.md") == "docs/spec.md"
    assert _extract_prd_path_from_prompt("no path here") == ""

    # prd plan: phrase AND a PRD path required.
    assert _looks_like_prd_plan_request("create a project plan from spec.md") is True
    assert _looks_like_prd_plan_request("make a project plan") is False   # no path
    assert _looks_like_prd_plan_request("find the schema from the prd") is False
    assert _looks_like_prd_plan_request("what database schema is in the prd") is False

    # django generation: phrase AND a PRD path required.
    assert _looks_like_django_generation_request("generate django from spec.md") is True
    assert _looks_like_django_generation_request("generate django") is False


# ---------------------------------------------------------------------------
# PRD build routing: detection is INTENT-only and must never silently fall
# through to QA. Regression net for "asked it to build from the PRD, got QA".
# ---------------------------------------------------------------------------


def _workspace(tmp_path: Path, *names: str) -> Path:
    for name in names:
        (tmp_path / name).write_text("# Spec\n\nBuild a todo app.", encoding="utf-8")
    return tmp_path


def test_prd_build_intent_survives_ambiguous_and_missing_prd(tmp_path: Path):
    # Several PRDs -> still a build request; the handler asks which one.
    many = tmp_path / "many"
    many.mkdir()
    _workspace(many, "prd.md", "other-prd.md")
    assert _looks_like_prd_build_request("build the app from the prd", many) is True

    # No PRD at all -> still a build request; the handler says it can't find one.
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _looks_like_prd_build_request("build the app from the prd", empty) is True


def test_prd_build_accepts_a_directly_named_spec(tmp_path: Path):
    """No "prd" wording, but the prompt names a real doc - build from it."""
    workspace = _workspace(tmp_path, "spec.md")
    assert _looks_like_prd_build_request("build the app from spec.md", workspace) is True
    # ...but only when that named doc actually exists.
    assert _looks_like_prd_build_request("build the app from missing.md", workspace) is False


def test_prd_build_resolves_a_quoted_relative_spec_with_spaces(tmp_path: Path):
    docs = tmp_path / "requirements"
    docs.mkdir()
    spec = docs / "Product Brief.pdf"
    spec.write_bytes(b"%PDF-1.4 routing fixture")
    prompt = "Build the complete application from `requirements/Product Brief.pdf`."

    assert _resolve_build_prd(prompt, tmp_path) == spec
    assert _looks_like_prd_build_request(prompt, tmp_path) is True


def test_prd_build_accepts_a_mentioned_pdf_without_prd_wording(tmp_path: Path):
    """`@canvas lite.pdf` names no PRD phrase, but an @-mentioned PDF in a
    build prompt IS the requirements document - the 2026-08-01 dogfood needed
    a rename to CANVAS_LITE_PRD.pdf to route at all."""
    spec = tmp_path / "canvas lite.pdf"
    spec.write_bytes(b"%PDF-1.4 routing fixture")

    assert _resolve_build_prd(
        'build the complete app from @"canvas lite.pdf"', tmp_path
    ) == spec
    assert _resolve_build_prd(
        "build the complete app from @canvas lite.pdf", tmp_path
    ) == spec


@pytest.mark.parametrize(
    "prompt",
    [
        "build the navbar",       # no product noun -> narrow edit, not a product build
        "fix the build",          # 'build' as a noun
        "build the app",          # product-ish, but no PRD signal at all
        "add two numbers",
    ],
)
def test_prd_build_stays_conservative(tmp_path: Path, prompt: str):
    """A PRD being present must not turn every build-ish prompt into a full
    autonomous product build."""
    workspace = _workspace(tmp_path, "prd.md")
    assert _looks_like_prd_build_request(prompt, workspace) is False
