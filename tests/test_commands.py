"""Tests for command parsing, session helpers, quote extraction, and formatters."""

from __future__ import annotations

from conftest import (
    FakeAt,
    FakeEvent,
    FakeFile,
    FakeImage,
    FakePlain,
    FakeRecord,
    FakeReply,
    FakeVideo,
)

from orca_bridge.auth import AuthResult, SenderContext
from orca_bridge.commands import (
    derive_group_push_umo,
    extract_message_id,
    extract_quote_and_attachments,
    format_bots_reply,
    format_help_reply,
    format_session_attached_reply,
    format_status_reply,
    format_targets_reply,
    format_whoami_reply,
    has_at_component,
    is_bot_mentioned,
    is_other_slash_command,
    parse_command,
)
from orca_bridge.config import BridgeConfig
from orca_bridge.session_store import ActiveSession, ConversationState


def _multi_config(*, default_route: str = "") -> BridgeConfig:
    return BridgeConfig.from_mapping(
        {
            "default_route": default_route,
            "routes": [
                {
                    "name": "review",
                    "description": "视频复盘助手",
                    "webhook_url": "https://secret.example.invalid/hook-review?token=abc",
                    "aliases": ["复盘", "视频复盘"],
                },
                {
                    "name": "ops",
                    "description": "运维助手",
                    "webhook_url": "https://secret.example.invalid/hook-ops?token=xyz",
                    "aliases": ["运维"],
                },
            ],
        }
    )


def test_parse_orca_route_and_alias_and_default() -> None:
    cfg = _multi_config(default_route="review")

    p1 = parse_command("/orca ops 检查磁盘", cfg)
    assert p1 is not None and p1.kind == "forward"
    assert p1.route.name == "ops"
    assert p1.command == "orca"
    assert p1.text == "检查磁盘"

    p2 = parse_command("/orca 视频复盘 总结今天内容", cfg)
    assert p2 is not None and p2.kind == "forward"
    assert p2.route.name == "review"
    assert p2.text == "总结今天内容"

    p3 = parse_command("/orca 直接走默认\n第二行", cfg)
    assert p3 is not None and p3.kind == "forward"
    assert p3.route.name == "review"
    assert p3.text == "直接走默认\n第二行"

    # Subcommand with trailing text forwards to default route.
    p4 = parse_command("/orca help me debug", cfg)
    assert p4 is not None and p4.kind == "forward"
    assert p4.route.name == "review"
    assert p4.text == "help me debug"

    # Single enabled route fallback when default_route is unset.
    single_cfg = BridgeConfig.from_mapping(
        {"routes": [{"name": "solo", "webhook_url": "https://example.invalid/solo"}]}
    )
    p5 = parse_command("orca 你好", single_cfg, consumed_wake_prefix="/")
    assert p5 is not None and p5.kind == "forward"
    assert p5.route.name == "solo"
    assert p5.raw_text == "/orca 你好"
    assert p5.text == "你好"


def test_parse_orca_no_default_route_and_subcommands() -> None:
    cfg = _multi_config()

    p_no = parse_command("/orca 随便说点什么", cfg)
    assert p_no is not None and p_no.kind == "no_default_route"
    assert p_no.requested_target == "随便说点什么"

    assert parse_command("/orca whoami", cfg).kind == "whoami"
    assert parse_command("/orca id", cfg).kind == "whoami"
    assert parse_command("/orca umo", cfg).kind == "whoami"
    assert parse_command("/orca bots", cfg).kind == "bots"
    assert parse_command("/orca targets", cfg).kind == "targets"
    assert parse_command("/orca status", cfg).kind == "status"
    assert parse_command("/orca help", cfg).kind == "help"
    assert parse_command("/orca", cfg).kind == "help"
    assert parse_command("orca whoami", cfg, allow_bare_orca=True).kind == "whoami"
    assert parse_command("orca id", cfg, allow_bare_orca=True).kind == "whoami"
    assert parse_command("orca targets", cfg, allow_bare_orca=True).kind == "targets"

    for exit_cmd in ("exit", "stop", "leave", "quit", "退出"):
        parsed = parse_command(f"/orca {exit_cmd}", cfg)
        assert parsed is not None and parsed.kind == "exit"


