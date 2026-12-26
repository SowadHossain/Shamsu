"""Resolve arbitrary PRD section headings onto the extractor's vocabulary.

``extract_contract`` finds requirements by matching section headings against a
fixed list of names - ``"users and roles"``, ``"data model"``, ``"features"``.
Real PRDs name their sections freely. A document that says "User Types and
Roles" instead of "Users & Roles", and "Member Management" instead of
"Features", matches nothing, and a section SHAMSU cannot match is a section
SHAMSU cannot see. When every heading misses, extraction yields zero entities
and zero features, and the compiled plan contains nothing to build.

Resolution runs in two layers:

* :func:`resolve_headings` - a deterministic token match. Free, synchronous,
  and enough for headings that merely reword a known section ("User Types and
  Roles" -> ``users and roles``).
* :func:`resolve_headings_with_model` - a model pass over whatever the token
  match could not place. This is what recognises that "Circulation Management"
  is a feature section, which no amount of string matching can know.

Both layers only ever produce *aliases*; :func:`apply_heading_aliases` rewrites
the parsed sections so the existing deterministic extractors run unchanged.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Iterable, Mapping

from shamsu.types import ParsedPRD

_HEADING_NUMBER_RE = re.compile(r"^\d+(?:\.\d+)*\.?\s+")

# Words that carry no matching signal. Dropping them lets "User Types and
# Roles" and "Users & Roles" compare on {user, type, role} vs {user, role}.
_STOPWORDS = frozenset(
    {
        "a", "an", "and", "the", "of", "for", "to", "in", "on", "with", "or",
        "its", "their", "all", "any", "by", "at", "from", "into", "per",
    }
)

# Every heading name the extractors match on. Keep in sync with the terms
# passed to ``contract._section_lines`` and ``extractor._is_entity_container_heading``.
CANONICAL_TERMS: tuple[str, ...] = (
    "product summary",
    "overview",
    "target users",
    "users and roles",
    "user roles",
    "roles",
    "mechanics",
    "gameplay",
    "controls",
    "input",
    "features",
    "functional requirements",
    "core workflows",
    "core features and user flows",
    "admin flows",
    "teacher flows",
    "student flows",
    "screens",
    "frontend pages",
    "pages",
    "browser ui requirements",
    "script requirements",
    "demo data",
    "data model",
    "domain model",
    "entities",
    "database schema",
    "database requirements",
    "database characteristics",
    "foreign keys",
    "transactions",
    "backups",
    "authentication",
    "authentication and authorization",
    "user registration",
    "user login",
    "logout",
    "protected routes",
    "authentication security",
    "password security",
    "permissions and authorization",
    "permissions rules",
    "ownership validation",
    "unauthorized requests",
    "authorization security",
    "main user journey",
    "new user journey",
    "returning user journey",
    "data validation rules",
    "validation",
    "error handling",
    "validation errors",
    "common error types",
    "security requirements",
    "input security",
    "request protection",
    "secrets",
    "constraints",
    "non functional requirements",
    "performance requirements",
    "accessibility requirements",
    "responsive design requirements",
    "audit and logging requirements",
    "date and time handling",
    "testing requirements",
    "test requirements",
    "acceptance criteria",
    "acceptance",
    "out of scope",
    "out of scope for initial release",
    "non goals",
)

# A canonical term must explain at least this share of the heading's content
# words. Without a floor, the single word "features" would claim
# "Detailed Notes On Feature Flag Rollout Sequencing".
_MIN_COVERAGE = 0.34

# Words that pad a heading without narrowing what it is about. They are
# excluded from the coverage denominator, because otherwise a heading is
# punished for being verbose: "Comprehensive Feature Specifications" scored
# 1/3 = 0.33 against `features` and missed the floor by a hundredth, so a PRD
# whose entire feature list sat under it contributed zero features. Dropping
# the padding scores it 1/1. The floor still rejects genuinely different
# subjects - "Detailed Notes On Feature Flag Rollout Sequencing" keeps four
# content words and stays at 0.25.
_QUALIFIER_WORDS = frozenset(
    {
        "comprehensive",
        "complete",
        "detailed",
        "full",
        "general",
        "high",
        "key",
        "level",
        "main",
        "specification",
        "summary",
        "table",
    }
)

# Terms too generic to claim a heading on one shared word. "Financial Controls"
# is not game controls; "Backdated Transactions" is not a database transaction
# requirement. These still match exactly, just never fuzzily.
_EXACT_ONLY_TERMS = frozenset(
    {
        "controls",
        "input",
        "mechanics",
        "gameplay",
        "transactions",
        "backups",
        "secrets",
        "pages",
    }
)

@dataclass
class HeadingResolution:
    """Aliases from a PRD's own heading text to canonical extractor terms."""

    aliases: dict[str, str] = field(default_factory=dict)
    unresolved: list[str] = field(default_factory=list)
    already_canonical: list[str] = field(default_factory=list)

    @property
    def matched(self) -> int:
        return len(self.aliases) + len(self.already_canonical)


def normalize_heading(heading: str) -> str:
    """Lower-case a heading and strip numbering/punctuation.

    Mirrors ``contract._normalize_heading`` so an alias produced here matches
    the same way the extractor compares.
    """
    value = _HEADING_NUMBER_RE.sub("", heading.strip()).rstrip(":").lower()
    value = value.replace("&", " and ").replace("-", " ")
    return " ".join(re.sub(r"[^a-z0-9()]+", " ", value).split())


