"""Ask Telegram whether this bot works, and where it sends the bot's messages.

Telegram sends a bot's messages to one address. If another program has set its
own, Shamsu looks fine and receives nothing, so `probe()` reports the address.

Called only from an explicit button press, never on page load, because it costs
a round trip to `api.telegram.org` and the settings must open instantly.

**The token is in the URL**, which means it is in the string representation of
every httpx exception. Everything leaving this module goes through
:func:`_scrub` first. A "Telegram is unreachable" message that leaks the bot
token into a browser, a log file and a bug report would be a far worse failure
than the outage it was describing.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from shamsu.integrations.telegram.webhook import public_address

TELEGRAM_API_BASE = "https://api.telegram.org"

#: Short on purpose. This runs inside a request handler while someone watches a
#: spinner; a Telegram that needs longer than this is "unreachable" for the
#: purpose of answering "is my bot alive?".
PROBE_TIMEOUT_SECONDS = 8.0


@dataclass(frozen=True)
class BotProbe:
    """What Telegram says about this token, right now."""

    ok: bool
    bot_username: str = ""
    bot_name: str = ""
    webhook_url: str = ""
    pending_updates: int = 0
    webhook_last_error: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "bot_username": self.bot_username,
            "bot_name": self.bot_name,
            "webhook_url": self.webhook_url,
            "pending_updates": self.pending_updates,
            "webhook_last_error": self.webhook_last_error,
            "error": self.error,
        }


def probe(token: str, *, base_url: str = TELEGRAM_API_BASE, timeout: float = PROBE_TIMEOUT_SECONDS) -> BotProbe:
    """`getMe` + `getWebhookInfo` in one call, as a single verdict.

    Both or neither: a valid token says nothing about where the messages go.
    """
    if not str(token or "").strip():
        return BotProbe(False, error="no bot token configured")
    try:
        with httpx.Client(timeout=timeout) as client:
            me = _call(client, token, "getMe", base_url)
            hook = _call(client, token, "getWebhookInfo", base_url)
    except _ApiError as exc:
        return BotProbe(False, error=_scrub(str(exc), token))
    except Exception as exc:  # noqa: BLE001 - any transport failure is "unreachable"
        return BotProbe(False, error=_scrub(f"{type(exc).__name__}: {exc}", token))
    return BotProbe(
        ok=True,
        bot_username=str(me.get("username") or ""),
        bot_name=str(me.get("first_name") or ""),
        webhook_url=public_address(str(hook.get("url") or "")),
        pending_updates=int(hook.get("pending_update_count") or 0),
        webhook_last_error=_scrub(str(hook.get("last_error_message") or ""), token),
    )


class _ApiError(RuntimeError):
    """Telegram answered, and said no."""


def _call(
    client: httpx.Client,
    token: str,
    method: str,
    base_url: str,
) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}/bot{token}/{method}"
    response = client.post(url, json={})
    try:
        body = response.json()
    except ValueError:
        raise _ApiError(f"{method}: HTTP {response.status_code}, unreadable reply") from None
    if not body.get("ok"):
        description = str(body.get("description") or f"HTTP {response.status_code}")
        raise _ApiError(f"{method}: {description}")
    result = body.get("result")
    return result if isinstance(result, dict) else {}


def _scrub(text: str, token: str) -> str:
    """Remove the bot token from anything on its way out of this module."""
    cleaned = str(text or "")
    secret = str(token or "").strip()
    if secret:
        cleaned = cleaned.replace(secret, "<token>")
        # httpx sometimes reports only the path, and a token's leading numeric
        # id is enough to identify the bot on its own.
        head = secret.split(":", 1)[0]
        if head and head.isdigit():
            cleaned = cleaned.replace(f"/bot{head}", "/bot<token>")
    return cleaned
