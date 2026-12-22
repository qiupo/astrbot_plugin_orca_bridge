"""Tests for reply_token generation, chunking, GET /health, and POST /reply."""

from __future__ import annotations

import stat
from pathlib import Path

import aiohttp
import pytest

from orca_bridge.config import ReplyServerConfig
from orca_bridge.reply_server import ReplyServer, resolve_auth_token, split_text_chunks
from orca_bridge.session_store import SessionStore


def test_resolve_auth_token_creates_0600_file_and_reuses(tmp_path: Path) -> None:
    token1, path1 = resolve_auth_token("", tmp_path)
    assert path1 == tmp_path / "reply_token.txt"
    assert len(token1) == 64  # 32 bytes hex
    mode = stat.S_IMODE(path1.stat().st_mode)
    assert mode == 0o600

    token2, path2 = resolve_auth_token("", tmp_path)
    assert token2 == token1
    assert path2 == path1

    configured, path3 = resolve_auth_token("  custom-token-abc  ", tmp_path)
    assert configured == "custom-token-abc"
    assert path3 is None


def test_split_text_chunks_smart_boundaries() -> None:
    text = "第一段内容。" * 5 + "\n\n" + "第二段内容。" * 5 + "\n" + "A" * 45
    chunks = split_text_chunks(text, 25)
    assert len(chunks) >= 4
    assert all(1 <= len(chunk) <= 25 for chunk in chunks)
    assert split_text_chunks("   ", 20) == []


