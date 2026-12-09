"""The sentry's own Telegram bot: alerts to one chat, and an Acknowledge button.

It uses a bot token that only the sentry holds (AHQ_SENTRY_TELEGRAM_TOKEN), never Agent
HQ's notification channels, so nothing in Agent HQ can mute, read or edit its alerts. Only
button presses from the configured chat (AHQ_SENTRY_TELEGRAM_CHAT) are acted on.
"""

from __future__ import annotations

import html
import logging
import os
from typing import Any

import httpx

log = logging.getLogger("agent_hq.sentry.telegram")

ICON = {"critical": "🚨", "high": "⚠️", "medium": "🔶", "low": "🔹", "info": "ℹ️"}


class Telegram:
    def __init__(self, token: str, chat_id: str, api: str | None = None) -> None:
        self.token = token
        self.chat_id = str(chat_id or "")
        self.api = (api or os.environ.get("AHQ_SENTRY_TELEGRAM_API") or "https://api.telegram.org").rstrip("/")
        self.ok: bool | None = None
        self.last_error = ""
        self.sent = 0
        self.failed = 0
        self._offset = 0
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(40.0, connect=10.0))

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    async def close(self) -> None:
        await self.client.aclose()

    async def _call(self, method: str, **payload: Any) -> Any:
        r = await self.client.post(f"{self.api}/bot{self.token}/{method}", json=payload)
        data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or not data.get("ok"):
            raise RuntimeError(data.get("description") or f"HTTP {r.status_code}")
        return data.get("result")

    async def send(self, text: str, finding_id: int | None = None) -> int | None:
        """Send to the configured chat; the message ID, or None if it couldn't be sent."""
        if not self.configured:
            return None
        payload: dict[str, Any] = {"chat_id": self.chat_id, "text": text[:4000], "parse_mode": "HTML",
                                   "disable_web_page_preview": True}
        if finding_id is not None:
            payload["reply_markup"] = {"inline_keyboard": [[
                {"text": "Acknowledge", "callback_data": f"ack:{finding_id}"}]]}
        try:
            msg = await self._call("sendMessage", **payload)
            self.ok, self.last_error = True, ""
            self.sent += 1
            return msg.get("message_id") if isinstance(msg, dict) else None
        except Exception as e:
            self.ok, self.last_error = False, str(e)[:300]
            self.failed += 1
            log.warning("sentry alert not sent: %s", e)
            return None

    async def updates(self, wait: int = 25) -> list[dict[str, Any]]:
        """Button presses (and messages) since the last call, long-polling up to `wait` s."""
        if not self.configured:
            return []
        got = await self._call("getUpdates", offset=self._offset, timeout=wait,
                               allowed_updates=["callback_query", "message"])
        for u in got or []:
            self._offset = max(self._offset, int(u.get("update_id", 0)) + 1)
        return got or []

    async def answer(self, callback_id: str, text: str) -> None:
        try:
            await self._call("answerCallbackQuery", callback_query_id=callback_id, text=text[:190])
        except Exception as e:
            log.info("couldn't answer a button press: %s", e)

    async def mark_done(self, chat_id: Any, message_id: Any, text: str) -> None:
        try:
            await self._call("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id,
                             reply_markup={"inline_keyboard": [[{"text": text, "callback_data": "noop"}]]})
        except Exception as e:
            log.info("couldn't update the alert's button: %s", e)

    async def chats(self) -> list[dict[str, Any]]:
        """Chats that have messaged the bot (for setting AHQ_SENTRY_TELEGRAM_CHAT)."""
        got = await self._call("getUpdates", timeout=0)
        seen: dict[str, dict[str, Any]] = {}
        for u in got or []:
            chat = ((u.get("message") or u.get("channel_post") or {}).get("chat")) or {}
            if chat.get("id") is not None:
                seen[str(chat["id"])] = {"id": chat["id"], "type": chat.get("type"),
                                         "name": chat.get("title") or " ".join(
                                             x for x in (chat.get("first_name"), chat.get("last_name")) if x)
                                         or chat.get("username") or ""}
        return list(seen.values())


def esc(s: Any) -> str:
    return html.escape(str(s or ""), quote=False)


def finding_text(f: Any, link_base: str = "", repeat: int = 0) -> str:
    icon = ICON.get(f.severity, "•")
    head = f"{icon} <b>{esc(f.severity.upper())}</b> · {esc(f.rule)} {esc(_rule_title(f.rule))}"
    if repeat:
        head += f" (reminder {repeat})"
    lines = [head, f"<b>{esc(f.title)}</b>"]
    if f.agent_name or f.agent_id:
        lines.append(f"Agent: {esc(f.agent_name or f.agent_id)}")
    if f.count and f.count > 1:
        lines.append(f"Seen {f.count} times")
    if f.detail:
        lines.append(esc(f.detail[:900]))
    ref = f"Finding #{f.id}"
    if link_base:
        ref = f'<a href="{esc(link_base.rstrip("/"))}/reports/sentry?finding={f.id}">{ref}</a>'
    lines.append(ref)
    return "\n".join(lines)


def _rule_title(rid: str) -> str:
    from .rules import RULES

    return RULES.get(rid, {}).get("title", "")
