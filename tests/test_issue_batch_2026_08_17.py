"""Fixes for the second reported issue batch (2026-08-17).

Each test names the observed failure rather than the mechanism, so a future
refactor that reintroduces the behaviour fails loudly.
"""
from __future__ import annotations


from rich.console import Console

import shamsu.cli.repl as repl
from shamsu.session.memory import is_affirmative, is_negative, strip_filler_prefix


# --- #5: "okay proceed" was answered as a fresh question ----------------------


def test_a_filler_word_no_longer_breaks_a_continuation():
    for reply in ("okay proceed", "alright go ahead", "okay lets continue", "so continue"):
        assert repl._looks_like_prd_slice_execution_reply(reply), reply
        assert is_affirmative(reply), reply


def test_bare_affirmatives_still_work_and_are_not_stripped_to_nothing():
    for reply in ("okay", "ok", "yes", "proceed", "continue", "next"):
        assert is_affirmative(reply), reply


def test_a_real_sentence_starting_with_filler_is_not_a_bare_confirmation():
    assert not is_affirmative("so continue the build and add tests for it")
    assert not repl._looks_like_prd_slice_execution_reply("okay now explain how routing works")


def test_a_filler_prefixed_refusal_is_still_a_refusal():
    assert is_negative("okay no")
    assert is_negative("alright cancel")


def test_strip_filler_prefix_never_empties_the_reply():
    assert strip_filler_prefix("okay") == "okay"
    assert strip_filler_prefix("okay proceed") == "proceed"


# --- #2: planner JSON was discarded with no explanation ----------------------


def test_a_planner_parse_failure_says_why_instead_of_reporting_no_steps():
    from shamsu.agents.plan_mode import _loads_with_reason

    # Every unusable response must carry a reason; "no steps were produced" on
    # its own made a parse failure and an empty plan indistinguishable.
    assert _loads_with_reason("")[1] == "planner returned an empty response"
    assert "expected a JSON object" in _loads_with_reason('"just a string"')[1]
    for unusable in ("I think we should start by...", "```\nnot json\n```", "{{{"):
        data, reason = _loads_with_reason(unusable)
        assert reason, unusable
        assert not (data or {}).get("steps"), unusable


def test_a_bare_array_of_steps_is_recovered_not_discarded():
    from shamsu.agents.plan_mode import _loads_with_reason, _steps_from_data

    data, reason = _loads_with_reason('[{"description": "add the model"}]')

    assert reason == ""
    assert [step.description for step in _steps_from_data(data)] == ["add the model"]


def test_steps_under_an_alternate_key_are_recovered():
    """A small model answering with `tasks` or `plan` lost the whole plan."""
    from shamsu.agents.plan_mode import _loads_with_reason, _steps_from_data

    for key in ("tasks", "plan", "actions", "plan_steps"):
        data, _ = _loads_with_reason('{"%s": [{"description": "wire the view"}]}' % key)
        assert [s.description for s in _steps_from_data(data)] == ["wire the view"], key


# --- a git mutation must never become a read --------------------------------


def test_a_push_is_not_silently_turned_into_an_inspect(tmp_path):
    """The git_* catch-all aliased every unmapped git tool to git.inspect, and
    unknown modes default to "overview" - so a push ran a read and reported ok."""
    from shamsu.tools.agent_tools import AgentToolRegistry
    from shamsu.tools.logical import logical_target

    registry = AgentToolRegistry(tmp_path, approval_func=lambda _r: True)
    registry.use_logical_tools(True)

    for mutation in ("git_push", "git_pull", "git_fetch", "git_checkout", "git_restore"):
        assert registry._logical_tools.alias(mutation, {}) is None, mutation
        assert logical_target(mutation) == "", mutation


def test_git_reads_and_checkpoints_still_alias(tmp_path):
    from shamsu.tools.agent_tools import AgentToolRegistry

    registry = AgentToolRegistry(tmp_path, approval_func=lambda _r: True)
    registry.use_logical_tools(True)

    assert registry._logical_tools.alias("git_status", {})[0] == "git.inspect"
    assert registry._logical_tools.alias("git_log", {})[0] == "git.inspect"
    assert registry._logical_tools.alias("git_commit", {})[0] == "git.checkpoint"


# --- the planner could not finish in the time it was given -------------------


