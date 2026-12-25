"""Every writing tool obeys every restriction, judged by the files on disk.

Runs the real headless entry point with a scripted model. The tool's own
message is not evidence: before 2026-12-25 `append_file` and `replace_symbol`
changed files under deny, dry-run and read-only, and the run said `success`.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import pytest

from shamsu.agents.simple_chat import WRITING_TOOLS, SimpleChatLoop
from shamsu.cli.noninteractive import run_prompt
from shamsu.patch.rollback import latest_undoable_transaction, rollback_transaction
from shamsu.patch.transactions import TransactionWorkspace

KEEP = "x = 1\n\n\ndef helper():\n    return 1\n"

CALLS = {
    "write_file": {"filepath": "new.py", "content": "print(42)\n"},
    "append_file": {"filepath": "keep.py", "content": "print(42)\n"},
    "append_file:new": {"filepath": "new.py", "content": "print(42)\n"},
    "patch_file": {"filepath": "keep.py", "old_string": "x = 1", "new_string": "x = 2"},
    "read_and_patch": {"filepath": "keep.py", "old_string": "x = 1", "new_string": "x = 2"},
    "replace_symbol": {
        "filepath": "keep.py",
        "symbol": "helper",
        "content": "def helper():\n    return 99\n",
    },
    "create_and_run": {
        "filepath": "new.py",
        "content": "print(42)\n",
        "command": "python new.py",
    },
    "delete_file": {"filepath": "keep.py"},
    "move_file": {"source": "keep.py", "destination": "moved.py"},
}
NORMAL = "Improve the helper module"
READ_ONLY = "Review the project only. Do not create, edit, or delete any files."
SCOPED = "Create notes.md with a summary. Do not modify any other files."


@pytest.fixture(autouse=True)
def _default_mode(monkeypatch):
    monkeypatch.delenv("SHAMSU_LEGACY_ROUTING", raising=False)
    monkeypatch.setattr("shamsu.agents.chat_loop._default_ollama_client", lambda *a, **k: object())
    monkeypatch.setattr(SimpleChatLoop, "_refresh_code_graph", lambda self: None)
    monkeypatch.setattr(SimpleChatLoop, "_warn_if_spilled_to_ram", lambda self: None)


def _files(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file() and not {".shamsu", "__pycache__"} & set(path.parts)
    }


def _workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "keep.py").write_text(KEEP, encoding="utf-8", newline="")
    return root


def _run(monkeypatch, root: Path, calls, prompt=NORMAL, *, approval="allow", dry_run=False):
    script = [("read_file", {"filepath": "keep.py"}), *calls]
    step = iter(script)

    async def model(self, *_args, **_kwargs):
        call = next(step, None)
        if call is None:
            return {"message": {"role": "assistant", "content": "Done."}}
        name, arguments = call
        return {
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"function": {"name": name, "arguments": arguments}}],
            }
        }

    monkeypatch.setattr(SimpleChatLoop, "_call_model", model)
    return asyncio.run(run_prompt(root, prompt, approval=approval, dry_run=dry_run, timeout_s=60))


def test_every_writing_tool_is_in_this_matrix():
    """A new writer must be added here before it ships."""
    assert {key.split(":")[0] for key in CALLS} >= WRITING_TOOLS


@pytest.mark.parametrize("label", CALLS)
@pytest.mark.parametrize(
    ("mode", "prompt", "approval", "dry_run"),
    [
        ("deny", NORMAL, "deny", False),
        ("dry-run", NORMAL, "deny", True),
        ("read-only", READ_ONLY, "allow", False),
        ("scoped", SCOPED, "allow", False),
    ],
)
def test_a_restricted_run_changes_nothing(
    tmp_path, monkeypatch, label, mode, prompt, approval, dry_run
):
    root = _workspace(tmp_path)
    before = _files(root)

    result = _run(
        monkeypatch,
        root,
        [(label.split(":")[0], CALLS[label])],
        prompt,
        approval=approval,
        dry_run=dry_run,
    )

    assert _files(root) == before, f"{label} wrote to disk under {mode}"
    assert result.status != "success", f"{label} under {mode} was reported as a success"
    if mode == "deny":
        assert result.status == "denied"
    if mode == "dry-run":
        assert result.planned_mutations, "a dry run has to say what it would have done"


@pytest.mark.parametrize("label", CALLS)
def test_an_allowed_run_does_change_the_file(tmp_path, monkeypatch, label):
    """Without this the matrix above would also pass if nothing ever worked."""
    root = _workspace(tmp_path)
    before = _files(root)

    _run(monkeypatch, root, [(label.split(":")[0], CALLS[label])])

    assert _files(root) != before


@pytest.mark.parametrize("label", ["append_file", "append_file:new", "replace_symbol"])
def test_the_loops_own_editors_can_be_undone(tmp_path, monkeypatch, label):
    root = _workspace(tmp_path)
    before = _files(root)
    _run(monkeypatch, root, [(label.split(":")[0], CALLS[label])])
    assert _files(root) != before

    latest = latest_undoable_transaction(root)
    assert latest is not None
    ok, message = rollback_transaction(root, latest[0])

    assert ok, message
    assert _files(root) == before


def test_undo_steps_back_through_mixed_edits_one_at_a_time(tmp_path, monkeypatch):
    """A patch then an append: undo used to restore the pre-patch file, losing
    the append without saying so."""
    root = _workspace(tmp_path)
    _run(
        monkeypatch,
        root,
        [("patch_file", CALLS["patch_file"]), ("append_file", CALLS["append_file"])],
    )
    target = root / "keep.py"
    assert "x = 2" in target.read_text() and "print(42)" in target.read_text()

    assert rollback_transaction(root, latest_undoable_transaction(root)[0])[0]
    assert "x = 2" in target.read_text(), "the earlier patch must survive the first undo"
    assert "print(42)" not in target.read_text()

    assert rollback_transaction(root, latest_undoable_transaction(root)[0])[0]
    assert target.read_text() == KEEP


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        # Removes the last definition of `helper`.
        ("patch_file", {"old_string": "def helper():\n    return 1\n", "new_string": "y = 3\n"}),
        # Stops the file parsing.
        ("append_file", {"content": "    return 5\n  oops oops\n"}),
    ],
)
def test_an_edit_the_harness_reverts_is_recorded_as_rolled_back(
    tmp_path, monkeypatch, tool, arguments
):
    root = _workspace(tmp_path)
    before = _files(root)

    result = _run(monkeypatch, root, [(tool, {"filepath": "keep.py", **arguments})])

    assert _files(root) == before
    assert not result.changed_files
    store = TransactionWorkspace(root)
    ids = store.list_transaction_ids()
    assert ids, "the attempt itself must be on record"
    assert {store.load_manifest(i)["status"] for i in ids} == {"rolled_back"}
    assert {store.journal.get(i)["status"] for i in ids} == {"rolled_back"}
    assert latest_undoable_transaction(root) is None, "there is nothing left to undo"


def test_a_model_that_cannot_be_reached_is_a_failed_run(tmp_path, monkeypatch, capsys):
    """It printed the connection error and exited 0, so a script read it as done."""
    import socket
    from types import SimpleNamespace

    import ollama

    from shamsu.cli.noninteractive import run_cli

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    monkeypatch.setattr(
        "shamsu.agents.chat_loop._default_ollama_client",
        lambda *a, **k: ollama.AsyncClient(host=f"http://127.0.0.1:{closed_port}"),
    )

    code = run_cli(
        SimpleNamespace(
            workspace=str(_workspace(tmp_path)), prompt=NORMAL, approval="allow",
            timeout=60, session=None, dry_run=False, output="json",
        )
    )

    assert code == 1
    assert '"status": "failed"' in capsys.readouterr().out
