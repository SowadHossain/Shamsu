"""One question, two models, names hidden until you choose.

Not a chat: no tools, no project, nothing kept. The models answer one after the
other, because a computer that runs models at home rarely has room for two at
once, and the run holds the same machine-wide slot a chat does for that reason.
"""
from __future__ import annotations

import json
import secrets
import threading
import time
from typing import Any

import httpx

from shamsu.control.store import LEASE_HEARTBEAT_SECONDS, MACHINE_LEASE_KEY
from shamsu.llm.manager import OLLAMA_BASE_URL

MAX_QUESTION_CHARS = 8_000
#: Enough for a function and its explanation. A model that will not stop is cut here.
MAX_ANSWER_TOKENS = 1_024
WINDOW_TOKENS = 8_192
#: How long a model may say nothing. Loading a large one from disk takes a while.
SILENCE_SECONDS = 300


class Compare:
    """The one comparison this page is running or showing."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._test: dict[str, Any] | None = None

    def view(self) -> dict[str, Any]:
        """What the page may know. Not the names, while they still matter."""
        with self._lock:
            test = self._test
            if test is None:
                return {"test": None}
            named = bool(test["picked"])
            return {"test": {
                "question": test["question"],
                "running": test["running"],
                "picked": test["picked"],
                "answers": [
                    {**{key: answer[key] for key in ("state", "text", "seconds", "error")},
                     "model": answer["model"] if named else ""}
                    for answer in test["answers"]
                ],
            }}

    def start(self, store: Any, question: str, models: list[str]) -> dict[str, Any]:
        question = question.strip()
        if not question:
            raise ValueError("Write something for the models to answer.")
        if len(question) > MAX_QUESTION_CHARS:
            raise ValueError(f"That is too long. Keep it under {MAX_QUESTION_CHARS:,} characters.")
        if len(models) != 2 or models[0] == models[1]:
            raise ValueError("Choose two different models.")
        with self._lock:
            if self._test and self._test["running"]:
                raise ValueError("A comparison is already running.")
            if not store.acquire_lease(MACHINE_LEASE_KEY, MACHINE_LEASE_KEY, "web", reentrant=False):
                raise ValueError("Shamsu is working on a task. Try again when it is done.")
            order = list(models)
            secrets.SystemRandom().shuffle(order)
            self._stop.clear()
            self._test = {
                "question": question, "running": True, "picked": "",
                "answers": [
                    {"model": model, "state": "waiting", "text": "", "seconds": 0.0, "error": ""}
                    for model in order
                ],
            }
            self._thread = threading.Thread(
                target=self._run, args=(store, self._test), name="shamsu-compare", daemon=True,
            )
            self._thread.start()
        return self.view()

    def pick(self, choice: str) -> dict[str, Any]:
        with self._lock:
            if self._test is None or self._test["running"]:
                raise ValueError("Wait for both answers first.")
            if choice not in ("A", "B", "same"):
                raise ValueError("choice must be A, B or same")
            self._test["picked"] = choice
        return self.view()

    def stop(self) -> None:
        self._stop.set()

    def close(self) -> None:
        self.stop()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self, store: Any, test: dict[str, Any]) -> None:
        finished = threading.Event()

        def beat() -> None:
            while not finished.wait(LEASE_HEARTBEAT_SECONDS):
                store.renew_lease(MACHINE_LEASE_KEY, MACHINE_LEASE_KEY)

        threading.Thread(target=beat, name="shamsu-compare-beat", daemon=True).start()
        try:
            for answer in test["answers"]:
                if self._stop.is_set():
                    answer["state"] = "stopped"
                    continue
                answer["state"] = "running"
                try:
                    self._ask(answer, test["question"])
                    answer["state"] = "stopped" if self._stop.is_set() else "done"
                except Exception as exc:  # noqa: BLE001 - one model failing is a result
                    answer.update(state="failed", error=_reason(exc))
        finally:
            finished.set()
            store.release_lease(MACHINE_LEASE_KEY, MACHINE_LEASE_KEY)
            with self._lock:
                test["running"] = False

    def _ask(self, answer: dict[str, Any], question: str) -> None:
        body = {
            "model": answer["model"],
            "messages": [{"role": "user", "content": question}],
            "stream": True,
            # Neither has a tool or a plan to think about, and an answer that is
            # still being thought about looks like one that never came.
            "think": False,
            "options": {"num_predict": MAX_ANSWER_TOKENS, "num_ctx": WINDOW_TOKENS},
        }
        started = time.monotonic()
        timeout = httpx.Timeout(10, read=SILENCE_SECONDS)
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            with client.stream("POST", f"{OLLAMA_BASE_URL}/api/chat", json=body) as response:
                if response.status_code != 200:
                    raise RuntimeError(error_text(response.read()) or f"Ollama answered {response.status_code}")
                for line in response.iter_lines():
                    if self._stop.is_set():
                        return
                    if not line.strip():
                        continue
                    part = json.loads(line)
                    if part.get("error"):
                        raise RuntimeError(str(part["error"]))
                    answer["text"] += str((part.get("message") or {}).get("content") or "")
                    # Loading the model is not the model being slow.
                    loading = float(part.get("load_duration") or 0) / 1e9
                    answer["seconds"] = round(max(0.0, time.monotonic() - started - loading), 1)
        if not answer["text"].strip():
            raise RuntimeError("It gave no answer.")


def error_text(raw: bytes) -> str:
    try:
        return str(json.loads(raw).get("error") or "")
    except (ValueError, AttributeError):
        return ""


def _reason(exc: Exception) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "It took too long to answer."
    if isinstance(exc, httpx.TransportError):
        return "Cannot reach Ollama."
    return str(exc)[:300]