@pytest.mark.asyncio
async def test_reply_server_endpoints_auth_and_chunking(tmp_path: Path) -> None:
    now = [1000.0]
    store = SessionStore(tmp_path / "sessions.db", clock=lambda: now[0])
    store.record(
        reply_id="req-valid",
        umo="wechat_native:FriendMessage:u1",
        route="review",
        sender_id="u1",
        platform_name="wechat_native",
        platform_id="wechat_native",
        ttl_hours=1,
    )
    store.record(
        reply_id="req-expired",
        umo="wechat_native:FriendMessage:u2",
        route="review",
        sender_id="u2",
        platform_name="wechat_native",
        platform_id="wechat_native",
        ttl_hours=1,
    )
    # Expire req-expired while keeping req-valid alive by recording a newer one after advancing.
    now[0] += 3601.0
    store.record(
        reply_id="req-valid",
        umo="wechat_native:FriendMessage:u1",
        route="review",
        sender_id="u1",
        platform_name="wechat_native",
        platform_id="wechat_native",
        ttl_hours=2,
    )

    sent: list[tuple[str, tuple[str, list[str]]]] = []
    send_flag = [True]

    async def fake_send(umo: str, chain: tuple[str, list[str]]) -> bool:
        sent.append((umo, chain))
        return send_flag[0]

    token = "test-reply-bearer-token"
    cfg = ReplyServerConfig(
        enabled=True,
        host="127.0.0.1",
        port=0,
        require_recent_session=True,
        allowed_reply_umos=("wechat_native:FriendMessage:fixed",),
        max_chunk_chars=20,
    )
    server = ReplyServer(
        config=cfg,
        auth_token=token,
        session_store=store,
        send_message=fake_send,
        list_platforms=lambda: [{"name": "wechat_native", "id": "wechat_native"}],
        build_message_chain=lambda txt, imgs: (txt, imgs),
    )
    await server.start()
    base = f"http://127.0.0.1:{server.bound_port}"
    headers = {"Authorization": f"Bearer {token}"}

    try:
        async with aiohttp.ClientSession() as client:
            # /health exposes no secrets
            async with client.get(f"{base}/health") as resp:
                assert resp.status == 200
                data = await resp.json()
                assert data == {
                    "ok": True,
                    "plugin": "astrbot_plugin_orca_bridge",
                    "version": "0.1.0",
                    "reply_enabled": True,
                    "platforms": [{"name": "wechat_native", "id": "wechat_native"}],
                }
                assert token not in str(data)

            # 401 when missing or wrong bearer token
            async with client.post(f"{base}/reply", json={"umo": "x", "text": "hi"}) as resp:
                assert resp.status == 401
            async with client.post(
                f"{base}/reply",
                headers={"Authorization": "Bearer wrong"},
                json={"umo": "x", "text": "hi"},
            ) as resp:
                assert resp.status == 401

            # 400 invalid JSON / missing fields / invalid image URL
            async with client.post(
                f"{base}/reply",
                headers=headers,
                data="{bad json",
            ) as resp:
                assert resp.status == 400
            async with client.post(
                f"{base}/reply",
                headers=headers,
                json={"text": "missing target"},
            ) as resp:
                assert resp.status == 400
            async with client.post(
                f"{base}/reply",
                headers=headers,
                json={"reply_id": "req-valid", "images": ["ftp://bad"]},
            ) as resp:
                assert resp.status == 400

            # 403 unauthorized / expired / mismatched reply_id + umo
            async with client.post(
                f"{base}/reply",
                headers=headers,
                json={"umo": "wechat_native:FriendMessage:stranger", "text": "hi"},
            ) as resp:
                assert resp.status == 403
            async with client.post(
                f"{base}/reply",
                headers=headers,
                json={"reply_id": "req-expired", "text": "hi"},
            ) as resp:
                assert resp.status == 403
            async with client.post(
                f"{base}/reply",
                headers=headers,
                json={
                    "reply_id": "req-valid",
                    "umo": "wechat_native:FriendMessage:other",
                    "text": "hi",
                },
            ) as resp:
                assert resp.status == 403

            # 200 valid reply_id with chunking + image attached to last chunk
            long_text = "第一段很长的消息内容。\n\n第二段也很长的消息内容。\n\n第三段结束。"
            async with client.post(
                f"{base}/reply",
                headers=headers,
                json={
                    "reply_id": "req-valid",
                    "text": long_text,
                    "images": ["https://example.invalid/out.png"],
                },
            ) as resp:
                assert resp.status == 200
                body = await resp.json()
                assert body["ok"] is True
                assert body["umo"] == "wechat_native:FriendMessage:u1"
                assert body["chunks_sent"] >= 2
                assert len(sent) == body["chunks_sent"]
                assert sent[-1][1][1] == ["https://example.invalid/out.png"]
                assert all(item[1][1] == [] for item in sent[:-1])

            # 200 allowed_reply_umos
            sent.clear()
            async with client.post(
                f"{base}/reply",
                headers=headers,
                json={"umo": "wechat_native:FriendMessage:fixed", "text": "主动推送"},
            ) as resp:
                assert resp.status == 200
                assert sent == [("wechat_native:FriendMessage:fixed", ("主动推送", []))]

            # 404 when platform send returns False
            send_flag[0] = False
            async with client.post(
                f"{base}/reply",
                headers=headers,
                json={"reply_id": "req-valid", "text": "missing platform"},
            ) as resp:
                assert resp.status == 404
    finally:
        await server.stop()
        store.close()


@pytest.mark.asyncio
async def test_reply_server_require_recent_session_false(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions.db")
    sent: list[tuple[str, tuple[str, list[str]]]] = []

    async def fake_send(umo: str, chain: tuple[str, list[str]]) -> bool:
        sent.append((umo, chain))
        return True

    cfg = ReplyServerConfig(
        enabled=True,
        host="127.0.0.1",
        port=0,
        require_recent_session=False,
    )
    server = ReplyServer(
        config=cfg,
        auth_token="tok",
        session_store=store,
        send_message=fake_send,
        list_platforms=lambda: [],
        build_message_chain=lambda txt, imgs: (txt, imgs),
    )
    await server.start()
    try:
        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"http://127.0.0.1:{server.bound_port}/reply",
                headers={"Authorization": "Bearer tok"},
                json={"umo": "telegram:FriendMessage:any_user", "text": "hello"},
            ) as resp:
                assert resp.status == 200
                assert sent == [("telegram:FriendMessage:any_user", ("hello", []))]
    finally:
        await server.stop()
        store.close()
