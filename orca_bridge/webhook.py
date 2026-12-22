"""Webhook payload construction, secret redaction, and HTTP delivery."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import aiohttp

from .auth import SenderContext
from .config import ReplyServerConfig

_URL_RE = re.compile(r"https?://\S+", flags=re.IGNORECASE)


def redact_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """Scrub explicit secrets and all HTTP(S) URLs from log/error strings."""
    cleaned = str(text or "")
    for secret in secrets:
        value = str(secret or "").strip()
        if value:
            cleaned = cleaned.replace(value, "[REDACTED]")
    return _URL_RE.sub("[REDACTED_URL]", cleaned)


def build_webhook_payload(
    *,
    request_id: str,
    route: str,
    command: str,
    text: str,
    raw_text: str,
    quote_text: str,
    attachments: list[dict[str, str]],
    sender_ctx: SenderContext,
    reply_config: ReplyServerConfig,
    timestamp: str | None = None,
    conversation_id: str = "",
    turn: int = 1,
    is_new_conversation: bool = False,
    previous_request_id: str = "",
    trigger_mode: str = "command",
    merged_messages: int = 1,
) -> dict[str, Any]:
    """Build standard schema v1 webhook payload (never includes auth_token)."""
    ts = timestamp or datetime.now().astimezone().isoformat()
    chat_type = "private" if sender_ctx.is_private else "group"
    return {
        "source": "astrbot_orca_bridge",
        "schema_version": 1,
        "request_id": request_id,
        "route": route,
        "command": command,
        "text": text,
        "raw_text": raw_text,
        "quote_text": quote_text,
        "attachments": list(attachments),
        "platform": {
            "name": sender_ctx.platform_name,
            "id": sender_ctx.platform_id,
        },
        "chat": {
            "type": chat_type,
            "group_id": "" if sender_ctx.is_private else sender_ctx.group_id,
            "session_id": sender_ctx.session_id,
            "umo": sender_ctx.umo,
        },
        "sender": {
            "id": sender_ctx.sender_id,
            "name": sender_ctx.sender_name,
            "is_admin": sender_ctx.is_admin,
        },
        "conversation": {
            "id": conversation_id or request_id,
            "turn": max(1, int(turn)),
            "is_new": bool(is_new_conversation),
            "previous_request_id": previous_request_id,
            "trigger_mode": trigger_mode,
            "merged_messages": max(1, int(merged_messages)),
        },
        "reply": {
            "enabled": reply_config.enabled,
            "url": reply_config.reply_url,
            "reply_id": request_id,
            "umo": sender_ctx.umo,
        },
        "timestamp": ts,
    }


@dataclass(frozen=True)
class WebhookResult:
    """Outcome of a webhook POST delivery."""

    ok: bool
    status: int | None
    error: str = ""


class WebhookClient:
    """Reusable async HTTP client for outbound Orca webhook calls."""

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def post(
        self,
        webhook_url: str,
        payload: dict[str, Any],
        *,
        timeout_seconds: int = 15,
    ) -> WebhookResult:
        """POST JSON payload to an http(s) webhook without leaking the URL."""
        url = str(webhook_url or "").strip()
        if not url.startswith(("http://", "https://")):
            return WebhookResult(ok=False, status=None, error="Webhook URL 无效")

        timeout = aiohttp.ClientTimeout(total=max(1, int(timeout_seconds)))
        try:
            session = await self._get_session()
            async with session.post(url, json=payload, timeout=timeout) as resp:
                status = int(resp.status)
                # Drain body cleanly for keep-alive reuse without logging content.
                await resp.read()
                if 200 <= status < 300:
                    return WebhookResult(ok=True, status=status)
                return WebhookResult(ok=False, status=status, error=f"HTTP {status}")
        except TimeoutError:
            return WebhookResult(ok=False, status=None, error="请求超时")
        except aiohttp.ClientError as exc:
            return WebhookResult(
                ok=False,
                status=None,
                error=f"网络请求失败 ({type(exc).__name__})",
            )
