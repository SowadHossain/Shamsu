"""Safe staging for files received from Telegram."""
from __future__ import annotations

import re
import shutil
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from shamsu.integrations.telegram.models import TelegramFile
from shamsu.safety.sandbox import Sandbox

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
#: Windows opens a device, not a file, for these names - with any ending.
DEVICE_NAME_RE = re.compile(r"(?:con|prn|aux|nul|com\d|lpt\d)(?:\.|$)", re.IGNORECASE)

FileDownloader = Callable[[TelegramFile, Path, int], Awaitable[Path]]


class FileTooLargeError(RuntimeError):
    """More arrived than the limit allows, whatever size was announced."""


@dataclass(frozen=True)
class StagedTelegramFile:
    ok: bool
    path: Path | None = None
    filename: str = ""
    reason: str = ""


class TelegramFileStager:
    def __init__(self, workspace: Path, *, max_upload_bytes: int = MAX_UPLOAD_BYTES) -> None:
        self.workspace = Path(workspace).resolve()
        self.sandbox = Sandbox(self.workspace)
        self.max_upload_bytes = max_upload_bytes
        self.root = self.sandbox.validate(Path(".shamsu") / "telegram" / "attachments")
        self.root.mkdir(parents=True, exist_ok=True)

    async def stage(self, document: TelegramFile, download: FileDownloader) -> StagedTelegramFile:
        """Download *document* into the project. Nothing is left behind if that fails."""
        filename = sanitize_filename(document.file_name)
        too_large = StagedTelegramFile(
            False,
            filename=filename,
            reason=f"{filename} is too large. The limit is {self.max_upload_bytes // (1024 * 1024)} MB.",
        )
        if document.file_size > self.max_upload_bytes:
            return too_large
        target_dir = self.sandbox.validate(Path(".shamsu") / "telegram" / "attachments" / uuid.uuid4().hex[:12])
        target_dir.mkdir(parents=True, exist_ok=True)
        target = self.sandbox.validate(target_dir / filename)
        try:
            target.relative_to(self.root)
        except ValueError:
            return StagedTelegramFile(False, reason="Attachment path escaped the staging directory.")
        kept = False
        try:
            await download(document, target, self.max_upload_bytes)
            size = target.stat().st_size
            kept = size > 0 and document.file_size in (0, size)
        except FileTooLargeError:
            return too_large
        except (RuntimeError, OSError):
            pass  # answered below; the transport has already hidden the token
        finally:
            if not kept:
                shutil.rmtree(target_dir, ignore_errors=True)
        if not kept:
            return StagedTelegramFile(
                False, filename=filename, reason=f"I could not download {filename}. Please send it again."
            )
        return StagedTelegramFile(True, path=target, filename=filename)

    def relative(self, path: Path) -> str:
        return path.relative_to(self.workspace).as_posix()


def sanitize_filename(name: str) -> str:
    basename = Path(name or "attachment").name
    clean = SAFE_NAME_RE.sub("_", basename).strip("._")
    if DEVICE_NAME_RE.match(clean):
        clean = f"file_{clean}"
    return _shortened(clean) or "attachment"


def _shortened(name: str, limit: int = 160) -> str:
    """Cut the middle of a long name: the ending says how to open the file."""
    if len(name) <= limit:
        return name
    ending = Path(name).suffix[:20]
    return name[: limit - len(ending)] + ending