def test_parse_attach_and_new_session_subcommands() -> None:
    cfg = _multi_config()

    for attach_cmd in ("use", "chat", "switch", "bind", "进入", "切换"):
        p_empty = parse_command(f"/orca {attach_cmd}", cfg)
        assert p_empty is not None and p_empty.kind == "attach_session"
        assert p_empty.route is None
        assert p_empty.text == ""

        p_target = parse_command(f"/orca {attach_cmd} review", cfg)
        assert p_target is not None and p_target.kind == "attach_session"
        assert p_target.route is not None and p_target.route.name == "review"
        assert p_target.text == ""

        p_with_text = parse_command(f"/orca {attach_cmd} 运维 查看负载", cfg)
        assert p_with_text is not None and p_with_text.kind == "attach_session"
        assert p_with_text.route is not None and p_with_text.route.name == "ops"
        assert p_with_text.text == "查看负载"

    p_unknown = parse_command("/orca use nonexistent 你好", cfg)
    assert p_unknown is not None and p_unknown.kind == "unknown_route"
    assert p_unknown.requested_target == "nonexistent"

    for new_cmd in ("new", "reset", "新对话", "重置"):
        p_new_empty = parse_command(f"/orca {new_cmd}", cfg)
        assert p_new_empty is not None and p_new_empty.kind == "new_session"
        assert p_new_empty.route is None
        assert p_new_empty.text == ""

        p_new_route = parse_command(f"/orca {new_cmd} ops 重新开始", cfg)
        assert p_new_route is not None and p_new_route.kind == "new_session"
        assert p_new_route.route is not None and p_new_route.route.name == "ops"
        assert p_new_route.text == "重新开始"

        p_new_text = parse_command(f"/orca {new_cmd} 换个话题聊", cfg)
        assert p_new_text is not None and p_new_text.kind == "new_session"
        assert p_new_text.route is None
        assert p_new_text.text == "换个话题聊"


def test_parse_shortcut_aliases_prefixes_and_mentions() -> None:
    cfg = _multi_config()

    p1 = parse_command("/复盘 第一行\n第二行", cfg)
    assert p1 is not None and p1.kind == "forward"
    assert p1.route.name == "review"
    assert p1.command == "复盘"
    assert p1.text == "第一行\n第二行"

    p2 = parse_command("／复盘 全角斜杠", cfg)
    assert p2 is not None and p2.kind == "forward"
    assert p2.text == "全角斜杠"

    p3 = parse_command("@BotName /复盘 带提及", cfg)
    assert p3 is not None and p3.route.name == "review"
    assert p3.text == "带提及"

    p4 = parse_command("@BotName\u2005/复盘 微信空格", cfg)
    assert p4 is not None and p4.route.name == "review"
    assert p4.text == "微信空格"

    # Unprefixed regular chat must NEVER be intercepted.
    assert parse_command("复盘 今天的会议", cfg) is None
    assert parse_command("orca 普通聊天", cfg) is None


def test_session_helper_predicates() -> None:
    assert is_other_slash_command("/help") is True
    assert is_other_slash_command("／reset") is True
    assert is_other_slash_command("@Bot /stats") is True
    assert is_other_slash_command("继续刚才的任务") is False

    ev_plain = FakeEvent("普通消息", message_id="msg-1")
    assert extract_message_id(ev_plain) == "msg-1"
    assert is_bot_mentioned(ev_plain, "普通消息") is False
    assert is_bot_mentioned(ev_plain, "@Bot 你好") is True

    ev_at = FakeEvent("你好", messages=[FakeAt(qq="bot_1")])
    assert is_bot_mentioned(ev_at, "你好") is True

    ev_wake = FakeEvent("你好", extras={"_consumed_wake_prefix": "@Bot"})
    assert is_bot_mentioned(ev_wake, "你好") is True

    ev_flag = FakeEvent("你好", is_at_or_wake_command=True)
    assert is_bot_mentioned(ev_flag, "你好") is True


def test_extract_quote_and_attachments_without_touching_file_property() -> None:
    event = FakeEvent(
        "/复盘 看附件",
        messages=[
            FakeAt(qq="bot_1", name="Bot"),
            FakeReply(id="m1", message_str=""),
            FakeReply(id="m2", chain=[FakePlain("引用的"), FakePlain("内容")]),
            FakeImage(url="https://example.invalid/img.png"),
            FakeFile(
                name="report.pdf",
                file_="/tmp/report.pdf",
                url="https://example.invalid/report.pdf",
            ),
            FakeVideo(url="https://example.invalid/clip.mp4"),
            FakeRecord(path="/tmp/voice.wav"),
        ],
    )
    assert has_at_component(event) is True
    quote_text, attachments = extract_quote_and_attachments(event)
    assert quote_text == "引用的 内容"
    assert attachments == [
        {"type": "image", "name": "img.png", "url": "https://example.invalid/img.png"},
        {"type": "file", "name": "report.pdf", "url": "https://example.invalid/report.pdf"},
        {"type": "video", "name": "clip.mp4", "url": "https://example.invalid/clip.mp4"},
        {"type": "record", "name": "voice.wav", "url": ""},
    ]


