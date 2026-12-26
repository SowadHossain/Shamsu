"""
Rollback for the Patch/File Mutation Engine: restores every file touched by
a transaction back to its pre-mutation state, using the backups recorded in
that transaction's manifest.json. Never guesses - if a backup is missing for
a file the manifest says was touched, rollback stops and reports it instead
of silently leaving the workspace half-restored.

`plan_undo`/`undo_path` are the per-file version behind the web page's Undo.
They step back only through edits that follow on from one another, so an edit
made by hand is never thrown away.
"""
from __future__ import annotations

import shutil
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from shamsu.patch.transactions import TransactionWorkspace, _hash_file
from shamsu.safety.sandbox import Sandbox, SecurityError


def latest_undoable_transaction(workspace_root: Path) -> tuple[str, dict] | None:
    """The most recent transaction that can still be rolled back, or None.

    Every model-driven write already opens its own transaction (backup + hash),
    so an undo path existed all along - it just required knowing that
    `/patch rollback` exists AND digging the right id out of `.shamsu/mutations`.
    Nobody does that in the moment their code just got mangled (gap G2). This
    resolves "the last change" so `/undo` can.

    Ordering uses the manifest's `created_at` (microsecond ISO), NOT the id.
    Ids only carry `%Y%m%dT%H%M%S` - second resolution - so two writes in the
    same second sort by their random uuid suffix, which would make `/undo`
    revert an arbitrary one of them. Agent writes are routinely sub-second
    apart, so that is the common case, not an edge case.
    """
    manifests = load_transactions(workspace_root)
    already_undone = {
        (transaction_id, path)
        for manifest in manifests
        for transaction_id, path in _undone_by(manifest)
    }
    candidates: list[tuple[str, str, dict]] = []
    for manifest in manifests:
        transaction_id = manifest["transaction_id"]
        touched = manifest.get("touched_files") or []
        # An undo made on the web page is not a change to undo, and neither is
        # an edit it already took back.
        if _is_undo(manifest) or (
            touched and all((transaction_id, path) in already_undone for path in touched)
        ):
            continue
        candidates.append((str(manifest.get("created_at", "")), transaction_id, manifest))
    if not candidates:
        return None
    # created_at first; the id breaks exact ties deterministically.
    created_at, transaction_id, manifest = max(candidates, key=lambda item: (item[0], item[1]))
    return transaction_id, manifest


def rollback_transaction(workspace_root: Path, transaction_id: str) -> tuple[bool, str]:
    workspace_root = Path(workspace_root).resolve()
    store = TransactionWorkspace(workspace_root)
    manifest = store.load_manifest(transaction_id)
    if manifest is None:
        return False, f"Unknown transaction: {transaction_id}"
    if manifest.get("status") == "rolled_back":
        return False, f"Transaction {transaction_id} was already rolled back."

    sandbox = Sandbox(workspace_root)
    transaction_dir = store.mutations_root / transaction_id
    before_hashes: dict = manifest.get("before_hashes", {})
    backups: dict = manifest.get("backups", {})
    restored: list[str] = []

    for relative_path in manifest.get("touched_files", []):
        try:
            target = sandbox.validate(relative_path)
        except SecurityError as exc:
            return False, f"Rollback aborted, unsafe path recorded in manifest: {exc}"

        existed_before = relative_path in before_hashes and before_hashes[relative_path] is not None
        if not existed_before:
            # This path did not exist before the transaction (a create, or the
            # destination of a rename/move) - rolling back means removing it.
            if target.is_file():
                target.unlink()
            elif target.is_dir():
                try:
                    target.rmdir()
                except OSError:
                    pass  # non-empty directory: leave it, nothing unsafe about that
            restored.append(relative_path)
            continue

        backup_rel = backups.get(relative_path)
        if not backup_rel:
            return False, f"Rollback aborted: no backup recorded for {relative_path}."
        backup_path = transaction_dir / backup_rel
        if not backup_path.exists():
            return False, f"Rollback aborted: backup file missing for {relative_path}."
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(backup_path, target)
        restored.append(relative_path)

    store.finalize(transaction_id, "rolled_back", error="")
    _queue_code_memory_refresh(workspace_root)
    return True, f"Restored {len(restored)} file(s) from transaction {transaction_id}."


UNDO_OP = "undo"


def _is_undo(manifest: dict) -> bool:
    return any(op.get("op") == UNDO_OP for op in manifest.get("operations") or [])


def _undone_by(manifest: dict) -> list[tuple[str, str]]:
    return [
        (transaction_id, path)
        for op in manifest.get("operations") or []
        if op.get("op") == UNDO_OP
        for path in op.get("paths") or []
        for transaction_id in op.get("undone") or []
    ]


def load_transactions(workspace_root: Path) -> list[dict]:
    """Every change that still stands, oldest first."""
    store = TransactionWorkspace(Path(workspace_root).resolve())
    ids = store.list_transaction_ids()
    # A long-lived project has thousands of small files here, and a virus
    # scanner looks at each one as it is opened. Waiting for one at a time took
    # seconds.
    with ThreadPoolExecutor(max_workers=8) as pool:
        manifests = list(pool.map(store.load_manifest, ids))
    found = [
        {**manifest, "transaction_id": transaction_id}
        for transaction_id, manifest in zip(ids, manifests, strict=True)
        if manifest is not None and manifest.get("status") != "rolled_back"
    ]
    return sorted(found, key=lambda item: (str(item.get("created_at", "")), item["transaction_id"]))


