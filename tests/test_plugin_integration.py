"""End-to-end integration tests for OrcaBridgePlugin with stubbed astrbot modules."""

from __future__ import annotations

import enum
import importlib.util
import logging
import sys
import types
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from conftest import FakeContext, FakeEvent, FakeImage, FakeMessageChain, FakePlain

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


@pytest.mark.asyncio
async def test_plugin_lifecycle_whoami_bots_forward_and_reply_roundtrip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    plugin_mod = _load_plugin_module(monkeypatch)

    received_webhooks: list[dict] = []

    async def hook_handler(request: web.Request) -> web.Response:
        received_webhooks.append(await request.json())
        return web.json_response({"ok": True})

    hook_app = web.Application()
    hook_app.router.add_post("/hook/super-secret-route", hook_handler)
    hook_runner = web.AppRunner(hook_app, access_log=None)
    await hook_runner.setup()
    hook_site = web.TCPSite(hook_runner, "127.0.0.1", 0)
    await hook_site.start()
    hook_port = hook_site._server.sockets[0].getsockname()[1]
    webhook_url = f"http://127.0.0.1:{hook_port}/hook/super-secret-route"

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
                "ack_message": "已转发给 {route}",
                "timeout_seconds": 10,
                "allowed_users": [],
            }
        ],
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
        ev_whoami = FakeEvent("orca whoami", sender_id="stranger", extras={"_consumed_wake_prefix": "/"})
        await plugin.on_orca_command(ev_whoami)
        await plugin.on_all_messages(ev_whoami)  # duplicate call is ignored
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

        # Whitelisted user forwards via shortcut alias -> ack + webhook + /reply round-trip.
        ev_fwd = FakeEvent("/复盘 帮我复盘", sender_id="owner_1", session_id="owner_1")
        await plugin.on_all_messages(ev_fwd)
        assert ev_fwd.stopped is True
        assert ev_fwd.sent[0].get_plain_text() == "已转发给 review"
        assert len(received_webhooks) == 1
        hook_payload = received_webhooks[0]
        assert hook_payload["route"] == "review"
        assert hook_payload["command"] == "复盘"
        assert hook_payload["text"] == "帮我复盘"
        assert token not in str(hook_payload)
        reply_id = hook_payload["reply"]["reply_id"]

        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"http://127.0.0.1:{reply_port}/reply",
                headers={"Authorization": f"Bearer {token}"},
                json={"reply_id": reply_id, "text": "复盘结果已完成"},
            ) as resp:
                assert resp.status == 200
                body = await resp.json()
                assert body["ok"] is True
                assert body["chunks_sent"] == 1

        assert len(ctx.sent_messages) == 1
        assert ctx.sent_messages[0][0] == "wechat_native:FriendMessage:owner_1"
        assert ctx.sent_messages[0][1].get_plain_text() == "复盘结果已完成"

        # Terminate releases the listening port cleanly.
        await plugin.terminate()
        with pytest.raises(aiohttp.ClientConnectorError):
            async with aiohttp.ClientSession() as client:
                await client.get(f"http://127.0.0.1:{reply_port}/health")
    finally:
        await plugin.terminate()
        await hook_runner.cleanup()

    # Critical security check: neither webhook URL nor auth token ever hit logs.
    assert "super-secret-route" not in caplog.text
    assert webhook_url not in caplog.text
    assert token not in caplog.text
