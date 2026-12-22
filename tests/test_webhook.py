"""Tests for webhook payload schema, redaction, and HTTP delivery."""

from __future__ import annotations

import asyncio
import logging

import pytest
from aiohttp import web

from orca_bridge.auth import SenderContext
from orca_bridge.config import ReplyServerConfig
from orca_bridge.webhook import WebhookClient, build_webhook_payload, redact_secrets


def _sender() -> SenderContext:
    return SenderContext(
        sender_id="u_42",
        sender_name="Owner",
        platform_name="qq_official",
        platform_id="qq_1",
        is_admin=True,
        is_private=False,
        group_id="g_9",
        session_id="g_9",
        umo="qq_1:GroupMessage:g_9",
    )


def test_build_webhook_payload_schema_and_no_auth_token() -> None:
    reply_cfg = ReplyServerConfig(
        enabled=True,
        public_base_url="https://bridge.example.invalid:6189",
        auth_token="super-secret-reply-token",
    )
    payload = build_webhook_payload(
        request_id="req-123",
        route="review",
        command="复盘",
        text="分析视频",
        raw_text="/复盘 分析视频",
        quote_text="上一条内容",
        attachments=[{"type": "image", "name": "a.png", "url": "https://example.invalid/a.png"}],
        sender_ctx=_sender(),
        reply_config=reply_cfg,
        timestamp="2026-12-22T23:00:00+08:00",
    )
    assert payload == {
        "source": "astrbot_orca_bridge",
        "schema_version": 1,
        "request_id": "req-123",
        "route": "review",
        "command": "复盘",
        "text": "分析视频",
        "raw_text": "/复盘 分析视频",
        "quote_text": "上一条内容",
        "attachments": [{"type": "image", "name": "a.png", "url": "https://example.invalid/a.png"}],
        "platform": {"name": "qq_official", "id": "qq_1"},
        "chat": {
            "type": "group",
            "group_id": "g_9",
            "session_id": "g_9",
            "umo": "qq_1:GroupMessage:g_9",
        },
        "sender": {"id": "u_42", "name": "Owner", "is_admin": True},
        "conversation": {
            "id": "req-123",
            "turn": 1,
            "is_new": False,
            "previous_request_id": "",
            "trigger_mode": "command",
            "merged_messages": 1,
        },
        "reply": {
            "enabled": True,
            "url": "https://bridge.example.invalid:6189/reply",
            "reply_id": "req-123",
            "umo": "qq_1:GroupMessage:g_9",
        },
        "timestamp": "2026-12-22T23:00:00+08:00",
    }
    assert "super-secret-reply-token" not in str(payload)
    assert "auth_token" not in payload["reply"]

    payload_turn = build_webhook_payload(
        request_id="req-456",
        route="review",
        command="review",
        text="补充一句",
        raw_text="补充一句",
        quote_text="",
        attachments=[],
        sender_ctx=_sender(),
        reply_config=reply_cfg,
        timestamp="2026-12-22T23:05:00+08:00",
        conversation_id="conv-abc",
        turn=3,
        is_new_conversation=False,
        previous_request_id="req-123",
        trigger_mode="session",
        merged_messages=2,
    )
    assert payload_turn["conversation"] == {
        "id": "conv-abc",
        "turn": 3,
        "is_new": False,
        "previous_request_id": "req-123",
        "trigger_mode": "session",
        "merged_messages": 2,
    }


def test_redact_secrets_scrubs_urls_and_tokens() -> None:
    raw = "POST failed for https://hooks.example.invalid/abc?k=1 with tok_secret_xyz"
    cleaned = redact_secrets(raw, ("tok_secret_xyz",))
    assert "hooks.example.invalid" not in cleaned
    assert "tok_secret_xyz" not in cleaned
    assert "[REDACTED_URL]" in cleaned
    assert "[REDACTED]" in cleaned


@pytest.mark.asyncio
async def test_webhook_client_delivery_outcomes(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    received: list[dict] = []

    async def ok_handler(request: web.Request) -> web.Response:
        received.append(await request.json())
        return web.json_response({"accepted": True})

    async def fail_handler(_request: web.Request) -> web.Response:
        return web.Response(status=500, text="boom")

    app = web.Application()
    app.router.add_post("/ok/secret-path", ok_handler)
    app.router.add_post("/fail/secret-path", fail_handler)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    client = WebhookClient()
    try:
        r_ok = await client.post(
            f"http://127.0.0.1:{port}/ok/secret-path",
            {"hello": "orca"},
        )
        assert r_ok.ok is True
        assert r_ok.status == 200
        assert received == [{"hello": "orca"}]

        r_fail = await client.post(
            f"http://127.0.0.1:{port}/fail/secret-path",
            {"hello": "orca"},
        )
        assert r_fail.ok is False
        assert r_fail.status == 500
        assert r_fail.error == "HTTP 500"
        assert "secret-path" not in r_fail.error

        r_bad = await client.post("ftp://example.invalid/hook", {"x": 1})
        assert r_bad.ok is False
        assert r_bad.status is None

        async def slow_handler(_request: web.Request) -> web.Response:
            await asyncio.sleep(2.0)
            return web.json_response({"ok": True})

        slow_app = web.Application()
        slow_app.router.add_post("/slow/secret-path", slow_handler)
        slow_runner = web.AppRunner(slow_app, access_log=None)
        await slow_runner.setup()
        slow_site = web.TCPSite(slow_runner, "127.0.0.1", 0)
        await slow_site.start()
        slow_port = slow_site._server.sockets[0].getsockname()[1]
        try:
            r_to = await client.post(
                f"http://127.0.0.1:{slow_port}/slow/secret-path",
                {"x": 1},
                timeout_seconds=1,
            )
            assert r_to.ok is False
            assert r_to.status is None
            assert r_to.error == "请求超时"
        finally:
            await slow_runner.cleanup()
    finally:
        await client.close()
        await runner.cleanup()

    assert "secret-path" not in caplog.text
