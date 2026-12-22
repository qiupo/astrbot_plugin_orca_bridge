"""End-to-end integration tests for OrcaBridgePlugin with stubbed astrbot modules."""

from __future__ import annotations

import asyncio
import enum
import importlib.util
import logging
import sys
import types
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from conftest import (
    FakeAt,
    FakeContext,
    FakeEvent,
    FakeImage,
    FakeMessageChain,
    FakePlain,
)

ROOT = Path(__file__).resolve().parent.parent


def _load_plugin_module(monkeypatch: pytest.MonkeyPatch):
    """Load main.py with lightweight stubs for AstrBot SDK modules."""
    pkg_name = "astrbot_plugin_orca_bridge"

    class _FakeStar:
        def __init__(self, context, config=None) -> None:
            self.context = context
            self.logger = logging.getLogger(pkg_name)

    class _FakeStarTools:
        @classmethod
        def get_data_dir(cls, plugin_name: str | None = None) -> Path:
            raise AssertionError("Tests pass explicit data_dir")

    class _FakeEventMessageType(enum.Flag):
        GROUP_MESSAGE = enum.auto()
        PRIVATE_MESSAGE = enum.auto()
        OTHER_MESSAGE = enum.auto()
        ALL = GROUP_MESSAGE | PRIVATE_MESSAGE | OTHER_MESSAGE

    class _FakeFilter:
        EventMessageType = _FakeEventMessageType

        @staticmethod
        def command(_name: str):
            return lambda fn: fn

        @staticmethod
        def event_message_type(_mt):
            return lambda fn: fn

    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    api_mod.AstrBotConfig = dict
    api_mod.logger = logging.getLogger("astrbot")

    event_mod = types.ModuleType("astrbot.api.event")
    event_mod.AstrMessageEvent = FakeEvent
    event_mod.MessageChain = FakeMessageChain
    event_mod.filter = _FakeFilter

    msg_mod = types.ModuleType("astrbot.api.message_components")
    msg_mod.Image = FakeImage
    msg_mod.Plain = FakePlain

    star_mod = types.ModuleType("astrbot.api.star")
    star_mod.Context = FakeContext
    star_mod.Star = _FakeStar
    star_mod.StarTools = _FakeStarTools

    for name, mod in {
        "astrbot": astrbot_mod,
        "astrbot.api": api_mod,
        "astrbot.api.event": event_mod,
        "astrbot.api.message_components": msg_mod,
        "astrbot.api.star": star_mod,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)

    pkg_mod = types.ModuleType(pkg_name)
    pkg_mod.__path__ = [str(ROOT)]
    monkeypatch.setitem(sys.modules, pkg_name, pkg_mod)

    spec = importlib.util.spec_from_file_location(f"{pkg_name}.main", ROOT / "main.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, f"{pkg_name}.main", module)
    spec.loader.exec_module(module)
    return module


async def _start_webhook_server(received: list[dict]):
    async def hook_handler(request: web.Request) -> web.Response:
        received.append(await request.json())
        return web.json_response({"ok": True})

    hook_app = web.Application()
    hook_app.router.add_post("/hook/super-secret-route", hook_handler)
    hook_runner = web.AppRunner(hook_app, access_log=None)
    await hook_runner.setup()
    hook_site = web.TCPSite(hook_runner, "127.0.0.1", 0)
    await hook_site.start()
    hook_port = hook_site._server.sockets[0].getsockname()[1]
    return hook_runner, f"http://127.0.0.1:{hook_port}/hook/super-secret-route"


@pytest.mark.asyncio
async def test_plugin_lifecycle_whoami_bots_forward_and_reply_roundtrip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    plugin_mod = _load_plugin_module(monkeypatch)
    received_webhooks: list[dict] = []
    hook_runner, webhook_url = await _start_webhook_server(received_webhooks)

    ctx = FakeContext()
    cfg = {
        "allowed_users": ["wechat_native:owner_1"],
        "allow_astrbot_admins": False,
        "reject_reply_enabled": False,
        "reject_reply_message": "无权使用",
        "routes": [
            {
                "name": "review",
                "enabled": True,
                "description": "复盘机器人",
                "webhook_url": webhook_url,
                "aliases": ["复盘"],
                "ack_message": "已转发给 {route}（第{turn}轮）",
                "timeout_seconds": 10,
                "allowed_users": [],
            }
        ],
        "session": {
            "enabled": True,
            "auto_attach_private": True,
            "auto_attach_group": False,
            "group_require_at": True,
            "idle_timeout_minutes": 30,
            "pass_through_slash_commands": True,
            "ack_cooldown_seconds": 60,
            "coalesce_seconds": 0.0,
        },
        "reply_server": {
            "enabled": True,
            "host": "127.0.0.1",
            "port": 0,
            "public_base_url": "http://127.0.0.1:6189",
            "auth_token": "",
            "require_recent_session": True,
            "session_ttl_hours": 72,
            "allowed_reply_umos": [],
            "max_chunk_chars": 1500,
        },
    }

    plugin = plugin_mod.OrcaBridgePlugin(ctx, cfg, data_dir=tmp_path)
    await plugin.initialize()
    try:
        token = (tmp_path / "reply_token.txt").read_text(encoding="utf-8").strip()
        assert len(token) == 64
        reply_port = plugin._reply_server.bound_port
        assert reply_port and reply_port > 0

        # Non-whitelisted user can run /orca whoami (no route/URL/token leaked).
        ev_whoami = FakeEvent(
            "orca whoami",
            sender_id="stranger",
            extras={"_consumed_wake_prefix": "/"},
        )
        await plugin.on_orca_command(ev_whoami)
        await plugin.on_all_messages(ev_whoami)  # duplicate call on same event ignored
        assert ev_whoami.stopped is True
        assert len(ev_whoami.sent) == 1
        whoami_text = ev_whoami.sent[0].get_plain_text()
        assert "stranger" in whoami_text
        assert "未授权" in whoami_text
        assert webhook_url not in whoami_text
        assert token not in whoami_text
        assert "review" not in whoami_text

        # Non-whitelisted user blocked on /orca bots (silent when reject_reply_enabled=False).
        ev_bots_denied = FakeEvent("/orca bots", sender_id="stranger")
        await plugin.on_all_messages(ev_bots_denied)
        assert ev_bots_denied.stopped is True
        assert ev_bots_denied.sent == []

        # Enable reject_reply_enabled -> unauthorized alias gets reject message.
        cfg["reject_reply_enabled"] = True
        ev_alias_denied = FakeEvent("/复盘 越权", sender_id="stranger")
        await plugin.on_all_messages(ev_alias_denied)
        assert ev_alias_denied.stopped is True
        assert ev_alias_denied.sent[0].get_plain_text() == "无权使用"
        assert received_webhooks == []

        # Whitelisted user can inspect /orca bots without URL/token leak.
        ev_bots_ok = FakeEvent("/orca bots", sender_id="owner_1")
        await plugin.on_all_messages(ev_bots_ok)
        bots_text = ev_bots_ok.sent[0].get_plain_text()
        assert "review" in bots_text
        assert "/复盘" in bots_text
        assert "super-secret-route" not in bots_text
        assert token not in bots_text

        # Turn 1: forward via shortcut alias -> auto-attaches private sticky session + ack.
        ev_fwd1 = FakeEvent(
            "/复盘 帮我复盘",
            sender_id="owner_1",
            session_id="owner_1",
            message_id="mid-1",
        )
        await plugin.on_all_messages(ev_fwd1)
        assert ev_fwd1.stopped is True
        assert ev_fwd1.sent[0].get_plain_text() == "已转发给 review（第1轮）"
        assert len(received_webhooks) == 1
        p1 = received_webhooks[0]
        assert p1["route"] == "review"
        assert p1["command"] == "复盘"
        assert p1["text"] == "帮我复盘"
        assert p1["conversation"]["turn"] == 1
        assert p1["conversation"]["is_new"] is True
        assert p1["conversation"]["previous_request_id"] == ""
        assert p1["conversation"]["trigger_mode"] == "command"
        assert p1["conversation"]["merged_messages"] == 1
        assert token not in str(p1)

        # Duplicate platform redelivery with same message_id is ignored.
        ev_dup = FakeEvent(
            "/复盘 帮我复盘",
            sender_id="owner_1",
            session_id="owner_1",
            message_id="mid-1",
        )
        await plugin.on_all_messages(ev_dup)
        assert ev_dup.stopped is True
        assert ev_dup.sent == []
        assert len(received_webhooks) == 1

        # Turn 2: plain follow-up (sticky session) -> suppressed ack due to cooldown.
        ev_fwd2 = FakeEvent(
            "再分析一下开头三秒",
            sender_id="owner_1",
            session_id="owner_1",
            message_id="mid-2",
        )
        await plugin.on_all_messages(ev_fwd2)
        assert ev_fwd2.stopped is True
        assert ev_fwd2.sent == []
        assert len(received_webhooks) == 2
        p2 = received_webhooks[1]
        assert p2["conversation"]["id"] == p1["conversation"]["id"]
        assert p2["conversation"]["turn"] == 2
        assert p2["conversation"]["is_new"] is False
        assert p2["conversation"]["previous_request_id"] == p1["request_id"]
        assert p2["conversation"]["trigger_mode"] == "session"

        # Turn 3: bare image follow-up inside sticky session forwards attachment metadata.
        ev_img = FakeEvent(
            "",
            sender_id="owner_1",
            session_id="owner_1",
            messages=[FakeImage(url="https://example.invalid/frame.png")],
            message_id="mid-3",
        )
        await plugin.on_all_messages(ev_img)
        assert ev_img.stopped is True
        assert len(received_webhooks) == 3
        p3 = received_webhooks[2]
        assert p3["attachments"] == [
            {"type": "image", "name": "frame.png", "url": "https://example.invalid/frame.png"}
        ]
        assert p3["conversation"]["turn"] == 3

        # Other slash command passes through to AstrBot without interception.
        ev_other_slash = FakeEvent("/help", sender_id="owner_1", session_id="owner_1")
        await plugin.on_all_messages(ev_other_slash)
        assert ev_other_slash.stopped is False
        assert len(received_webhooks) == 3

        # /orca status reports route, conversation_id, and turn count.
        ev_status = FakeEvent("/orca status", sender_id="owner_1", session_id="owner_1")
        await plugin.on_all_messages(ev_status)
        status_text = ev_status.sent[0].get_plain_text()
        assert "review" in status_text
        assert p1["conversation"]["id"] in status_text
        assert "3" in status_text

        # Progress reply does NOT reset ack cooldown; final reply DOES reset it.
        async with aiohttp.ClientSession() as client, client.post(
            f"http://127.0.0.1:{reply_port}/reply",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "reply_id": p3["request_id"],
                "text": "还在分析中",
                "status": "progress",
            },
        ) as resp:
            assert resp.status == 200
            body = await resp.json()
            assert body["conversation_id"] == p1["conversation"]["id"]
            assert body["session_active"] is True

        ev_fwd4 = FakeEvent("补充一点", sender_id="owner_1", session_id="owner_1")
        await plugin.on_all_messages(ev_fwd4)
        assert ev_fwd4.sent == []  # still suppressed after progress reply

        async with aiohttp.ClientSession() as client, client.post(
            f"http://127.0.0.1:{reply_port}/reply",
            headers={"Authorization": f"Bearer {token}"},
            json={"reply_id": received_webhooks[-1]["request_id"], "text": "复盘结果已完成"},
        ) as resp:
            assert resp.status == 200
            body = await resp.json()
            assert body["ok"] is True
            assert body["chunks_sent"] == 1
            assert body["session_active"] is True

        assert len(ctx.sent_messages) == 2
        assert ctx.sent_messages[-1][0] == "wechat_native:FriendMessage:owner_1"
        assert ctx.sent_messages[-1][1].get_plain_text() == "复盘结果已完成"

        # After final reply, next turn sends ack again (turn 5).
        ev_fwd5 = FakeEvent("还有吗", sender_id="owner_1", session_id="owner_1")
        await plugin.on_all_messages(ev_fwd5)
        assert ev_fwd5.sent[0].get_plain_text() == "已转发给 review（第5轮）"

        # /orca new resets conversation_id and turn count.
        ev_new = FakeEvent("/orca new", sender_id="owner_1", session_id="owner_1")
        await plugin.on_all_messages(ev_new)
        new_msg = ev_new.sent[0].get_plain_text()
        assert "开启新对话" in new_msg
        assert p1["conversation"]["id"] not in new_msg

        ev_after_new = FakeEvent("新问题", sender_id="owner_1", session_id="owner_1")
        await plugin.on_all_messages(ev_after_new)
        p_new = received_webhooks[-1]
        assert p_new["conversation"]["id"] != p1["conversation"]["id"]
        assert p_new["conversation"]["turn"] == 1
        assert p_new["conversation"]["is_new"] is True

        # /orca exit exits sticky session; subsequent plain text is ignored.
        ev_exit = FakeEvent("/orca exit", sender_id="owner_1", session_id="owner_1")
        await plugin.on_all_messages(ev_exit)
        assert "已退出" in ev_exit.sent[0].get_plain_text()

        count_before = len(received_webhooks)
        ev_plain_after = FakeEvent("随便聊聊", sender_id="owner_1", session_id="owner_1")
        await plugin.on_all_messages(ev_plain_after)
        assert ev_plain_after.stopped is False
        assert len(received_webhooks) == count_before

        # Bare alias /复盘 attaches sticky session without forwarding.
        ev_bare_alias = FakeEvent("/复盘", sender_id="owner_1", session_id="owner_1")
        await plugin.on_all_messages(ev_bare_alias)
        assert ev_bare_alias.stopped is True
        assert "已进入 Orca 连续对话（review）" in ev_bare_alias.sent[0].get_plain_text()
        assert len(received_webhooks) == count_before

        # Terminate releases the listening port cleanly.
        await plugin.terminate()
        with pytest.raises(aiohttp.ClientConnectorError):
            async with aiohttp.ClientSession() as client:
                await client.get(f"http://127.0.0.1:{reply_port}/health")
    finally:
        await plugin.terminate()
        await hook_runner.cleanup()

    assert "super-secret-route" not in caplog.text
    assert webhook_url not in caplog.text
    assert token not in caplog.text


