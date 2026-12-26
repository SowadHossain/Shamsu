"""Run one queued prompt, wherever the prompt came from.

The rule this enforces, in one place so all three surfaces get it identically:

1. **One turn per thread.** Two turns on one session interleave
   `messages.jsonl` and orphan `tool_call_id`s - a corrupted conversation, not
   just confusing output.
2. **One turn per machine.** There is one Ollama and one GPU. Serialising per
   thread would still let two projects contend for it, which is an OOM or a
   thrash, not a queue.

Both are leases, which is why they are the same mechanism at two scopes. A
caller asks to run; it either gets the go-ahead or its prompt sits in the queue
until whoever is running finishes and drains it.

The turn itself is the ordinary `SimpleChatLoop`, emitting to the ordinary
`TurnStream`. Nothing here changes what a turn is - only who is allowed to
start one, and when.
"""
from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from shamsu.control.approvals import SharedApprovalBroker
from shamsu.control.store import (
    CANCELLED,
    DONE,
    LEASE_HEARTBEAT_SECONDS,
    MACHINE_LEASE_KEY,
    ControlStore,
    QueuedPrompt,
)

#: The whole machine's run slot, expressed as a lease so the install-wide gate
#: and the per-thread gate are the same code path.
MACHINE_SESSION = MACHINE_LEASE_KEY
MACHINE_WORKSPACE = MACHINE_LEASE_KEY

#: What `_start_worker` decided.
STARTED = "started"
ALREADY_DRAINING = "already-draining"
BUSY = "busy"


@dataclass(frozen=True)
class RunOutcome:
    accepted: bool
    queued: bool
    queue_id: int = 0
    reason: str = ""
    final: str = ""