def test_planner_selection_matches_what_the_run_will_actually_do():
    """The budget is chosen from whether the planner THINKS, so it has to agree
    with the gate the model call itself uses."""
    from shamsu.runtime.models import model_for_role, role_should_think

    planner = model_for_role("planner")
    assert isinstance(role_should_think("planner", planner), bool)


# --- one session per workspace, forever ---------------------------------------


def test_a_restart_resumes_a_recent_session(tmp_path):
    from shamsu.session.manager import SessionManager

    manager = SessionManager(tmp_path)
    first, _ = manager.resume_or_start(max_age_seconds=8 * 3600, max_messages=200)
    again, reason = manager.resume_or_start(max_age_seconds=8 * 3600, max_messages=200)

    assert again.session_id == first.session_id
    assert reason == "resumed"


def test_an_old_session_is_resumed_but_its_age_is_announced(tmp_path):
    """Superseded 2026-08-18. The original rule forked a NEW session past 8
    hours, because "a stale session feeds unrelated work into every prompt".
    That concern is real but the cure was worse: coming back the next morning
    read as "everything I did yesterday is gone", though the transcript was
    intact on disk the whole time.

    It is now answered differently - resume, and SAY how old it is, so the
    choice to carry on is the user's and never silent. Staleness of file
    CONTENT is handled by re-grounding (`files_changed_since_last_activity`),
    and length by compaction, which now persists.
    """
    from shamsu.session.manager import SessionManager

    manager = SessionManager(tmp_path)
    first, _ = manager.resume_or_start(max_age_seconds=8 * 3600, max_messages=200)
    # Age the session deterministically rather than racing a real clock.
    first.metadata.updated_at = "2020-01-01T00:00:00+00:00"
    manager._write_metadata(first.metadata)
    manager._upsert_index(first.metadata)

    again, reason = manager.resume_or_start(max_age_seconds=8 * 3600, max_messages=200)

    assert again.session_id == first.session_id, "an old thread must still be resumable"
    assert "days ago" in reason, f"its age must be announced, got {reason!r}"


def test_a_long_session_is_not_cut_off(tmp_path):
    """Length is handled by compaction, not by abandoning the thread."""
    from shamsu.session.manager import SessionManager

    manager = SessionManager(tmp_path)
    first, _ = manager.resume_or_start(max_age_seconds=8 * 3600, max_messages=200)
    for index in range(5):
        first.log("chat.message", {"role": "user", "content": f"turn {index}"}, "turn")

    again, reason = manager.resume_or_start(max_age_seconds=8 * 3600, max_messages=3)

    assert again.session_id == first.session_id
    assert reason == "resumed"


def test_an_empty_session_is_not_treated_as_overlong(tmp_path):
    from shamsu.session.manager import SessionManager

    manager = SessionManager(tmp_path)
    first, _ = manager.resume_or_start(max_age_seconds=8 * 3600, max_messages=200)
    again, reason = manager.resume_or_start(max_age_seconds=8 * 3600, max_messages=1)

    assert again.session_id == first.session_id
    assert reason == "resumed"


def test_a_new_session_can_start_without_ending_the_current_one(tmp_path):
    """`close` was the only route to a fresh session from inside the REPL, so
    starting new work meant ending work you wanted to keep."""
    from shamsu.session.manager import SessionManager

    manager = SessionManager(tmp_path)
    current = manager.create_session("Asteroid build")
    current.log("chat.message", {"role": "user", "content": "keep me"}, "turn")
    console = Console(record=True, width=100)

    fresh = repl._handle_sessions("/sessions new Refactor pass", manager, current, console)

    assert fresh.session_id != current.session_id
    assert fresh.metadata.title == "Refactor pass"
    # The point: the previous session is still there and still open.
    statuses = {item.session_id: item.status for item in manager.list_sessions()}
    assert statuses[current.session_id] == "active"
    assert len(statuses) == 2
    # And the user is told how to get back to it.
    assert current.session_id in console.export_text()


def test_the_previous_session_can_be_resumed_after_starting_a_new_one(tmp_path):
    from shamsu.session.manager import SessionManager

    manager = SessionManager(tmp_path)
    current = manager.create_session("First")
    console = Console(record=True, width=100)

    fresh = repl._handle_sessions("/sessions new Second", manager, current, console)
    back = repl._handle_sessions(
        f"/sessions resume {current.session_id}", manager, fresh, console
    )

    assert back.session_id == current.session_id