@dataclass(frozen=True)
class UndoPlan:
    """How far back one file can go. `backup` is None when it did not exist."""

    paths: tuple[str, ...] = ()
    undone: tuple[str, ...] = ()
    backups: dict[str, Path | None] = field(default_factory=dict)
    #: Shamsu did edit this file, but something else has changed it since.
    edited_since: bool = False

    @property
    def possible(self) -> bool:
        return bool(self.undone)


def plan_undo(
    workspace_root: Path,
    relative_path: str,
    manifests: list[dict] | None = None,
    committed: Collection[str | None] = (),
) -> UndoPlan:
    """Work out what undoing Shamsu's edits to *relative_path* would restore.

    Walks back from the newest edit while each one left the file exactly as the
    next one found it. A gap means somebody else edited in between, and going
    past it would lose their work. *committed* holds the hashes of the version in
    the last commit (None: no such file); undo never goes behind that one.
    """
    root = Path(workspace_root).resolve()
    manifests = load_transactions(root) if manifests is None else manifests
    mutations = TransactionWorkspace(root).mutations_root
    current = _hash_file(Sandbox(root).validate(relative_path))
    if current in committed:
        return UndoPlan()
    skip: set[str] = set()
    undone: list[str] = []
    paths: tuple[str, ...] = (relative_path,)
    backups: dict[str, Path | None] = {}
    wanted: dict[str, str | None] = {}
    edited_since = False
    for manifest in reversed(manifests):
        if relative_path not in (manifest.get("touched_files") or []):
            continue
        if manifest.get("status") in {"failed", "pending"} or manifest["transaction_id"] in skip:
            continue
        if (manifest.get("after_hashes") or {}).get(relative_path) != current:
            edited_since = not undone
            break
        if _is_undo(manifest):
            skip.update(item for item, path in _undone_by(manifest) if path == relative_path)
            continue
        moved = any(op.get("op") in {"move_file", "rename_file"} for op in manifest["operations"])
        if moved and undone:
            break  # first the edits made after the move, then the move itself
        touched = tuple(manifest["touched_files"]) if moved else (relative_path,)
        if moved and not _is_as_left(root, manifest, touched):
            break
        before = manifest.get("before_hashes") or {}
        found = {
            path: _backup_file(mutations / manifest["transaction_id"], manifest, path)
            for path in touched
        }
        if any(before.get(path) and found[path] is None for path in touched):
            break  # the backup is gone, so this step cannot be taken back
        undone.append(manifest["transaction_id"])
        paths, backups, wanted = touched, found, before
        current = before.get(relative_path)
        if moved or current in committed:
            break
    # A damaged backup is worse than none: it would be written over good work.
    if any(backup and _hash_file(backup) != wanted[path] for path, backup in backups.items()):
        return UndoPlan()
    return UndoPlan(paths, tuple(undone), backups, edited_since)


def _is_as_left(root: Path, manifest: dict, paths: tuple[str, ...]) -> bool:
    after = manifest.get("after_hashes") or {}
    return all(_hash_file(root / path) == after.get(path) for path in paths)


def _backup_file(directory: Path, manifest: dict, path: str) -> Path | None:
    recorded = (manifest.get("backups") or {}).get(path)
    backup = directory / recorded if recorded else None
    return backup if backup is not None and backup.is_file() else None


def undo_path(
    workspace_root: Path,
    relative_path: str,
    committed: Collection[str | None] = (),
) -> str:
    """Take back Shamsu's edits to one file. Returns an id for `redo`."""
    from shamsu.patch.safety import validate_mutation_path

    root = Path(workspace_root).resolve()
    plan = plan_undo(root, relative_path, committed=committed)
    if plan.edited_since:
        raise ValueError(
            f"{relative_path} was changed again after Shamsu edited it, "
            "so undoing would lose that work."
        )
    if not plan.possible:
        raise ValueError(f"Shamsu has no edit to undo in {relative_path}.")
    sandbox = Sandbox(root)
    targets = {path: validate_mutation_path(sandbox, path) for path in plan.paths}
    store = TransactionWorkspace(root)
    transaction_id = store.begin(
        f"Undo: {relative_path}",
        [{"op": UNDO_OP, "path": relative_path, "paths": list(plan.paths), "undone": list(plan.undone)}],
        destructive=True,
    )
    for path in targets:
        store.backup_file(transaction_id, path)
    try:
        for path, target in targets.items():
            backup = plan.backups[path]
            if backup is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(backup, target)
    except OSError as exc:
        for path in targets:
            store.record_after(transaction_id, path)
        rollback_transaction(root, transaction_id)
        raise ValueError(f"Could not undo {relative_path}: {exc}") from exc
    for path in targets:
        store.record_after(transaction_id, path)
    store.finalize(transaction_id, "applied")
    _queue_code_memory_refresh(root)
    return transaction_id


def redo(workspace_root: Path, transaction_id: str) -> None:
    """Put back what `undo_path` took away, unless the file has changed since."""
    root = Path(workspace_root).resolve()
    manifest = next(
        (item for item in load_transactions(root) if item["transaction_id"] == transaction_id), None
    )
    if manifest is None or not _is_undo(manifest):
        raise ValueError("There is no undo to take back.")
    if not _is_as_left(root, manifest, tuple(manifest["touched_files"])):
        raise ValueError("The file has changed since, so putting the old edit back would lose work.")
    done, message = rollback_transaction(root, transaction_id)
    if not done:
        raise ValueError(message)


def _queue_code_memory_refresh(workspace_root: Path) -> None:
    """Best-effort: never let code-memory bookkeeping break a rollback."""
    try:
        from shamsu.abstract.service import AbstractService

        AbstractService(workspace_root).queue_refresh()
    except Exception:
        pass
