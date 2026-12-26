"""One job at a time on this computer, whichever screen it was started from.

There is one model server and one graphics card, and two jobs in one project
overwrite each other's files. Every screen takes this slot before a job starts
and says who it is waiting for until it gets it.

The leases in `control.db` keep other processes out. They do not keep out a
second thread of the same process - the terminal can host Telegram - so `_TAKEN`
does that.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import sqlite3
import threading
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterator

from shamsu.control.store import LEASE_HEARTBEAT_SECONDS, MACHINE_LEASE_KEY, ControlStore

POLL_SECONDS = 0.5

LOST = "Stopped: another Shamsu started a job while this computer was asleep."

_NAMES = {
    "cli": "a terminal",
    "web": "the web page",
    "telegram": "Telegram",
    "script": "a script",
}

_TAKEN: set[str] = set()
_TAKEN_LOCK = threading.Lock()

#: Set while a job holds the slot, so work it starts itself does not wait for it.
_INSIDE: contextvars.ContextVar[bool] = contextvars.ContextVar("shamsu_job_slot", default=False)


class JobSlot:
    """The computer's one job slot, plus the chat the job belongs to."""

    def __init__(
        self,
        surface: str,
        workspace: Path | str = "",
        session_id: str = "",
        *,
        store: ControlStore | None = None,
    ) -> None:
        self.surface = surface
        self.workspace = workspace
        self.session_id = session_id
        self.store = store or ControlStore()
        self.held = False
        #: Another process took over, which only happens after this one was
        #: frozen for longer than a lease lasts - a laptop that slept.
        self.lost = False
        self.on_lost: Callable[[], Any] | None = None
        self._released = threading.Event()

    def take(self) -> bool:
        """Claim it now, or say it is not free."""
        key = str(self.store.db_path)
        with _TAKEN_LOCK:
            if key in _TAKEN:
                return False
            _TAKEN.add(key)
        try:
            self.held = self._claim()
        finally:
            if not self.held:
                with _TAKEN_LOCK:
                    _TAKEN.discard(key)
        if self.held:
            self.lost = False
            self._released.clear()
            threading.Thread(target=self._beat, name="shamsu-slot-beat", daemon=True).start()
        return self.held

    def _claim(self) -> bool:
        if not self._claim_machine():
            return False
        if not self.session_id or self.store.acquire_lease(
            self.workspace, self.session_id, self.surface
        ):
            return True
        self.store.release_lease(MACHINE_LEASE_KEY, MACHINE_LEASE_KEY)
        return False

    def _claim_machine(self) -> bool:
        return self.store.acquire_lease(
            MACHINE_LEASE_KEY, MACHINE_LEASE_KEY, self.surface, reentrant=False
        )

    def _beat(self) -> None:
        while not self._released.wait(LEASE_HEARTBEAT_SECONDS):
            try:
                kept = (
                    self.store.renew_lease(MACHINE_LEASE_KEY, MACHINE_LEASE_KEY)
                    or self._claim_machine()
                )
                if kept and self.session_id:
                    self.store.renew_lease(self.workspace, self.session_id)
            except sqlite3.Error:
                continue  # busy database; the next beat is well inside the limit
            if not kept and not self._released.is_set():
                self.lost = True
                if self.on_lost is not None:
                    self.on_lost()
                return

    def release(self) -> None:
        if not self.held:
            return
        self.held = False
        self._released.set()
        try:
            if self.session_id:
                self.store.release_lease(self.workspace, self.session_id)
            self.store.release_lease(MACHINE_LEASE_KEY, MACHINE_LEASE_KEY)
        finally:
            with _TAKEN_LOCK:
                _TAKEN.discard(str(self.store.db_path))

    def holder(self) -> str:
        """Who has it, in words a person can act on."""
        lease = self.store.lease_holder(MACHINE_LEASE_KEY, MACHINE_LEASE_KEY)
        if lease is None and self.session_id:
            lease = self.store.lease_holder(self.workspace, self.session_id)
        return _NAMES.get(lease.owner_surface, lease.owner_surface) if lease else "another job"

    def _try(self) -> str:
        """Take it, or name who has it. Empty means it is ours."""
        try:
            return "" if self.take() else self.holder()
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) and "busy" not in str(exc):
                raise
            return "another job"

    async def wait(self, say: Callable[[str], Any]) -> None:
        """Wait for the slot. Cancelling the task gives up the place."""
        told = ""
        while who := self._try():
            if who != told:
                say(f"Waiting: {who} is running a job.")
                told = who
            await asyncio.sleep(POLL_SECONDS)

    def wait_blocking(self, say: Callable[[str], Any], give_up: Callable[[], bool]) -> bool:
        """The same for a plain thread. False when *give_up* ended the wait."""
        told = ""
        while not give_up():
            who = self._try()
            if not who:
                return True
            if who != told:
                say(f"Waiting: {who} is running a job.")
                told = who
            self._released.wait(POLL_SECONDS)
        return False


@contextlib.contextmanager
def reserved_slot(
    surface: str, workspace: Path | str = "", session_id: str = ""
) -> Iterator[JobSlot]:
    """A slot to wait for inside the block, given back at the end of it."""
    slot = JobSlot(surface, workspace, session_id)
    running, task = asyncio.get_running_loop(), asyncio.current_task()
    slot.on_lost = lambda: running.call_soon_threadsafe(task.cancel)
    inside = _INSIDE.set(True)
    try:
        yield slot
    finally:
        _INSIDE.reset(inside)
        slot.release()


@contextlib.asynccontextmanager
async def job_slot(
    surface: str,
    workspace: Path | str,
    session_id: str,
    say: Callable[[str], Any],
) -> AsyncIterator[None]:
    """Hold the slot for the block. Does nothing inside a job that has it."""
    if _INSIDE.get():
        yield
        return
    with reserved_slot(surface, workspace, session_id) as slot:
        await slot.wait(say)
        try:
            yield
        except asyncio.CancelledError:
            if slot.lost:
                say(LOST)
            raise
