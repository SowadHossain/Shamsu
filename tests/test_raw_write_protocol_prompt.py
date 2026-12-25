"""The raw-write protocol must actually reach the model that needs it.

This is the trap slice 1.4 exists to close. _TOOL_PROTOCOL_PROMPT - the only
place SHAMSU ever explained how to emit a tool call - is gated on
supports_native_tools=False. Every tier anchor carries supports_native_tools=True,
so qwen2.5-coder:7b-instruct and qwen3:8b have NEVER seen it. Its three examples
are read_file/run_command/ask_user, so nothing in the prompt ever taught a model
how to encode a multiline file. The model was then blamed for guessing wrong.
"""
from __future__ import annotations


from shamsu.runtime.models import model_supports_native_tools

NATIVE_TOOL_MODELS = ("qwen2.5-coder:7b-instruct", "qwen3:8b")


def test_the_tier_models_really_are_flagged_native():
    """Pins the premise. If this ever flips, the gating below changes meaning."""
    for name in NATIVE_TOOL_MODELS:
        assert model_supports_native_tools(name) is True, name
