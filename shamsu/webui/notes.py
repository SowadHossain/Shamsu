"""What Shamsu remembers about a project, for reading, adding and forgetting."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from shamsu.agents.simple_memory import MAX_NOTE_CHARS, MemoryStore
from shamsu.safety.commands import redact

MAX_TITLE_WORDS = 8


def notes_payload(workspace: Path) -> dict[str, Any]:
    notes = sorted(MemoryStore(workspace).all_notes(), key=lambda note: note.created_at, reverse=True)
    return {"limit": MAX_NOTE_CHARS, "notes": [
        {
            "id": note.id,
            "type": note.type,
            # A title that only repeats the text is not worth a line of its own.
            "title": "" if note.content.startswith(note.title.rstrip(".")) else redact(note.title),
            "text": redact(note.content),
            "created_at": note.created_at,
        }
        for note in notes
    ]}


def add_note(workspace: Path, text: str, title: str = "", note_type: str = "convention") -> dict[str, Any]:
    text = " ".join(text.split())
    if not text:
        raise ValueError("Write what Shamsu should remember.")
    if len(text) > MAX_NOTE_CHARS:
        raise ValueError(f"That is too long. Keep it under {MAX_NOTE_CHARS} characters.")
    if redact(text) != text:
        raise ValueError("That looks like a password or a key, so it was not saved.")
    title = title or " ".join(text.split()[:MAX_TITLE_WORDS])
    store = MemoryStore(workspace)
    # The store treats the same title as a new version of the same note.
    if any(note.title == title and note.content != text for note in store.all_notes()):
        raise ValueError("Another note starts with the same words. Forget that one first, or start this one differently.")
    ok, message = store.remember(note_type, title, text)
    if not ok:
        raise ValueError(message)
    return notes_payload(workspace)


def forget_note(workspace: Path, note_id: str) -> dict[str, Any]:
    ok, message = MemoryStore(workspace).forget(note_id)
    if not ok:
        raise ValueError(message)
    return notes_payload(workspace)