def test_derive_group_push_umo_and_targets_formatter() -> None:
    grp_4seg = "wechat_native:GroupMessage:account-demo|group|123456%40chatroom|wxid_member"
    grp_3seg = "wechat_native:GroupMessage:account-demo|group|123456%40chatroom"
    priv_umo = "wechat_native:FriendMessage:account-demo|private|wxid_owner"
    assert derive_group_push_umo(grp_4seg) == grp_3seg
    assert derive_group_push_umo(grp_3seg) == grp_3seg
    assert derive_group_push_umo(priv_umo) == ""
    assert derive_group_push_umo("qq_official:GroupMessage:plain_group_id") == ""

    grp_ctx = SenderContext(
        sender_id="wxid_member",
        sender_name="Bob",
        platform_name="wechat_native",
        platform_id="wechat_native",
        is_admin=False,
        is_private=False,
        group_id="123456@chatroom",
        session_id="account-demo|group|123456%40chatroom|wxid_member",
        umo=grp_4seg,
    )
    whoami_grp = format_whoami_reply(grp_ctx, AuthResult(True, "allowed_user"))
    assert f"群推送推荐 UMO（3段）：{grp_3seg}" in whoami_grp

    empty_cfg = BridgeConfig.from_mapping(
        {"reply_server": {"allowed_reply_umos": [priv_umo]}}
    )
    empty_text = format_targets_reply(empty_cfg)
    assert "尚未配置" in empty_text
    assert "1 条兼容白名单 UMO" in empty_text
    assert priv_umo not in empty_text

    cfg_with_targets = BridgeConfig.from_mapping(
        {
            "reply_server": {
                "allowed_reply_umos": [priv_umo],
                "push_targets": [
                    {
                        "name": "daily_group",
                        "umo": grp_3seg,
                        "enabled": True,
                        "note": "每日摘要",
                    },
                    {
                        "name": "owner_dm",
                        "umo": priv_umo,
                        "enabled": False,
                        "note": "临时停用",
                    },
                ],
            }
        }
    )
    targets_text = format_targets_reply(cfg_with_targets)
    assert "daily_group [启用 | 群聊] - 每日摘要" in targets_text
    assert "owner_dm [已禁用 | 私聊] - 临时停用" in targets_text
    assert grp_3seg not in targets_text
    assert priv_umo not in targets_text
    assert "123456%40chatroom" not in targets_text
    assert "wxid_owner" not in targets_text


def test_formatters_never_leak_urls_or_secrets() -> None:
    cfg = _multi_config(default_route="review")
    ctx = SenderContext(
        sender_id="u_1",
        sender_name="Alice",
        platform_name="wechat_native",
        platform_id="wx_1",
        is_admin=False,
        is_private=True,
        group_id="",
        session_id="u_1",
        umo="wx_1:FriendMessage:u_1",
    )
    whoami = format_whoami_reply(ctx, AuthResult(False, "empty_whitelist"))
    assert "u_1" in whoami
    assert "wechat_native" in whoami
    assert "wx_1" in whoami
    assert "wx_1:FriendMessage:u_1" in whoami
    assert "secret.example.invalid" not in whoami
    assert "review" not in whoami

    bots = format_bots_reply(cfg)
    assert "review" in bots
    assert "ops" in bots
    assert "/复盘" in bots
    assert "secret.example.invalid" not in bots
    assert "token=" not in bots
    assert "http" not in bots

    attached_priv = format_session_attached_reply(
        "review",
        idle_timeout_minutes=30,
        group_require_at=True,
        is_private=True,
    )
    assert "review" in attached_priv
    assert "直接发消息" in attached_priv
    assert "30 分钟" in attached_priv

    attached_grp = format_session_attached_reply(
        "review",
        idle_timeout_minutes=0,
        group_require_at=True,
        is_private=False,
    )
    assert "@机器人" in attached_grp
    assert "不自动超时" in attached_grp

    assert "未进入" in format_status_reply(None, None, now=100.0)
    active = ActiveSession(
        umo="wx_1:FriendMessage:u_1",
        sender_id="u_1",
        route="review",
        platform_name="wechat_native",
        platform_id="wx_1",
        created_at=100.0,
        updated_at=100.0,
        expires_at=250.0,
    )
    conv = ConversationState(
        umo="wx_1:FriendMessage:u_1",
        sender_id="u_1",
        route="review",
        conversation_id="conv-xyz",
        turn_count=3,
        last_request_id="req-3",
        last_ack_at=120.0,
        last_reply_at=110.0,
        updated_at=120.0,
    )
    status_text = format_status_reply(active, conv, now=130.0, pending_count=2)
    assert "review" in status_text
    assert "conv-xyz" in status_text
    assert "3" in status_text
    assert "2 条" in status_text
    assert "2 分 0 秒" in status_text

    help_text = format_help_reply()
    for token in (
        "/orca whoami",
        "/orca id",
        "/orca umo",
        "/orca targets",
        "/orca use",
        "/orca status",
        "/orca new",
        "/orca exit",
    ):
        assert token in help_text
    assert "secret.example.invalid" not in help_text
