"""Gap J5: a question asked mid-plan was effectively lost.

The pending-question check only ran at the top of the REPL prompt loop, so
`_execute_plan`'s step loop never noticed one. A step that called `ask_user`
was marked "done" anyway, later steps ran on the unanswered assumption, and a
later step could overwrite the question before anyone saw it.

Now: the plan pauses at the asking step, records where to resume, and the
user's answer re-enters execution there.
"""
from __future__ import annotations

from pathlib import Path


import shamsu.cli.repl as repl
from shamsu.session.manager import SessionManager


def test_taking_a_paused_plan_pops_it_once(tmp_path: Path):
    logger = SessionManager(tmp_path).create_session("Pop")
    logger.set_pending_action({"awaiting": "plan_resume", "steps": ["a"], "resume_index": 0})

    assert repl._take_paused_plan(logger) is not None
    # Popped: a later unrelated answer must not resurrect it.
    assert repl._take_paused_plan(logger) is None


def test_take_paused_plan_ignores_a_plan_awaiting_approval(tmp_path: Path):
    """`/plan` stores awaiting=plan_approval - that is `proceed`'s business,
    not the question-resume path's."""
    logger = SessionManager(tmp_path).create_session("Approval")
    logger.set_pending_action({"awaiting": "plan_approval", "plan_id": "p1"})

    assert repl._take_paused_plan(logger) is None
    assert logger.get_pending_action()["awaiting"] == "plan_approval"


def test_take_paused_plan_survives_no_logger():
    assert repl._take_paused_plan(None) is None
