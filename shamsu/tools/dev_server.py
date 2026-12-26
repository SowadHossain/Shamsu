"""Dev-server detection and detached launch helpers."""
from __future__ import annotations

import re


DEV_COMMAND_PATTERNS = (
    r"\bnpm(?:\s+--workspace\s+\S+)?\s+run\s+dev\b",
    r"\bnpm\s+run\s+dev\b",
    r"\bpnpm\s+dev\b",
    r"\byarn\s+dev\b",
    r"\bvite\b",
    r"\bnext\s+dev\b",
    r"\bnodemon\b",
    r"\bpython\s+manage\.py\s+runserver\b",
    r"\bdjango-admin\s+runserver\b",
    r"\buvicorn\b",
    r"\bflask\s+run\b",
)


def is_dev_server_command(command: str) -> bool:
    normalized = " ".join(command.strip().lower().split())
    return any(re.search(pattern, normalized) for pattern in DEV_COMMAND_PATTERNS)