@pytest.mark.asyncio
async def test_group_session_requires_at_and_revokes_on_auth_loss(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    plugin_mod = _load_plugin_module(monkeypatch)
    received: list[dict] = []
    hook_runner, webhook_url = await _start_webhook_server(received)

    ctx = FakeContext()
    cfg = {
        "allowed_users": ["wechat_native:owner_1"],
        "routes": [
            {
                "name": "ops",
                "enabled": True,
                "webhook_url": webhook_url,
                "aliases": ["运维"],
                "ack_message": "ok",
            }
        ],
        "session": {
            "enabled": True,
            "auto_attach_private": True,
            "auto_attach_group": False,
            "group_require_at": True,
            "idle_timeout_minutes": 30,
        },
        "reply_server": {"enabled": False},
    }

    plugin = plugin_mod.OrcaBridgePlugin(ctx, cfg, data_dir=tmp_path)
    await plugin.initialize()
    try:
        # Explicit /orca use ops attaches group session for owner_1 only.
        ev_use = FakeEvent(
            "/orca use ops",
            sender_id="owner_1",
            is_private=False,
            group_id="g1",
            session_id="g1",
        )
        await plugin.on_all_messages(ev_use)
        assert ev_use.stopped is True
        assert "@机器人" in ev_use.sent[0].get_plain_text()

        # Non-whitelisted group member is isolated even when @-mentioning.
        ev_other = FakeEvent(
            "@Bot 帮我看看",
            sender_id="other_user",
            is_private=False,
            group_id="g1",
            session_id="g1",
            messages=[FakeAt(qq="bot_1")],
        )
        await plugin.on_all_messages(ev_other)
        assert ev_other.stopped is False
        assert received == []

        # Owner message without @ is ignored because group_require_at=True.
        ev_no_at = FakeEvent(
            "没有提及机器人",
            sender_id="owner_1",
            is_private=False,
            group_id="g1",
            session_id="g1",
        )
        await plugin.on_all_messages(ev_no_at)
        assert ev_no_at.stopped is False
        assert received == []

        # Owner message with @ forwards and strips leading mention.
        ev_at = FakeEvent(
            "@Bot 检查内存",
            sender_id="owner_1",
            is_private=False,
            group_id="g1",
            session_id="g1",
            messages=[FakeAt(qq="bot_1")],
        )
        await plugin.on_all_messages(ev_at)
        assert ev_at.stopped is True
        assert len(received) == 1
        assert received[0]["text"] == "检查内存"
        assert received[0]["conversation"]["trigger_mode"] == "session"

        # Removing owner_1 from allowed_users revokes and clears stale active session.
        cfg["allowed_users"] = []
        ev_revoked = FakeEvent(
            "@Bot 再次触发",
            sender_id="owner_1",
            is_private=False,
            group_id="g1",
            session_id="g1",
            messages=[FakeAt(qq="bot_1")],
        )
        await plugin.on_all_messages(ev_revoked)
        assert ev_revoked.stopped is False
        assert len(received) == 1
        assert (
            plugin._session_store.get_active_session(
                ev_revoked.unified_msg_origin,
                "owner_1",
            )
            is None
        )
    finally:
        await plugin.terminate()
        await hook_runner.cleanup()


@pytest.mark.asyncio
async def test_burst_coalescing_and_flush_on_exit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    plugin_mod = _load_plugin_module(monkeypatch)
    received: list[dict] = []
    hook_runner, webhook_url = await _start_webhook_server(received)

    ctx = FakeContext()
    cfg = {
        "allowed_users": ["wechat_native:owner_1"],
        "routes": [
            {
                "name": "review",
                "enabled": True,
                "webhook_url": webhook_url,
                "aliases": ["复盘"],
                "ack_message": "收到合并({turn})",
            }
        ],
        "session": {
            "enabled": True,
            "auto_attach_private": True,
            "coalesce_seconds": 0.12,
            "ack_cooldown_seconds": 15,
        },
        "reply_server": {"enabled": False},
    }

    plugin = plugin_mod.OrcaBridgePlugin(ctx, cfg, data_dir=tmp_path)
    await plugin.initialize()
    try:
        # Three rapid messages (text + image + text) merge into one webhook.
        ev1 = FakeEvent("/复盘 第一句", sender_id="owner_1", session_id="owner_1")
        ev2 = FakeEvent(
            "",
            sender_id="owner_1",
            session_id="owner_1",
            messages=[FakeImage(url="https://example.invalid/pic.png")],
        )
        ev3 = FakeEvent("第三句", sender_id="owner_1", session_id="owner_1")
        await plugin.on_all_messages(ev1)
        await plugin.on_all_messages(ev2)
        await plugin.on_all_messages(ev3)
        assert received == []

        await asyncio.sleep(0.22)
        assert len(received) == 1
        merged = received[0]
        assert merged["text"] == "第一句\n第三句"
        assert merged["attachments"] == [
            {"type": "image", "name": "pic.png", "url": "https://example.invalid/pic.png"}
        ]
        assert merged["conversation"]["merged_messages"] == 3
        assert ev3.sent[0].get_plain_text() == "收到合并(1)"

        # Exit flushes any buffered pending message before closing the session.
        ev4 = FakeEvent("退出前补充", sender_id="owner_1", session_id="owner_1")
        await plugin.on_all_messages(ev4)
        assert len(received) == 1

        ev_exit = FakeEvent("/orca exit", sender_id="owner_1", session_id="owner_1")
        await plugin.on_all_messages(ev_exit)
        assert len(received) == 2
        assert received[1]["text"] == "退出前补充"
        assert received[1]["conversation"]["turn"] == 2
        assert "已退出" in ev_exit.sent[0].get_plain_text()
    finally:
        await plugin.terminate()
        await hook_runner.cleanup()


@pytest.mark.asyncio
async def test_id_umo_targets_commands_and_stateless_push_integration(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    plugin_mod = _load_plugin_module(monkeypatch)
    ctx = FakeContext()
    grp_4seg = "wechat_native:GroupMessage:account-demo|group|123456%40chatroom|owner_1"
    grp_3seg = "wechat_native:GroupMessage:account-demo|group|123456%40chatroom"
    cfg = {
        "allowed_users": ["wechat_native:owner_1"],
        "reject_reply_enabled": False,
        "routes": [],
        "session": {"enabled": True, "idle_timeout_minutes": 30},
        "reply_server": {
            "enabled": True,
            "host": "127.0.0.1",
            "port": 0,
            "auth_token": "",
            "require_recent_session": True,
            "allowed_reply_umos": [],
            "push_targets": [
                {
                    "name": "summary_group",
                    "umo": grp_3seg,
                    "enabled": True,
                    "note": "每日摘要",
                }
            ],
            "max_chunk_chars": 2000,
            "chunk_delay_seconds": 0.0,
            "max_chunks_per_request": 6,
        },
    }

    plugin = plugin_mod.OrcaBridgePlugin(ctx, cfg, data_dir=tmp_path)
    await plugin.initialize()
    try:
        token = (tmp_path / "reply_token.txt").read_text(encoding="utf-8").strip()
        port = plugin._reply_server.bound_port

        # /orca id and /orca umo in group show recommended 3-segment UMO.
        for cmd in ("/orca id", "/orca umo"):
            ev = FakeEvent(
                cmd,
                sender_id="owner_1",
                is_private=False,
                group_id="123456@chatroom",
                session_id="account-demo|group|123456%40chatroom|owner_1",
                umo=grp_4seg,
            )
            await plugin.on_all_messages(ev)
            assert ev.stopped is True
            out = ev.sent[0].get_plain_text()
            assert f"群推送推荐 UMO（3段）：{grp_3seg}" in out

        # Non-whitelisted user cannot list /orca targets.
        ev_denied = FakeEvent("/orca targets", sender_id="stranger")
        await plugin.on_all_messages(ev_denied)
        assert ev_denied.stopped is True
        assert ev_denied.sent == []

        # Whitelisted user sees target alias/status/type/note without raw UMO.
        ev_targets = FakeEvent("/orca targets", sender_id="owner_1")
        await plugin.on_all_messages(ev_targets)
        assert ev_targets.stopped is True
        targets_text = ev_targets.sent[0].get_plain_text()
        assert "summary_group [启用 | 群聊] - 每日摘要" in targets_text
        assert grp_3seg not in targets_text
        assert "123456%40chatroom" not in targets_text

        # End-to-end /health + /push stateless delivery.
        async with aiohttp.ClientSession() as client:
            async with client.get(f"http://127.0.0.1:{port}/health") as resp:
                assert resp.status == 200
                health = await resp.json()
                assert health["version"] == "0.3.0"
                assert health["push_targets"] == ["summary_group"]
                assert grp_3seg not in str(health)

            async with client.post(
                f"http://127.0.0.1:{port}/push",
                headers={"Authorization": f"Bearer {token}"},
                json={"target": "summary_group", "text": "定时摘要"},
            ) as resp:
                assert resp.status == 200
                body = await resp.json()
                assert body["ok"] is True
                assert body["target"] == "summary_group"
                assert body["umo"] == grp_3seg
                assert body["chunks_sent"] == 1
                assert body["parts_sent"] == 1

        assert len(ctx.sent_messages) == 1
        assert ctx.sent_messages[0][0] == grp_3seg
        assert ctx.sent_messages[0][1].get_plain_text() == "定时摘要"
    finally:
        await plugin.terminate()
