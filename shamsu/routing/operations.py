"""Deterministic operation parsing for multi-action developer prompts."""
from __future__ import annotations

import re


# Real file suffixes. The pattern above accepts ANY short trailing segment, so
# a dotted Python module path counted as a filename: "Import AbstractUser from
# django.contrib.auth.models" contributed `django.contrib.auth.models` AND
# `django.db` as targets, making a ONE-file request look like three and
# shredding it into composite steps (observed live 2026-08-02).
_FILE_SUFFIXES = frozenset(
    """py pyi ipynb js jsx ts tsx mjs cjs json jsonc yaml yml toml ini cfg conf env
    md markdown rst txt csv tsv sql db sqlite sqlite3 html htm css scss sass less
    prisma graphql gql properties proto gradle lock
    png jpg jpeg gif svg ico webp pdf docx doc xlsx lock sh bash ps1 bat cmd
    dockerfile gitignore go rs java kt rb php c h cpp hpp cs xml""".split()
)
_SPECIAL_FILE_PREFIXES = ("dockerfile.", "makefile.", ".env.")
_SPECIAL_FILE_NAMES = {
    "dockerfile",
    "makefile",
    "procfile",
    ".dockerignore",
    ".gitignore",
    ".gitattributes",
    ".npmrc",
    ".nvmrc",
    ".prettierrc",
    ".eslintrc",
    ".babelrc",
    ".editorconfig",
}


def looks_like_real_file(token: str) -> bool:
    """Whether a dotted token is a path rather than a module/attribute name.

    Public because the run contract needs the same judgement: two extractors
    disagreeing about what counts as a file meant a prompt could promise
    `config.settings` and then fail for not writing it.
    """
    normalized = token.replace("\\", "/")
    name = normalized.rsplit("/", 1)[-1].lower()
    if name in _SPECIAL_FILE_NAMES or any(name.startswith(prefix) for prefix in _SPECIAL_FILE_PREFIXES):
        return True
    if "/" in normalized:
        return True
    return normalized.rsplit(".", 1)[-1].lower() in _FILE_SUFFIXES


_IMPORT_CONTEXT_RE = re.compile(r"\b(?:from|import)\s+$", re.IGNORECASE)
