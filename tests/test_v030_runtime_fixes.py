"""Integration tests for the v0.3.0 agent-runtime failure fixes.

Covers empty/placeholder grep queries and the generic-Django fallback. The rest
covered the old router and went with it.
"""
from __future__ import annotations



from shamsu.prd.parser import parse_prd_text
from shamsu.prd.project import build_project_spec
from shamsu.tools.agent_tools import AgentToolRegistry


# --- C. empty / placeholder grep query is rejected before execution ---------


def test_no_empty_grep_query_unit(tmp_path):
    registry = AgentToolRegistry(tmp_path, approval_func=lambda _r: True)
    for bad in ("?", "", "   ", "<query>"):
        result = registry.execute("grep_files", {"query": bad, "path": "."})
        assert result.ok is False
        assert "placeholder" in result.message.lower() or "query" in result.message.lower()


# --- F. plan-prd does not fall back to a generic Django project -------------


def test_plan_prd_no_generic_django_fallback():
    prd_text = (
        "# Habit Tracker\n"
        "A small habit tracker built with HTML, CSS, and vanilla JavaScript.\n\n"
        "## Features\n"
        "- Add a habit\n"
        "- Mark a habit done for today\n"
        "- Data persists in localStorage\n"
    )
    parsed = parse_prd_text(prd_text, fallback_title="Habit Tracker", markdown=True)
    spec = build_project_spec(parsed)

    files = [f.path for f in spec.generation_order]
    pages = [p.name.lower() for p in spec.pages]

    assert "manage.py" not in files
    assert not any("settings.py" in f for f in files)
    assert not any(word in f.lower() for f in files for word in ("login", "register", "dashboard"))
    assert not any(word in page for page in pages for word in ("dashboard", "login", "register"))
    # It should propose the static frontend files instead.
    assert "index.html" in files
    assert "script.js" in files


# --- Round 2: real-run regressions from the CLI transcript ------------------


def test_bugfix_diff_tolerates_fences_and_prose():
    from shamsu.agents.bugfix_workflow import _clean_diff

    raw = (
        "Here is the fix:\n```diff\n--- a/budgetracker.py\n+++ b/budgetracker.py\n"
        "@@ -1,2 +1,2 @@\n-bad\n+good\n```"
    )
    cleaned = _clean_diff(raw)
    assert "```" not in cleaned
    assert cleaned.startswith("--- a/budgetracker.py")
    assert cleaned.rstrip().endswith("+good")


def test_git_init_and_commit_flow_end_to_end(tmp_path):
    """The agent can initialize a repo and commit even with no git identity set
    (the fresh-machine "please tell me who you are" failure)."""
    import subprocess

    registry = AgentToolRegistry(tmp_path, approval_func=lambda _r: True)
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")

    # Not a repo yet.
    assert registry.execute("git_status", {}).data.get("is_git_repo") is False
    # git_init tool exists and works.
    assert registry.execute("git_init", {}).ok is True
    assert registry.execute("git_status", {}).data.get("is_git_repo") is True

    # Force an unset identity locally so we exercise the ensure_identity path.
    subprocess.run("git config --local --unset-all user.name", shell=True, cwd=tmp_path, capture_output=True)
    subprocess.run("git config --local --unset-all user.email", shell=True, cwd=tmp_path, capture_output=True)

    assert registry.execute("git_add_all", {}).ok is True
    commit = registry.execute("git_commit", {"message": "first commit"})
    assert commit.ok is True

    log = subprocess.run("git log --oneline", shell=True, cwd=tmp_path, capture_output=True, text=True)
    assert "first commit" in log.stdout


def test_git_init_tool_is_exposed_and_not_duplicated(tmp_path):
    from collections import Counter

    registry = AgentToolRegistry(tmp_path, approval_func=lambda _r: True)
    names = [schema["function"]["name"] for schema in registry.tool_schemas()]
    assert "git_init" in names
    # No tool is listed twice (find_file/grep_files used to be duplicated,
    # bloating the schema every 7B model call).
    duplicates = [name for name, count in Counter(names).items() if count > 1]
    assert duplicates == []


def test_write_and_edit_report_line_changes(tmp_path):
    registry = AgentToolRegistry(tmp_path, approval_func=lambda _r: True)

    created = registry.execute("write_file", {"filepath": "a.py", "content": "a\nb\nc\n"})
    assert created.data["lines_added"] == 3
    assert created.data["line_count"] == 3
    assert "+3 lines" in created.message

    edited = registry.execute("edit_file", {"filepath": "a.py", "old_string": "b", "new_string": "B\nB2"})
    assert edited.data["lines_added"] == 2
    assert edited.data["lines_removed"] == 1
    assert edited.data["start_line"] == 2
    assert "lines 2-2" in edited.message

    overwrote = registry.execute("write_file", {"filepath": "a.py", "content": "a\nc\n"})
    assert overwrote.data["overwrote"] is True
    assert "-" in overwrote.message and overwrote.data["lines_removed"] >= 1
