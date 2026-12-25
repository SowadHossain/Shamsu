"""The Ollama chat client every surface (terminal, web, Telegram) shares."""
from __future__ import annotations

from typing import Any

import httpx

from shamsu.runtime.timeouts import TimeoutConfig


def _default_ollama_client(base_url: str, timeout_config: TimeoutConfig) -> Any:
    timeout = httpx.Timeout(
        timeout=None,
        connect=timeout_config.connect_timeout,
        read=None,
        write=None,
        pool=None,
    )
    import ollama

    return ollama.AsyncClient(host=base_url, timeout=timeout)
