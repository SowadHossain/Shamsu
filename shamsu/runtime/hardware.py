"""What this computer can run a model on: its graphics card, or its memory."""
from __future__ import annotations

import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlparse

from shamsu.llm.manager import OLLAMA_BASE_URL
from shamsu.runtime.endpoint import LOCAL_LLM_HOSTS

GIB = 1024**3
#: Long enough that a page asking twice does not start `nvidia-smi` twice.
KEEP_SECONDS = 4.0
TIMEOUT_SECONDS = 5.0

_lock = threading.Lock()
_last: tuple[float, dict[str, Any] | None] | None = None


def model_memory() -> dict[str, Any] | None:
    """`{name, kind, used, total}` in bytes, or None when it cannot be known.

    `kind` is "graphics" for an NVIDIA card and "computer" for ordinary memory.
    AMD cards land in the second: Ollama can use them, but there is no one
    command that reports their memory, and a guess would be worse than saying so.
    None means Ollama runs on another computer, about which this one knows nothing.
    """
    global _last
    if (urlparse(OLLAMA_BASE_URL).hostname or "") not in LOCAL_LLM_HOSTS:
        return None
    with _lock:
        if _last is None or time.monotonic() - _last[0] > KEEP_SECONDS:
            _last = (time.monotonic(), _nvidia() or _computer())
        return dict(_last[1]) if _last[1] else None


def _nvidia() -> dict[str, Any] | None:
    try:
        done = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.used,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=TIMEOUT_SECONDS,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    cards = []
    for line in done.stdout.splitlines() if done.returncode == 0 else []:
        name, _, rest = line.partition(",")
        used, _, total = rest.partition(",")
        try:
            cards.append((int(total) * 1024**2, int(used) * 1024**2, _short(name)))
        except ValueError:  # "[N/A]" on cards that share the computer's memory
            continue
    if not cards:
        return None
    total, used, name = max(cards)
    return {"name": name, "kind": "graphics", "used": used, "total": total}


def _short(name: str) -> str:
    for word in ("NVIDIA", "GeForce", "Laptop GPU"):
        name = name.replace(word, "")
    return " ".join(name.split())


def _computer() -> dict[str, Any]:
    import psutil

    memory = psutil.virtual_memory()
    return {"name": "", "kind": "computer", "used": memory.total - memory.available, "total": memory.total}