class QueuedRunner:
    """Accepts prompts from any surface and runs them one at a time."""

    def __init__(
        self,
        store: ControlStore | None = None,
        *,
        surface: str = "web",
        broker: SharedApprovalBroker | None = None,
    ) -> None:
        self.store = store or ControlStore()
        self.surface = surface
        self.broker = broker or SharedApprovalBroker(self.store)
        self._workers: dict[tuple[str, str], threading.Thread] = {}
        self._turns: dict[tuple[str, str], Any] = {}
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._scheduler: threading.Thread | None = None
        self._wake = threading.Event()

    def start(self, *, recover_own_pid: bool = False) -> None:
        """Own queue dispatch independently of terminal input or browser connections."""
        with self._lock:
            if self._scheduler is not None and self._scheduler.is_alive():
                return
            self._stopping.clear()
            for item in self.store.recover_interrupted(include_own_pid=recover_own_pid):
                self._announce_failure(
                    Path(item.workspace), item.session_id,
                    RuntimeError("The service restarted during this run. Review changes before retrying."),
                )
            self._scheduler = threading.Thread(
                target=self._dispatch_pending, name="shamsu-queue", daemon=True,
            )
            self._scheduler.start()

    def _dispatch_pending(self) -> None:
        while not self._stopping.is_set():
            try:
                self.store.expire_approvals()
                for workspace, session_id in self.store.queued_sessions():
                    if self._stopping.is_set():
                        break
                    if self._start_worker(workspace, session_id) == STARTED:
                        break
            except Exception:
                # A transient DB lock must not permanently stop dispatch.
                pass
            self._wake.wait(0.5)
            self._wake.clear()

    # -- accepting -------------------------------------------------------

    def submit(
        self,
        workspace: Path | str,
        session_id: str,
        text: str,
        *,
        on_event: Callable[[str], None] | None = None,
    ) -> RunOutcome:
        """Take a prompt. Run it now if nothing is busy, else queue it.

        Always enqueues first. Deciding to run and *then* recording it would
        leave a turn nobody could see in the queue, and a crash between the two
        would lose the prompt entirely - the same durable-first rule the turn
        stream follows.
        """
        text = (text or "").strip()
        if not text:
            return RunOutcome(accepted=False, queued=False, reason="empty prompt")

        queue_id = self.store.enqueue(workspace, session_id, text, self.surface)
        # Only "I started the turn" counts as running now. A worker that was
        # already draining this thread means this prompt waits its turn behind
        # the one in flight - reporting that as running would have the surface
        # claim work had begun while it sat in the queue.
        if self._start_worker(workspace, session_id, on_event=on_event) == STARTED:
            return RunOutcome(accepted=True, queued=False, queue_id=queue_id)
        depth = self.store.queue_depth(workspace, session_id)
        return RunOutcome(
            accepted=True,
            queued=True,
            queue_id=queue_id,
            reason=self._busy_reason(workspace, session_id, depth),
        )

    def cancel(self, workspace: Path | str, session_id: str) -> bool:
        """Stop this thread's turn. False when this process is not running one."""
        with self._lock:
            loop = self._turns.get((str(Path(workspace).resolve()), session_id))
        return bool(loop is not None and loop.cancel())

    def _busy_reason(self, workspace: Path | str, session_id: str, depth: int) -> str:
        holder = self.store.lease_holder(workspace, session_id)
        if holder is not None:
            return f"queued - this thread is running on {holder.owner_surface} ({depth} waiting)"
        machine = self.store.lease_holder(MACHINE_WORKSPACE, MACHINE_SESSION)
        if machine is not None:
            return f"queued - another run is using the model ({depth} waiting)"
        return f"queued ({depth} waiting)"

    # -- running ---------------------------------------------------------

    def _start_worker(
        self,
        workspace: Path | str,
        session_id: str,
        *,
        on_event: Callable[[str], None] | None = None,
    ) -> str:
        key = (str(Path(workspace).resolve()), session_id)
        with self._lock:
            if self._stopping.is_set():
                return BUSY
            existing = self._workers.get(key)
            if existing is not None and existing.is_alive():
                # Already draining this thread: the prompt will be picked up by
                # the loop that is running, but it is queued, not started.
                return ALREADY_DRAINING
            # A database lease is process-reentrant. Different worker threads
            # in this process must still share one model slot.
            if any(worker.is_alive() for worker in self._workers.values()):
                return BUSY
            machine = self.store.lease_holder(MACHINE_WORKSPACE, MACHINE_SESSION)
            if machine is not None:
                return BUSY
            if not self.store.acquire_lease(workspace, session_id, self.surface):
                return BUSY
            if not self.store.acquire_lease(
                MACHINE_WORKSPACE, MACHINE_SESSION, self.surface, reentrant=False,
            ):
                self.store.release_lease(workspace, session_id)
                return BUSY
            worker = threading.Thread(
                target=self._drain,
                args=(Path(workspace).resolve(), session_id, on_event),
                name=f"shamsu-run-{session_id[:12]}",
                daemon=True,
            )
            self._workers[key] = worker
            worker.start()
            return STARTED

    def _drain(
        self,
        workspace: Path,
        session_id: str,
        on_event: Callable[[str], None] | None,
    ) -> None:
        """Run every queued prompt for this thread, then let the lease go."""
        beat = _Heartbeat(self.store, workspace, session_id)
        beat.start()
        try:
            while not self._stopping.is_set():
                item = self.store.claim_next(workspace, session_id)
                if item is None:
                    break
                try:
                    self._run_one(workspace, session_id, item)
                    self.store.finish(item.queue_id, DONE)
                except asyncio.CancelledError:
                    # Stopped by the user. The loop has already said so.
                    self.store.finish(item.queue_id, CANCELLED)
                except Exception as exc:  # noqa: BLE001 - one bad turn is not the queue
                    self.store.finish(item.queue_id, CANCELLED)
                    self._announce_failure(workspace, session_id, exc)
                    if on_event is not None:
                        with_suppressed(on_event, f"run failed: {item.text[:80]}")
        finally:
            beat.stop()
            self.store.release_lease(workspace, session_id)
            self.store.release_lease(MACHINE_WORKSPACE, MACHINE_SESSION)
            with self._lock:
                self._workers.pop((str(workspace), session_id), None)
            self._wake.set()

    def _announce_failure(
        self, workspace: Path, session_id: str, exc: BaseException
    ) -> None:
        """Put a failed turn ON THE STREAM, so every surface stops waiting.

        The queue row was marked cancelled and nothing else was said. Surfaces
        render from the turn stream, so the browser saw `turn.start` and then
        silence for ever - a bubble that never resolves, which is what "the
        chat is out of sync" looks like from the outside. A turn that dies has
        to end as visibly as one that succeeds.
        """
        from shamsu.runtime.turn_stream import TurnEvent, TurnStream

        try:
            stream = TurnStream(workspace, session_id)
            detail = f"{type(exc).__name__}: {exc}"[:400]
            common = {
                "session_id": session_id,
                "workspace": str(workspace),
                "source": self.surface,
            }
            stream.publish(TurnEvent(seq=1, kind="error", text=detail, **common))
            stream.publish(
                TurnEvent(
                    seq=2,
                    kind="turn.end",
                    text="failed",
                    data={"status": "failed"},
                    **common,
                )
            )
        except Exception:  # noqa: BLE001 - saying so must not be a second failure
            return

    def _run_one(self, workspace: Path, session_id: str, item: QueuedPrompt) -> str:
        from shamsu.agents.chat_loop import _default_ollama_client
        from shamsu.agents.simple_chat import SimpleChatLoop, build_simple_tools
        from shamsu.llm.manager import OLLAMA_BASE_URL
        from shamsu.runtime.timeouts import TimeoutConfig
        from shamsu.runtime.turn_stream import TurnStream
        from shamsu.session.manager import SessionManager

        manager = SessionManager(workspace)
        logger = manager.resume_session(session_id)
        # Named here, on the logger the turn itself writes through: a second
        # copy of the metadata would be overwritten when the turn saves its own.
        manager.maybe_auto_title(logger, item.text, own_words=True)
        stream = TurnStream(workspace, session_id)
        approve = self.broker.approval_func(
            workspace=workspace,
            session_id=session_id,
            should_stop=lambda: self._stopping.is_set() or loop.stopping(),
        )
        # The ledger, which this surface did without. Every mutation a turn
        # makes is journalled through it - with hashes, and with the backup that
        # makes `/undo` possible - so a turn started in the browser or on the
        # phone was previously unrecoverable and invisible to `/runs`. The CLI
        # has passed one since simple mode shipped; this is the same wiring.
        from shamsu.action_ledger.ledger import start_run

        ledger = start_run(workspace, item.text, session_logger=logger, source=self.surface)
        tools = build_simple_tools(
            workspace,
            main_loop=None,
            console_approval=approve,
            session_logger=logger,
            action_ledger=ledger,
        )
        from shamsu.agents.simple_feedback import RunControlFeedback

        loop = SimpleChatLoop(
            workspace,
            client=_default_ollama_client(OLLAMA_BASE_URL, TimeoutConfig()),
            tools=tools,
            session_logger=logger,
            action_ledger=ledger,
            emit=stream.publish,
            source=self.surface,
            # Same wire as Telegram and the CLI: a steer sent while this turn
            # runs must reach the turn, not just be acknowledged at it.
            feedback=RunControlFeedback(ledger.run_id),
        )
        key = (str(workspace), session_id)
        with self._lock:
            self._turns[key] = loop
        try:
            result = asyncio.run(loop.run(item.text))
        except asyncio.CancelledError:
            ledger.finish("Stopped by the user.", status="cancelled")
            raise
        except BaseException as exc:
            ledger.fail(f"{type(exc).__name__}: {exc}")
            raise
        finally:
            with self._lock:
                self._turns.pop(key, None)
        if result.error:
            status = "failed"
        elif result.stopped or result.truncated:
            status = "partial"
        else:
            status = ledger.evidence_outcome()
        ledger.finish(result.final, status=status)
        return result.final

    # -- lifecycle -------------------------------------------------------

    def stop(self, timeout: float = 10.0) -> None:
        self._stopping.set()
        self._wake.set()
        scheduler = self._scheduler
        if scheduler is not None and scheduler is not threading.current_thread():
            scheduler.join(timeout=min(timeout, 2.0))
        with self._lock:
            workers = list(self._workers.values())
        for worker in workers:
            worker.join(timeout=timeout)

    def busy(self) -> bool:
        with self._lock:
            return any(worker.is_alive() for worker in self._workers.values())


class _Heartbeat(threading.Thread):
    """Keeps a lease alive while a turn runs.

    Without it a turn longer than the stale window would look abandoned and a
    second surface would take the thread out from under it - which is the exact
    failure the lease exists to prevent, arrived at from the other direction.
    """

    def __init__(self, store: ControlStore, workspace: Path, session_id: str) -> None:
        super().__init__(name="shamsu-lease-beat", daemon=True)
        self.store = store
        self.workspace = workspace
        self.session_id = session_id
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.wait(LEASE_HEARTBEAT_SECONDS):
            self.store.renew_lease(self.workspace, self.session_id)
            self.store.renew_lease(MACHINE_WORKSPACE, MACHINE_SESSION)

    def stop(self) -> None:
        self._stop.set()


def with_suppressed(callback: Callable[[Any], None], value: Any) -> None:
    try:
        callback(value)
    except Exception:  # noqa: BLE001
        pass
