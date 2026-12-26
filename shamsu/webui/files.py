"""Look at a project's files. Read only: editing is the agent's job, or your editor's."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from shamsu.indexer.policy import DEFAULT_EXCLUDED_DIRS, DEFAULT_EXCLUDED_FILES, walk_workspace_files
from shamsu.patch.safety import is_git_internal_path, is_secret_file
from shamsu.safety.sandbox import Sandbox, SecurityError

MAX_ENTRIES = 500
MAX_FILE_BYTES = 400_000
#: A search looks at this many files and offers this many of them.
MAX_SEARCHED = 20_000
MAX_FOUND = 8


def _inside(workspace: Path, relative: str) -> Path:
    if "\0" in relative:
        raise ValueError("That is not a file name.")
    try:
        target = Sandbox(workspace).validate(relative or ".")
    except SecurityError as exc:
        raise ValueError("That is outside this project.") from exc
    if is_git_internal_path(relative) or ".shamsu" in Path(relative).parts:
        raise ValueError("That belongs to Git or Shamsu, not to the project.")
    return target


def list_folder(workspace: Path, relative: str = "") -> dict[str, Any]:
    workspace = Path(workspace).resolve()
    folder = _inside(workspace, relative)
    if not folder.is_dir():
        raise ValueError("That folder is not there any more.")
    entries = []
    for item in folder.iterdir():
        try:
            is_folder = item.is_dir()
        except OSError:
            continue
        if item.name in (DEFAULT_EXCLUDED_DIRS if is_folder else DEFAULT_EXCLUDED_FILES):
            continue
        entries.append({
            "name": item.name,
            "path": f"{relative.strip('/')}/{item.name}".lstrip("/"),
            "folder": is_folder,
        })
    entries.sort(key=lambda entry: (not entry["folder"], entry["name"].lower()))
    return {
        "path": relative,
        "entries": entries[:MAX_ENTRIES],
        "more": max(0, len(entries) - MAX_ENTRIES),
    }


def find_files(workspace: Path, words: str) -> dict[str, Any]:
    """Files whose path holds every word. A match in the name comes first."""
    root = Path(workspace).resolve()
    wanted = words.lower().replace("\\", "/").split()
    if not wanted:
        return {"files": []}
    found = []
    for path in walk_workspace_files(root, limit=MAX_SEARCHED):
        relative = path.relative_to(root).as_posix()
        lowered, name = relative.lower(), path.name.lower()
        if all(word in lowered for word in wanted):
            found.append((not name.startswith(wanted[0]), wanted[-1] not in name, len(relative), relative))
    return {"files": [item[-1] for item in sorted(found)[:MAX_FOUND]]}


def read_file(workspace: Path, relative: str) -> dict[str, Any]:
    workspace = Path(workspace).resolve()
    target = _inside(workspace, relative)
    if not target.is_file():
        raise ValueError("That file is not there any more.")
    if is_secret_file(relative) or is_secret_file(target.name):
        return {"path": relative, "text": "", "note": "secret", "cut": False}
    with target.open("rb") as handle:
        raw = handle.read(MAX_FILE_BYTES + 1)
    if b"\0" in raw[:8000]:
        return {"path": relative, "text": "", "note": "binary", "cut": False}
    text = raw[:MAX_FILE_BYTES].decode("utf-8", "replace").replace("\r\n", "\n")
    return {"path": relative, "text": text, "note": "", "cut": len(raw) > MAX_FILE_BYTES}
