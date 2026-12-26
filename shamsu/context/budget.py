"""Context token budgeting.

Uses a vendored Qwen3 tokenizer when the lightweight `tokenizers` package and
asset are available. Falls back to the old char/4 estimate offline or in
minimal installs.
"""
from __future__ import annotations

import json
import os
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

# Effective budget = num_ctx * safety margin (leave room for response + tool
# metadata). v2.2 targets 8GB machines, so prompts stay tighter by default.
TOTAL_BUDGET_DEFAULT = 6000
PER_HOLE_BUDGET_DEFAULT = 3500

CHARS_PER_TOKEN_ESTIMATE = 4
TOKENIZER_ASSET = Path(__file__).resolve().parent / "assets" / "qwen3-tokenizer.json"

# Context windows for each local model in SHAMSU's cookbook (runtime/models.py).
# These are reference caps; the actual limit per call is determined by num_ctx
# in the generate options.  Unknown models fall back to SAFE_FALLBACK_CTX_WINDOW.
MODEL_CONTEXT_WINDOWS: dict[str, int] = {
    "gemma3:4b":                 131_072,
    "deepseek-r1:7b":             32_768,
    "qwen3:8b":                   32_768,
    # Native window is 262144; the real limit is VRAM, not the model - see
    # simple_chat.max_ctx(), which caps a call at 16384 (~6.2GB on an 8GB card).
    "qwen3.5:9b-q4_K_M":         262_144,
    "qwen2.5:3b-instruct":        32_768,
    "qwen2.5-coder:7b-instruct":  32_768,
    "qwen2.5-coder:3b-instruct":  32_768,
    "mistral-nemo:12b":          131_072,
    "qwen2.5-coder:14b":          32_768,
}

SAFE_FALLBACK_CTX_WINDOW = 8_192   # last resort, for a name nothing recognises

# Families, matched on a SUBSTRING of the tag, for every model not spelled
# exactly as one of the nine names above.
#
# The table was exact-match only, and the fallback below it is 8,192 - so
# `qwen2.5:3b-instruct-q4_K_M`, one quantisation suffix away from a listed
# model, asked for an 8k window. That is not a cosmetic default: at 8k with a
# 4k prompt the reply cap collapses to a couple of thousand tokens, which
# shrinks `max_write_chars` to its floor and makes every write of any size
# truncate. A pulled tag almost never matches a hardcoded string exactly - it
# carries a size, a quantisation, or a date - so the exact table was answering
# for the minority of real model names.
#
# Ordered: the FIRST match wins, so a longer, more specific pattern must come
# before the family it belongs to. Conservative where a family spans windows -
# these are what the model can be ASKED for, and `shared_num_ctx` still caps
# the answer at `DEFAULT_CHAT_CTX`, so an over-generous entry costs nothing
# while an under-generous one costs every write in the session.
MODEL_CONTEXT_PATTERNS: tuple[tuple[str, int], ...] = (
    ("qwen3.5", 262_144),
    ("qwen3", 32_768),
    ("qwen2.5-coder", 32_768),
    ("qwen2.5", 32_768),
    ("qwen", 32_768),
    ("deepseek-r1", 32_768),
    ("deepseek", 32_768),
    ("gemma3", 131_072),
    ("gemma", 8_192),
    ("mistral-nemo", 131_072),
    ("mistral", 32_768),
    ("mixtral", 32_768),
    ("codestral", 32_768),
    ("llama3.3", 131_072),
    ("llama3.2", 131_072),
    ("llama3.1", 131_072),
    ("llama3", 8_192),
    ("codellama", 16_384),
    ("phi4", 16_384),
    ("phi3.5", 131_072),
    ("phi3", 131_072),
    ("granite", 131_072),
    ("starcoder", 16_384),
    ("smollm", 8_192),
    ("olmo", 32_768),
    ("command-r", 131_072),
    ("glm", 131_072),
    ("devstral", 131_072),
    ("gpt-oss", 131_072),
)


def _reserve_output_tokens() -> int:
    """Headroom reserved for the model's response.

    Raised from 2048 because a mutation turn now emits a WHOLE FILE: the raw write
    envelope asks for complete file content, and 2048 tokens is roughly 200 lines,
    which real modules and templates routinely exceed. When the reserve is too
    small the prompt is allowed to grow until the response has nowhere to go, and
    the model's tool call is cut off mid-payload - the `json_truncated` failure in
    llm/output.py.

    Reserving space is the lever that MAKES room; `num_predict` cannot, and for
    a long time this docstring said therefore not to send one at all. That was
    half right. Sent at exactly this value it can never shrink the reply - it is
    the same number - while it does stop a runaway generation from eating into
    the window the prompt still needs. Sent SMALLER it would indeed cause the
    truncation it is meant to prevent, so `simple_chat._call_model` derives it
    from `output_reserve()` and never from anything else.
    """
    import os

    raw = os.environ.get("SHAMSU_RESERVE_OUTPUT_TOKENS", "").strip()
    if raw.isdigit() and int(raw) >= 512:
        return int(raw)
    return 4_096