def _singular(token: str) -> str:
    if len(token) > 3 and token.endswith("ies"):
        return f"{token[:-3]}y"
    if len(token) > 4 and token.endswith("sses"):
        return token[:-2]
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _content_tokens(normalized: str) -> frozenset[str]:
    return frozenset(
        _singular(token)
        for token in normalized.split()
        if token and token not in _STOPWORDS
    )


def _matches_today(normalized: str) -> bool:
    """True when the extractor already finds this heading unaided."""
    return any(
        normalized == term or normalized.startswith(f"{term} ")
        for term in CANONICAL_TERMS
    )


def resolve_headings(headings: Iterable[str]) -> HeadingResolution:
    """Map headings onto canonical terms by token containment.

    A canonical term claims a heading when all of its content words appear in
    the heading. The most specific surviving term wins; a tie between terms
    that mean *different* things is left unresolved rather than guessed, so the
    model layer can decide. Synonyms that reduce to the same words ("users and
    roles" / "user roles") are not a real tie.
    """
    index = {
        term: _content_tokens(term)
        for term in CANONICAL_TERMS
        if term not in _EXACT_ONLY_TERMS
    }
    resolution = HeadingResolution()
    ordered = list(headings)

    for heading in ordered:
        normalized = normalize_heading(heading)
        if not normalized:
            continue
        if _matches_today(normalized):
            resolution.already_canonical.append(heading)
            continue

        tokens = _content_tokens(normalized)
        if not tokens:
            resolution.unresolved.append(heading)
            continue

        significant = (tokens - _QUALIFIER_WORDS) or tokens
        candidates: list[tuple[int, float, str]] = []
        for term, term_tokens in index.items():
            if not term_tokens or not term_tokens <= tokens:
                continue
            coverage = len(term_tokens - _QUALIFIER_WORDS) / len(significant)
            if coverage < _MIN_COVERAGE:
                continue
            candidates.append((len(term_tokens), coverage, term))

        if not candidates:
            resolution.unresolved.append(heading)
            continue

        candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        best = candidates[0]
        tied = [item for item in candidates if (item[0], item[1]) == (best[0], best[1])]
        # Distinct wording, identical words - "users and roles" vs "user roles"
        # - is one concept, not a contested match.
        if len({index[term] for _, _, term in tied}) > 1:
            resolution.unresolved.append(heading)
            continue
        resolution.aliases[heading] = best[2]

    _inherit_from_parent_headings(ordered, resolution)
    return resolution


_SECTION_NUMBER_RE = re.compile(r"^(?P<number>\d+(?:\.\d+)+)[.)]?\s")


def _inherit_from_parent_headings(
    ordered: list[str], resolution: HeadingResolution
) -> None:
    """Let a numbered subsection take its parent section's role.

    A PRD names its top-level section for the reader and its subsections for
    the subject: "3. Comprehensive Feature Specifications" holds no lines of
    its own, and every feature lives under "3.1 Item Listing Engine",
    "3.2 Auction Engine", "3.3 Fulfillment Lifecycle" - none of which look
    like anything the extractor knows. Resolving the parent and stranding its
    children finds the section but none of its content.

    Only exact numeric parentage counts ("3.1" under "3."), so this cannot
    reach across sections, and a subsection that resolved on its own keeps its
    own answer.
    """
    roles: dict[str, str] = {}
    for heading in ordered:
        number = _heading_number(heading)
        if not number:
            continue
        if heading in resolution.aliases:
            roles[number] = resolution.aliases[heading]
        elif heading in resolution.already_canonical:
            # Hand down the canonical term, not the heading's own wording:
            # "5.2 Database Schema (PostgreSQL DDL)" matches `database schema`
            # by prefix, and its children must inherit that name to be found.
            canonical = _canonical_prefix(normalize_heading(heading))
            if canonical:
                roles[number] = canonical

    if not roles:
        return

    still_unresolved: list[str] = []
    for heading in resolution.unresolved:
        match = _SECTION_NUMBER_RE.match(heading.strip())
        parent = roles.get(match.group("number").rsplit(".", 1)[0]) if match else None
        if parent:
            resolution.aliases[heading] = parent
        else:
            still_unresolved.append(heading)
    resolution.unresolved = still_unresolved


def _heading_number(heading: str) -> str:
    match = _HEADING_NUMBER_RE.match(heading.strip())
    return match.group(0).strip().rstrip(".") if match else ""


def _canonical_prefix(normalized: str) -> str:
    """The longest canonical term this already-matching heading starts with."""
    matches = [
        term
        for term in CANONICAL_TERMS
        if normalized == term or normalized.startswith(f"{term} ")
    ]
    return max(matches, key=len) if matches else ""


def apply_heading_aliases(
    parsed: ParsedPRD, aliases: Mapping[str, str]
) -> ParsedPRD:
    """Return *parsed* with aliased headings rewritten to canonical names.

    Sections that collapse onto the same canonical name are concatenated, which
    is what the extractor would have done had they been named that way.
    ``source_refs`` is remapped alongside so page provenance survives.
    """
    if not aliases:
        return parsed

    sections: dict[str, list[str]] = {}
    for heading, lines in parsed.sections.items():
        target = aliases.get(heading) or heading
        sections.setdefault(target, []).extend(lines)

    source_refs: dict[str, list] = {}
    for heading, refs in parsed.source_refs.items():
        target = aliases.get(heading) or heading
        source_refs.setdefault(target, []).extend(refs)

    return replace(parsed, sections=sections, source_refs=source_refs)


def resolve_parsed_headings(parsed: ParsedPRD) -> tuple[ParsedPRD, HeadingResolution]:
    """Deterministic-only resolution, applied. Safe to call anywhere."""
    resolution = resolve_headings(parsed.sections)
    return apply_heading_aliases(parsed, resolution.aliases), resolution
