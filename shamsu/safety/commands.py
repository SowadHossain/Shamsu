"""
shamsu/safety/commands.py — Dev C owns this file.

Command risk classification + secret pattern detection. These lists
get extended throughout the project — treat them as living constants,
not a one-time Day 1 task.
"""
from __future__ import annotations

import re
import sys
from collections.abc import Callable

from shamsu.types import CommandRisk

SAFE_COMMANDS = {
    "pytest", "python -m pytest", "python manage.py test",
    "npm test", "npm run build", "npm run dev",
    "git status", "git diff", "git log --oneline",
    "make test",
}

MEDIUM_COMMANDS = {
    "pip install", "pip3 install", "python -m pip install",
    "python -m venv", "uv venv", "uv pip install",
    "npm install", "poetry add",
    "git checkout", "git merge",
    "python manage.py migrate", "python manage.py makemigrations",
    "python manage.py runserver",
}

BLOCKED_PATTERNS = [
    r"rm\s+-rf\s+[/~]",
    r"sudo", r"\bsu\s",
    r"chmod\s+-R\s+777",
    r"dd\s+if=", r"mkfs",
    r"shutdown", r"reboot",
    r"kill\s+-9\s+-1",
    r":\(\)\{.*\}",
    r"curl.*\|\s*bash",
    r"wget.*\|\s*sh",
    r">\s*/dev/sd",
]

SECRET_PATTERNS = [
    r"AKIA[0-9A-Z]{16}",                      # AWS key
    r"sk-[a-zA-Z0-9]{32,}",                   # OpenAI-style key
    r"ghp_[a-zA-Z0-9]{36}",                   # GitHub token
    r"-----BEGIN.*PRIVATE KEY[^-]*-----[\s\S]+?-----END.*PRIVATE KEY[^-]*-----",
    r"-----BEGIN.*PRIVATE KEY",
    r"password\s*=\s*['\"][^'\"]+",
    r'"password"\s*:\s*"[^"]+"',
    r"api_key\s*=\s*['\"][^'\"]+",
    r'"api_key"\s*:\s*"[^"]+"',
    r"secret\s*=\s*['\"][^'\"]+",
    r'"secret"\s*:\s*"[^"]+"',
    r"token\s*=\s*['\"][^'\"]+",
    r'"token"\s*:\s*"[^"]+"',
    r"SECRET_KEY\s*=\s*['\"][^'\"]+",         # Django-specific
    r'"SECRET_KEY"\s*:\s*"[^"]+"',             # Django-specific JSON logs
    r"[Aa]uthorization\s*:\s*(Bearer|Basic|Token)\s+\S+",  # HTTP auth headers
    r'"[Aa]uthorization"\s*:\s*"[^"]+"',
    r"postgresql://[^@]*:[^@]*@",
    r"mysql://[^@]*:[^@]*@",
    r"mongodb(\+srv)?://[^@]*:[^@]*@",
    # Unquoted assignments (`export API_KEY=abc`, `--token=abc`, `password: abc`).
    # The quoted forms above miss these, which is the shape a secret actually
    # takes in a pasted prompt or a shell command - and full prompts/CoT are now
    # written to .shamsu/runs/, so an unredacted value would land on disk.
    # Placed last: the quoted patterns consume their key name first, so these
    # only ever see what those left behind.
    r"(api[_-]?key|secret[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|passwd|secret|token)\s*[=:]\s*[^\s'\";,)]{4,}",
]


# Action types that MAY be auto-approved once the user chooses to remember
# a decision for them (see shamsu/safety/permission_store.py). Shell commands,
# deletions, and external network actions are never auto-approvable here,
# regardless of remembered choices — those always go through approval_func.
AUTO_APPROVABLE_ACTION_TYPES = {"file_write", "file_edit"}


def is_auto_approvable_action(action_type: str) -> bool:
    return action_type in AUTO_APPROVABLE_ACTION_TYPES


# Shell syntax and commands that can write into the current workspace. This is
# intentionally conservative: read-only requests may run tests and programs,
# but they may not smuggle a write past the file-tool guard via the shell.
_SHELL_WRITE_RE = re.compile(
    r"(?:^|\s)(?:>>?|[12]>>?|&>)\s*[^&|]"
    r"|\b(?:tee|out-file|set-content|add-content|new-item|remove-item|move-item|"
    r"copy-item|touch|mkdir|rmdir|del|erase|move|copy|rm|mv|cp)\b"
    r"|\b(?:pip3?\s+install|python3?\s+-m\s+(?:pip\s+install|venv)|"
    r"uv\s+(?:venv|sync|add|pip\s+install)|poetry\s+(?:add|install)|npm\s+install)\b",
    re.IGNORECASE,
)


