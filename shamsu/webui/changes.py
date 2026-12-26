"""What changed in a project, taking an edit back, and committing.

With Git the list is everything that differs from the last commit, whoever
changed it. Without Git it is what Shamsu itself edited, read from the backups
it keeps, until "Keep all" clears the list.

Undo never touches a file that was changed after Shamsu edited it - see
`shamsu.patch.rollback.plan_undo`.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from shamsu.patch import rollback
from shamsu.patch.safety import is_secret_file
from shamsu.safety.commands import redact

MAX_FILES = 200
#: Per file. A longer diff is listed with its counts and not drawn.
MAX_DIFF_CHARS = 60_000
MAX_FILE_BYTES = 1_000_000
GIT_SECONDS = 30
#: A commit runs the project's own hooks, and those may run its tests.
COMMIT_SECONDS = 300
KEPT_FILE = Path(".shamsu") / "changes-kept.json"


class GitError(ValueError):
    """Git refused, with its own words for why."""


def _git(
    workspace: Path, *args: str, stdin: bytes = b"", seconds: int = GIT_SECONDS, ok: tuple[int, ...] = (0,)
) -> bytes:
    env = {
        **os.environ,
        "GIT_OPTIONAL_LOCKS": "0",  # looking must not get in the way of a commit
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_LITERAL_PATHSPECS": "1",  # `[id].tsx` is a name here, not a pattern
        "LC_ALL": "C",
    }
    try:
        done = subprocess.run(
            ["git", "-c", "core.quotepath=false", "-c", "core.fsmonitor=false", *args],
            cwd=workspace, input=stdin, capture_output=True, timeout=seconds, env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except FileNotFoundError as exc:
        raise GitError("Git is not installed on this computer.") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"Git did not finish within {seconds} seconds.") from exc
    if done.returncode not in ok:
        raise GitError(redact((done.stderr or done.stdout).decode("utf-8", "replace").strip())[-2000:])
    return done.stdout


def _repo_prefix(workspace: Path) -> str | None:
    """Where the project sits inside its repository, or None without one."""
    try:
        return _git(workspace, "rev-parse", "--show-prefix").decode("utf-8", "replace").rstrip("\n")
    except GitError as exc:
        # A repository Git will not open because someone else owns the folder,
        # which is usual for a folder shared into Docker. That is not "no Git".
        if "dubious ownership" in str(exc):
            raise
        return None


def _names(raw: bytes) -> list[str]:
    return [item.decode("utf-8", "replace") for item in raw.split(b"\0") if item]


def _ours(path: str) -> bool:
    return path.startswith(".shamsu/") or path.rsplit("/", 1)[-1].startswith(".shamsu_")


def changes_payload(workspace: Path) -> dict[str, Any]:
    workspace = Path(workspace).resolve()
    prefix = _repo_prefix(workspace)
    manifests = rollback.load_transactions(workspace)
    if prefix is None:
        files, more = _without_git(workspace, manifests)
        branch = ""
    else:
        files, more = _with_git(workspace, prefix, manifests)
        branch = _git(workspace, "branch", "--show-current").decode("utf-8", "replace").strip()
    return {
        "git": prefix is not None,
        "branch": branch,
        "files": files,
        "more": more,
        "added": sum(item["added"] for item in files),
        "removed": sum(item["removed"] for item in files),
    }


# -- with Git ---------------------------------------------------------------


def _base(workspace: Path) -> str:
    """The last commit, or an empty project when there is none yet."""
    try:
        return _git(workspace, "rev-parse", "--verify", "-q", "HEAD").decode().strip()
    except GitError:
        return _git(workspace, "hash-object", "-t", "tree", "--stdin").decode().strip()


def _with_git(
    workspace: Path, prefix: str, manifests: list[dict]
) -> tuple[list[dict[str, Any]], int]:
    base = _base(workspace)
    diff = ("diff", "--relative", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color")
    counts: dict[str, tuple[int, int, bool]] = {}
    for row in _names(_git(workspace, *diff, "--numstat", "-z", base, "--", ".")):
        added, removed, path = row.split("\t", 2)
        binary = added == "-"
        counts[path] = (0 if binary else int(added), 0 if binary else int(removed), binary)
    tracked = [path for path in counts if not _ours(path)]
    untracked = [
        path
        for path in _names(_git(workspace, "ls-files", "--others", "--exclude-standard", "-z", "--", "."))
        if not _ours(path) and not path.endswith("/")  # a repository inside this one
    ]
    shown = sorted(tracked + untracked)[:MAX_FILES]
    drawn = [
        path for path in shown
        if path in counts and not counts[path][2] and not is_secret_file(path)
    ]
    sections = _sections(workspace, [*diff, base], drawn)
    new = set(untracked)
    edited = {path for manifest in manifests for path in manifest.get("touched_files") or []}
    committed = _committed(workspace, base, prefix, [path for path in shown if path in edited])

    files = []
    for path in shown:
        if path in new:
            text, binary = _read(workspace / path)
            item = _file(path, "added", "" if binary else _diff("", text), binary)
        else:
            added, removed, binary = counts[path]
            status = "changed" if (workspace / path).exists() else "deleted"
            if committed.get(path, b"") is None:
                status = "added"
            item = _file(path, status, sections.get(path, ""), binary, (added, removed))
        if path in edited:
            plan = rollback.plan_undo(workspace, path, manifests, _hashes(committed.get(path)))
            item["undo"], item["edited_since"] = plan.possible, plan.edited_since
        files.append(item)
    return files, len(tracked) + len(untracked) - len(shown)


def _sections(workspace: Path, command: list[str], paths: list[str]) -> dict[str, str]:
    """One diff per file, from one Git run. Git keeps the order it was asked in."""
    if not paths:
        return {}
    # A long list of names does not fit on a Windows command line.
    if sum(len(path) + 3 for path in paths) > 20_000:
        half = len(paths) // 2
        return {
            **_sections(workspace, command, paths[:half]),
            **_sections(workspace, command, paths[half:]),
        }
    raw = _git(workspace, *command, "--", *paths).decode("utf-8", "replace")
    found: dict[str, str] = {}
    for section in ("\n" + raw).split("\ndiff --git ")[1:]:
        body = section[section.find("\n@@ ") + 1 :] if "\n@@ " in section else ""
        # The heading repeats the name ("a/x b/x"), which tells two files apart.
        name = section.split("\n", 1)[0]
        path = next((item for item in paths if name == f"a/{item} b/{item}"), None)
        if path is not None:
            found[path] = body
    return found


def _committed(workspace: Path, base: str, prefix: str, paths: list[str]) -> dict[str, bytes | None]:
    """The committed text of each path, None when it was not there."""
    if not paths:
        return {}
    asked = "".join(f"{base}:{prefix}{path}\n" for path in paths).encode("utf-8")
    raw = _git(workspace, "cat-file", "--batch", stdin=asked)
    found: dict[str, bytes | None] = {}
    position = 0
    for path in paths:
        end = raw.index(b"\n", position)
        words = raw[position:end].split(b" ")
        position = end + 1
        if words[-1] == b"missing":
            found[path] = None
            continue
        size = int(words[-1])
        found[path] = raw[position : position + size]
        position += size + 1
    return found


def _hashes(committed: bytes | None) -> set[str | None]:
    """What the committed version may hash to on disk: Git can change line endings."""
    if committed is None:
        return {None}
    unix = committed.replace(b"\r\n", b"\n")
    return {
        hashlib.sha256(text).hexdigest()
        for text in (committed, unix, unix.replace(b"\n", b"\r\n"))
    }


# -- without Git ------------------------------------------------------------


def _without_git(workspace: Path, manifests: list[dict]) -> tuple[list[dict[str, Any]], int]:
    kept = _kept_until(workspace)
    recent = [item for item in manifests if str(item.get("created_at", "")) > kept]
    paths = sorted({path for item in recent for path in item.get("touched_files") or []})
    files = []
    for path in paths:
        if _ours(path):
            continue
        plan = rollback.plan_undo(workspace, path, recent)
        target = workspace / path
        if not plan.possible:
            if plan.edited_since and target.is_file():
                files.append({**_file(path, "changed", "", False), "edited_since": True})
            continue
        backup = plan.backups.get(path)
        before, was_binary = _read(backup) if backup else ("", False)
        after, is_binary = _read(target) if target.is_file() else ("", False)
        binary = was_binary or is_binary
        if not binary and before == after and bool(backup) == target.is_file():
            continue
        status = "deleted" if not target.is_file() else "changed" if backup else "added"
        item = _file(path, status, "" if binary else _diff(before, after), binary)
        files.append({**item, "undo": True})
    return files[:MAX_FILES], max(0, len(files) - MAX_FILES)


def _kept_until(workspace: Path) -> str:
    try:
        return str(json.loads((workspace / KEPT_FILE).read_text(encoding="utf-8"))["until"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def keep_all(workspace: Path) -> None:
    target = Path(workspace) / KEPT_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    until = datetime.now(timezone.utc).isoformat()
    target.write_text(json.dumps({"until": until}), encoding="utf-8")


# -- one file ---------------------------------------------------------------


def _read(path: Path) -> tuple[str, bool]:
    """The text of a file, and whether it is too big or not text at all."""
    try:
        if path.is_symlink() or path.stat().st_size > MAX_FILE_BYTES:
            return "", True
        raw = path.read_bytes()
    except OSError:
        return "", True
    if b"\0" in raw[:8000]:
        return "", True
    return raw.decode("utf-8", "replace").replace("\r\n", "\n"), False


def _diff(before: str, after: str) -> str:
    # "a\n" is one line, not a line and an empty one.
    old, new = (text.removesuffix("\n").split("\n") if text else [] for text in (before, after))
    return "\n".join(list(difflib.unified_diff(old, new, lineterm=""))[2:])


def _file(
    path: str, status: str, diff: str, binary: bool, counts: tuple[int, int] | None = None
) -> dict[str, Any]:
    if counts is None:
        rows = diff.split("\n") if diff else []
        counts = (
            sum(row.startswith("+") for row in rows),
            sum(row.startswith("-") for row in rows),
        )
    note = ""
    if is_secret_file(path):
        diff, note = "", "secret"
    elif binary:
        note = "binary"
    elif len(diff) > MAX_DIFF_CHARS:
        diff, note = "", "long"
    return {
        "path": path, "status": status, "added": counts[0], "removed": counts[1],
        "diff": redact(diff), "note": note, "undo": False, "edited_since": False,
    }


# -- acting on it -----------------------------------------------------------


def undo(workspace: Path, path: str) -> dict[str, Any]:
    workspace = Path(workspace).resolve()
    prefix = _repo_prefix(workspace)
    committed: set[str | None] = set()
    if prefix is not None:
        committed = _hashes(_committed(workspace, _base(workspace), prefix, [path]).get(path))
    return {"undone": rollback.undo_path(workspace, path, committed), "path": path}


def commit(workspace: Path, message: str, paths: list[str]) -> dict[str, Any]:
    """Commit exactly *paths*: the ones that were on screen, nothing else."""
    workspace = Path(workspace).resolve()
    message = message.strip()
    if not message:
        raise ValueError("Say what changed first.")
    if _repo_prefix(workspace) is None:
        raise ValueError("This project does not use Git.")
    waiting = {item["path"]: item for item in changes_payload(workspace)["files"]}
    if not paths or any(path not in waiting for path in paths):
        raise ValueError("The changes are different now. Look them over and commit again.")
    secret = [path for path in paths if is_secret_file(path)]
    if secret:
        raise ValueError(f"{secret[0]} may hold passwords, so Shamsu does not commit it.")
    names = "\0".join(paths).encode("utf-8")
    listed = ("--pathspec-from-file=-", "--pathspec-file-nul")
    tracked = set(_names(_git(workspace, "ls-files", "-z", "--", ".")))
    new = "\0".join(path for path in paths if path not in tracked).encode("utf-8")
    try:
        if new:
            _git(workspace, "add", "--intent-to-add", *listed, stdin=new)
        _git(workspace, "commit", "-q", "--only", "-m", message, *listed, stdin=names, seconds=COMMIT_SECONDS)
    except GitError as exc:
        if new:
            # Leave the list of files Git follows the way it was.
            try:
                _git(workspace, "rm", "-q", "--cached", *listed, stdin=new)
            except GitError:
                pass
        if "tell me who you are" in str(exc):
            raise ValueError(
                "Git does not know your name yet. In the Terminal tab, run: "
                'git config --global user.name "Your Name" and '
                "git config --global user.email you@example.com"
            ) from exc
        raise
    short = _git(workspace, "rev-parse", "--short", "HEAD").decode().strip()
    return {"commit": short, "files": len(paths)}