RESERVE_OUTPUT_TOKENS = _reserve_output_tokens()
SAFETY_MARGIN_TOKENS = 512         # extra buffer against off-by-one token counts


# The window a chat session asks for when the model allows it. Kept here rather
# than in simple_chat so the LLM manager can agree with it without importing an
# agent module.
DEFAULT_CHAT_CTX = 32768

#: Below this the system prompt and one tool schema do not both fit, so a
#: smaller window produces a model that fails on its first call rather than a
#: model that thinks in a smaller space. The floor was written out separately in
#: `settings.chat_max_ctx`, `simple_chat.max_ctx` and the `/context window`
#: handler; three copies of a number is three chances to change two of them.
MIN_USABLE_CTX_WINDOW = 4096

#: The windows `/context window` offers and snaps to. Powers of two from the
#: floor up to `DEFAULT_CHAT_CTX` - the range where a local KV cache actually
#: fits on one card. Anything between them is almost always a typo, and a
#: window that differs from `chat_ctx_ceiling()` by even 18 tokens costs a full
#: model reload on every call that does not share it.
OFFERED_CTX_WINDOWS: tuple[int, ...] = (4096, 8192, 16384, 32768)


def ctx_window_for_model(model_name: str) -> int:
    """The window *model_name* may be asked for.

    The SERVER first, then the exact table, then the family, then 8k. Four steps
    rather than three because the table is thirty hand-written entries and a
    hand-written entry goes stale: measured 2026-08-30, `qwen3:8b` was listed at
    32,768 and really holds 40,960. Ollama reports the real number on
    `/api/tags` and it costs nothing to believe it.

    The server answer is CACHED and never fetched on this call - see
    `llm.capabilities`. A cache miss falls through to the table, which is also
    what happens with no server running, so nothing here can block or fail.

    The three table steps stay exactly as they were, because a model pulled by
    tag - `qwen2.5:3b`, `qwen2.5-coder:7b-instruct-q4_K_M` - matches the exact
    table only by luck, and the fallback it landed on shrank every cap
    downstream of it.
    """
    try:
        from shamsu.llm.capabilities import model_facts

        facts = model_facts(model_name)
        if facts is not None and facts.context_length >= MIN_USABLE_CTX_WINDOW:
            return facts.context_length
    except Exception:  # noqa: BLE001 - the table must always be reachable
        pass
    exact = MODEL_CONTEXT_WINDOWS.get(model_name)
    if exact:
        return exact
    lowered = (model_name or "").strip().lower()
    for pattern, window in MODEL_CONTEXT_PATTERNS:
        if pattern in lowered:
            return window
    return SAFE_FALLBACK_CTX_WINDOW


def chat_ctx_ceiling() -> int:
    """The context-window ceiling, from whichever source owns it.

    **env > settings.json > DEFAULT_CHAT_CTX**, and this is the ONLY place that
    order is written down. It used to be written twice - here, reading the
    environment alone, and in `simple_chat.max_ctx`, reading the environment
    AND the saved setting. So the moment anyone set a window from inside SHAMSU
    (`/context window`, the web panel, Telegram) the two disagreed, which is the
    one thing `shared_num_ctx` exists to prevent.

    Live 2026-08-30: a saved `chat_max_ctx` of 32786 - a typo for 32768 - had
    simple mode asking for 32786 while every `llm/manager.py` call asked for
    32768. Ollama reloads a ~6GB model whenever `num_ctx` changes, so every
    background call in the session paid for one.
    """
    raw = os.environ.get("SHAMSU_CHAT_MAX_CTX", "").strip()
    if raw.isdigit() and int(raw) >= MIN_USABLE_CTX_WINDOW:
        return int(raw)
    try:
        from shamsu.runtime.settings import chat_max_ctx

        chosen = chat_max_ctx()
    except Exception:  # noqa: BLE001 - a bad settings file is not a dead model
        chosen = None
    return chosen or DEFAULT_CHAT_CTX


def shared_num_ctx(model_name: str) -> int:
    """The ONE context window every SHAMSU call should ask for, per model.

    Ollama reloads a model whenever `num_ctx` changes. Three call sites in
    `llm/manager.py` defaulted to 8192 while simple mode asked for 32768, so any
    background call - memory, summaries, a health check - evicted the chat
    model and vice versa. Measured 2026-08-18, the Ollama server log alternated
    `n_ctx = 8192 -> 32768 -> 8192 ...` on EVERY call: a ~6GB reload each time,
    turning 5-15s replies into 74-107s.

    Capped per model, so a small model is never asked for more than it has.
    The ceiling comes from `chat_ctx_ceiling()`, which is what makes this agree
    with `simple_chat.max_ctx` by construction rather than by both remembering
    to read the same two places.
    """
    return min(ctx_window_for_model(model_name), chat_ctx_ceiling())