# Code passed on the command line (`python -c`, `node -e`, `... | python`). What
# it does cannot be read off the command, so a read-only request refuses it
# rather than guessing. Running a file or a test suite is still allowed.
_INLINE_CODE_RE = re.compile(
    r"\b(?:python[\d.]*|py|node|deno|bun|ruby|perl|php)(?:\.exe)?\"?"
    r"(?:\s+-(?!-)[\w.=]*)*?\s+(?:-[a-z]*[ce]|-r|-p|--eval|--print|eval|-)(?=[\s\"']|$)"
    r"|\b(?:powershell|pwsh)(?:\.exe)?\b"
    r"|\b(?:bash|sh|zsh|cmd)(?:\.exe)?\s+[-/][a-z]*[ck]\b"
    r"|\|\s*(?:python[\d.]*|py|node|ruby|perl|php|bash|sh|cmd)(?:\.exe)?\s*(?:$|[&|;])",
    re.IGNORECASE,
)


def command_may_write_workspace(command: str) -> bool:
    """Whether a read-only request should refuse *command*.

    True when it visibly writes, or when it carries inline code that could.
    """
    text = command or ""
    return bool(_SHELL_WRITE_RE.search(text) or _INLINE_CODE_RE.search(text))


# Redirections that only merge or discard output.
_HARMLESS_REDIRECT_RE = re.compile(
    r"(?:2>&1|1>&2|(?:[12&])?>\s*(?:/dev/null|nul)(?=$|[\s&|;]))", re.IGNORECASE
)


def split_shell_command(command: str, *, windows: bool | None = None) -> list[str] | None:
    """The separate commands in one shell line, or None when that is unclear.

    An allowlist that only looks at how a line STARTS approves whatever follows
    `&`. None means "ask": substitutions, escapes, unbalanced quotes and
    redirections to a file are never worth guessing about.
    """
    windows = sys.platform == "win32" if windows is None else windows
    text = _HARMLESS_REDIRECT_RE.sub(" ", command or "").strip()
    pieces: list[str] = []
    current: list[str] = []
    quote = ""
    for index, char in enumerate(text):
        if char == "`" or text.startswith("$(", index):
            return None
        # `^` escapes in cmd.exe and `\\` before a quote or operator does in sh.
        if char == "^" and windows:
            return None
        if char == "\\" and text[index + 1 : index + 2] in {'"', "'", "&", "|", ";", "\n"}:
            return None
        if quote:
            quote = "" if char == quote else quote
            current.append(char)
            continue
        # cmd.exe does not treat single quotes as quotes.
        if char == '"' or (char == "'" and not windows):
            quote = char
            current.append(char)
        elif char in "<>()":
            return None
        elif char in "&|;\r\n":
            pieces.append("".join(current).strip())
            current = []
        else:
            current.append(char)
    if quote:
        return None
    pieces.append("".join(current).strip())
    return [piece for piece in pieces if piece] or None


# Read-only programs with an option that writes, deletes or runs something.
_WRITING_OPTION_RE = re.compile(
    r"\s(?:-delete|-exec(?:dir)?|-ok(?:dir)?|-fprint\w*|-fls|--output(?:=|\s)|--ext-diff)",
    re.IGNORECASE,
)


def every_command_is(command: str, safe: Callable[[str], bool]) -> bool:
    """Whether *safe* holds for each separate command in a shell line."""
    pieces = split_shell_command(command)
    return pieces is not None and all(
        safe(piece) and not _WRITING_OPTION_RE.search(piece) for piece in pieces
    )


def _starts_with(command: str, prefixes: set[str]) -> bool:
    return any(command == prefix or command.startswith(prefix + " ") for prefix in prefixes)


def classify_command(cmd: str) -> CommandRisk:
    for pattern in BLOCKED_PATTERNS:
        if re.search(pattern, cmd, re.IGNORECASE):
            return CommandRisk.BLOCKED
    if every_command_is(
        cmd, lambda piece: _starts_with(_classification_view(piece), SAFE_COMMANDS)
    ):
        return CommandRisk.SAFE
    return CommandRisk.MEDIUM  # unknown commands default to requiring approval


def _classification_view(command: str) -> str:
    """Normalize known project-environment wrappers without weakening policy."""
    normalized = command.strip()
    normalized = re.sub(r"^(?:poetry|uv)\s+run\s+", "", normalized, flags=re.IGNORECASE)
    normalized = re.sub(
        r"""^(?:"[^"]*\.venv[\\/](?:Scripts|bin)[\\/]python(?:\.exe)?"
        |[^\s"']*\.venv[\\/](?:Scripts|bin)[\\/]python(?:\.exe)?)""",
        "python",
        normalized,
        flags=re.IGNORECASE | re.VERBOSE,
    )
    normalized = re.sub(
        r"""^(?:"[^"]*\.venv[\\/](?:Scripts|bin)[\\/]pip(?:\.exe)?"
        |[^\s"']*\.venv[\\/](?:Scripts|bin)[\\/]pip(?:\.exe)?)""",
        "pip",
        normalized,
        flags=re.IGNORECASE | re.VERBOSE,
    )
    return normalized.lower()


def redact(text: str) -> str:
    for pattern in SECRET_PATTERNS:
        text = re.sub(pattern, "[REDACTED]", text, flags=re.IGNORECASE)
    return text
