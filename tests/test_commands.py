"""Tests for command parsing, alias shortcuts, quote/attachment extraction, and formatters."""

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
    extract_quote_and_attachments,
    format_bots_reply,
    format_help_reply,
    format_whoami_reply,
    has_at_component,
    parse_command,
)
from orca_bridge.config import BridgeConfig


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
    assert parse_command("/orca bots", cfg).kind == "bots"
    assert parse_command("/orca help", cfg).kind == "help"
    assert parse_command("/orca", cfg).kind == "help"
    assert parse_command("orca whoami", cfg, allow_bare_orca=True).kind == "whoami"


def test_parse_shortcut_aliases_prefixes_and_mentions() -> None:
    cfg = _multi_config()

    p1 = parse_command("/复盘 第一行\n第二行", cfg)
    assert p1 is not None and p1.kind == "forward"
    assert p1.route.name == "review"
    assert p1.command == "复盘"
    assert p1.text == "第一行\n第二行"

    p2 = parse_command("／复盘 全角斜杠", cfg)
    assert p2 is not None and p2.route.name == "review"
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


def test_extract_quote_and_attachments_without_touching_file_property() -> None:
    event = FakeEvent(
        "/复盘 看附件",
        messages=[
            FakeAt(qq="bot_1", name="Bot"),
            FakeReply(id="m1", message_str=""),
            FakeReply(id="m2", chain=[FakePlain("引用的"), FakePlain("内容")]),
            FakeImage(url="https://example.invalid/img.png"),
            FakeFile(name="report.pdf", file_="/tmp/report.pdf", url="https://example.invalid/report.pdf"),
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

    help_text = format_help_reply()
    assert "/orca whoami" in help_text
    assert "secret.example.invalid" not in help_text