@lru_cache(maxsize=1024)
def _encoded_length(tokenizer: Any, text: str) -> int:
    """Cached because a budget pass re-counts every message each time one shrinks.

    Uncached, trimming a 120-message conversation encoded it 118 times over: 95
    seconds of a turn in which nothing else happened.
    """
    return len(tokenizer.encode(text).ids)


def count_tokens(text: str) -> int:
    """Count tokens with the vendored tokenizer, falling back to char/4."""
    tokenizer = _load_tokenizer()
    if tokenizer is not None:
        return _encoded_length(tokenizer, text)
    return max(len(text) // CHARS_PER_TOKEN_ESTIMATE, 0)


def fit_token_budget(text: str, max_tokens: int, suffix: str = "") -> str:
    """Fit the final text, including its marker, using the active tokenizer.

    Character ratios are not safe for Unicode, code or escaped JSON. Search
    prefixes and remeasure the actual returned string instead.
    """
    cap = max(0, max_tokens)
    if count_tokens(text) <= cap:
        return text
    if count_tokens(suffix) > cap:
        suffix = ""
    low, high = 0, len(text)
    best = suffix
    while low <= high:
        middle = (low + high) // 2
        candidate = text[:middle] + suffix
        if count_tokens(candidate) <= cap:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    return best


# What the chat template adds per message on top of its content: role markers
# and the special tokens that open and close a turn. Measured against Ollama's
# `prompt_eval_count` 2026-08-19, qwen3:8b:
#
#     1 message : ours  50   ollama  60    (+10)
#     3 messages: ours 152   ollama 170    (+6/msg)
#     6 messages: ours 305   ollama 332    (+4.5/msg)
#
# Eight is the middle of that range. It matters at scale, not per message: a
# 130-message session carries ~1,000 tokens of pure envelope that used to be
# counted as zero.
PER_MESSAGE_OVERHEAD = 8

# How far the calibration factor may move the budget. The factor corrects a
# structural estimate against ground truth, so a value far from 1.0 means
# something else is wrong - and trusting it blindly would either overflow the
# window (too low) or throw away most of the conversation (too high).
CALIBRATION_MIN = 0.8
CALIBRATION_MAX = 1.6


def _message_field(message: Any, key: str) -> Any:
    """Read *key* off a message, whether it is a mapping or an object.

    Both shapes are live: `ChatState` holds `ChatMessage` objects, `_call_model`
    builds plain dicts, and the tests script dicts. A counter that understands
    only one of them silently returns zero for the other, which is the exact
    class of bug this module exists to end.
    """
    if isinstance(message, dict):
        return message.get(key)
    return getattr(message, key, None)


def message_tokens(
    message: Any,
    token_counter: Callable[[str], int] | None = None,
    *,
    overhead: int = PER_MESSAGE_OVERHEAD,
) -> int:
    """Everything one message costs in the prompt - not just its text.

    `tool_calls` used to cost ZERO. An assistant turn whose content is empty but
    whose `write_file` payload carries a whole source file was counted as
    nothing at all; measured against Ollama, one such message was 341 tokens,
    and the two worst in a live session were 2,618 and 2,231. Across a
    130-message session that hid 9,795 tokens - 22% of the prompt - so the
    budget never trimmed, the window filled, and 19 generations were cut off
    mid-word with the harness reporting nothing was wrong.
    """
    counter = token_counter or count_tokens
    total = counter(str(_message_field(message, "content") or ""))
    tool_calls = _message_field(message, "tool_calls")
    if tool_calls:
        total += counter(json.dumps(tool_calls, default=str))
    return total + overhead


def messages_tokens(
    messages: Any,
    token_counter: Callable[[str], int] | None = None,
) -> int:
    """What a whole message list costs, envelope included."""
    return sum(message_tokens(message, token_counter) for message in messages)


def tool_schema_tokens(schemas: Any) -> int:
    """What the tool definitions cost. They ship on EVERY request.

    Counted nowhere before: the six simple-mode schemas are ~630 tokens that
    were spent on every single call and charged to no budget.
    """
    if not schemas:
        return 0
    return count_tokens(json.dumps(schemas, default=str))


def clamp_calibration(factor: float) -> float:
    """Keep a measured correction factor inside a range worth trusting."""
    try:
        value = float(factor)
    except (TypeError, ValueError):
        return 1.0
    return min(CALIBRATION_MAX, max(CALIBRATION_MIN, value))


@lru_cache(maxsize=1)
def _load_tokenizer():
    try:
        from tokenizers import Tokenizer
    except ModuleNotFoundError:
        return None
    if not TOKENIZER_ASSET.exists():
        return None
    try:
        tokenizer = Tokenizer.from_file(str(TOKENIZER_ASSET))
        # Used once here, so a release with a different API falls back to the
        # estimate instead of failing every turn (tokenizers 1.0 did).
        _ = tokenizer.encode("probe").ids
        return tokenizer
    except Exception:
        return None
