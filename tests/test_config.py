"""Tests for metadata.yaml, _conf_schema.json, BridgeConfig, and repo hygiene."""

from __future__ import annotations

import json
import re
import struct
from pathlib import Path

import yaml

from orca_bridge.config import BridgeConfig

ROOT = Path(__file__).resolve().parent.parent


def test_metadata_yaml_valid() -> None:
    data = yaml.safe_load((ROOT / "metadata.yaml").read_text(encoding="utf-8"))
    assert data["name"] == "astrbot_plugin_orca_bridge"
    assert data["display_name"] == "Orca Bridge"
    assert data["short_desc"]
    assert data["desc"]
    assert data["version"] == "0.3.0"
    assert data["author"] == "qiupo"
    assert data["category"] == "integration"
    assert isinstance(data["tags"], list) and "orca" in data["tags"]
    assert data["social_link"] == "https://github.com/qiupo"
    assert data["astrbot_version"] == ">=4.29.4"
    assert data["repo"] == "https://github.com/qiupo/astrbot_plugin_orca_bridge"


def test_logo_png_valid() -> None:
    logo_path = ROOT / "logo.png"
    assert logo_path.is_file(), "logo.png is missing"
    raw = logo_path.read_bytes()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", raw[16:24])
    assert (width, height) == (256, 256)
    assert len(raw) < 1024 * 1024


def test_conf_schema_valid_structure_and_defaults() -> None:
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    allowed_types = {"string", "int", "float", "bool", "list", "object", "template_list"}

    for key, node in schema.items():
        assert node["type"] in allowed_types, f"unexpected type for {key}"
        assert node.get("description"), f"missing description for {key}"
        assert node.get("hint"), f"missing hint for {key}"

    assert schema["allow_astrbot_admins"]["default"] is False
    assert schema["reject_reply_enabled"]["default"] is False
    assert schema["allowed_users"]["default"] == []
    assert schema["allowed_platforms"]["default"] == []
    assert schema["allowed_groups"]["default"] == []

    routes = schema["routes"]
    assert routes["type"] == "template_list"
    assert routes["default"] == []
    orca_route = routes["templates"]["orca_route"]
    assert orca_route["name"] == "Orca Bot 路由"
    for item_key in (
        "name",
        "enabled",
        "description",
        "webhook_url",
        "aliases",
        "ack_message",
        "timeout_seconds",
        "allowed_users",
    ):
        assert item_key in orca_route["items"]
        assert orca_route["items"][item_key].get("description")
        assert orca_route["items"][item_key].get("hint")
    assert orca_route["items"]["webhook_url"]["secret"] is True

    session = schema["session"]
    assert session["type"] == "object"
    session_items = session["items"]
    assert session_items["enabled"]["default"] is True
    assert session_items["auto_attach_private"]["default"] is True
    assert session_items["auto_attach_group"]["default"] is False
    assert session_items["group_require_at"]["default"] is True
    assert session_items["idle_timeout_minutes"]["default"] == 30
    assert session_items["pass_through_slash_commands"]["default"] is True
    assert session_items["ack_cooldown_seconds"]["default"] == 15
    assert session_items["coalesce_seconds"]["default"] == 0.0
    for item_key, item_node in session_items.items():
        assert item_node["type"] in allowed_types, f"unexpected session type for {item_key}"
        assert item_node.get("description")
        assert item_node.get("hint")

    reply = schema["reply_server"]
    assert reply["type"] == "object"
    items = reply["items"]
    assert items["enabled"]["default"] is True
    assert items["host"]["default"] == "0.0.0.0"
    assert items["port"]["default"] == 6189
    assert items["public_base_url"]["default"] == ""
    assert items["auth_token"]["default"] == ""
    assert items["auth_token"]["secret"] is True
    assert items["require_recent_session"]["default"] is True
    assert items["session_ttl_hours"]["default"] == 72
    assert items["allowed_reply_umos"]["default"] == []
    assert items["max_chunk_chars"]["default"] == 1500
    assert items["chunk_delay_seconds"]["default"] == 0.5
    assert items["max_chunks_per_request"]["default"] == 6

    push_targets = items["push_targets"]
    assert push_targets["type"] == "template_list"
    assert push_targets["default"] == []
    target_tmpl = push_targets["templates"]["push_target"]
    assert target_tmpl["name"] == "主动推送目标"
    for item_key in ("name", "umo", "enabled", "note"):
        assert item_key in target_tmpl["items"]
        assert target_tmpl["items"][item_key].get("description")
        assert target_tmpl["items"][item_key].get("hint")
    assert target_tmpl["items"]["enabled"]["default"] is True


def test_bridge_config_parsing_and_normalization() -> None:
    cfg = BridgeConfig.from_mapping(
        {
            "allowed_users": [" wechat_native:u1 ", "u2", "u2", ""],
            "allow_astrbot_admins": False,
            "default_route": " /Review ",
            "routes": [
                "bad-item",
                {"name": "   ", "webhook_url": "https://example.invalid/empty"},
                {
                    "name": " review ",
                    "enabled": True,
                    "description": "视频复盘",
                    "webhook_url": "https://example.invalid/hook1 ",
                    "aliases": ["/复盘", "／视频复盘", "复盘", ""],
                    "ack_message": "收到({route})",
                    "timeout_seconds": 0,
                    "allowed_users": ["wechat_native:u1"],
                },
                {
                    "name": "disabled_bot",
                    "enabled": False,
                    "webhook_url": "https://example.invalid/hook2",
                    "aliases": ["关闭"],
                },
            ],
            "session": {
                "enabled": False,
                "auto_attach_private": False,
                "auto_attach_group": True,
                "group_require_at": False,
                "idle_timeout_minutes": -10,
                "pass_through_slash_commands": False,
                "ack_cooldown_seconds": -3,
                "coalesce_seconds": 99.5,
            },
            "reply_server": {
                "enabled": True,
                "public_base_url": "http://example.invalid:6189///",
                "session_ttl_hours": -5,
                "max_chunk_chars": 10,
                "chunk_delay_seconds": 9.9,
                "max_chunks_per_request": 99,
                "allowed_reply_umos": ["wechat_native:FriendMessage:legacy"],
                "push_targets": [
                    "bad-entry",
                    {"name": "   ", "umo": "wechat_native:FriendMessage:empty"},
                    {
                        "name": " daily_group ",
                        "umo": "wechat_native:GroupMessage:account-demo|group|10001%40chatroom",
                        "enabled": True,
                        "note": "每日摘要",
                    },
                    {
                        "name": "DAILY_GROUP",
                        "umo": "wechat_native:GroupMessage:account-demo|group|99999%40chatroom",
                        "enabled": True,
                    },
                    {
                        "name": "muted",
                        "umo": "wechat_native:FriendMessage:account-demo|private|u_muted",
                        "enabled": False,
                        "note": "暂停",
                    },
                    {
                        "name": "no_umo",
                        "umo": "",
                        "enabled": True,
                    },
                ],
            },
        }
    )

    assert cfg.allowed_users == ("wechat_native:u1", "u2")
    assert cfg.has_any_global_access_rule() is True
    assert len(cfg.routes) == 2
    assert [r.name for r in cfg.enabled_routes()] == ["review"]
    route = cfg.enabled_routes()[0]
    assert route.aliases == ("复盘", "视频复盘")
    assert route.timeout_seconds == 1
    assert cfg.find_route("REVIEW") == route
    assert cfg.find_route("视频复盘") == route
    assert cfg.find_route("disabled_bot") is None
    assert cfg.find_route_by_alias("/复盘") == (route, "复盘")
    assert cfg.resolve_default_route() == route

    assert cfg.session.enabled is False
    assert cfg.session.auto_attach_private is False
    assert cfg.session.auto_attach_group is True
    assert cfg.session.group_require_at is False
    assert cfg.session.idle_timeout_minutes == 0
    assert cfg.session.pass_through_slash_commands is False
    assert cfg.session.ack_cooldown_seconds == 0
    assert cfg.session.coalesce_seconds == 30.0

    assert cfg.reply_server.public_base_url == "http://example.invalid:6189"
    assert cfg.reply_server.reply_url == "http://example.invalid:6189/reply"
    assert cfg.reply_server.session_ttl_hours == 1
    assert cfg.reply_server.max_chunk_chars == 100
    assert cfg.reply_server.chunk_delay_seconds == 5.0
    assert cfg.reply_server.max_chunks_per_request == 20
    assert [t.name for t in cfg.reply_server.push_targets] == [
        "daily_group",
        "muted",
        "no_umo",
    ]
    assert cfg.reply_server.enabled_push_target_names() == ["daily_group"]
    assert cfg.reply_server.find_push_target("DAILY_GROUP") is not None
    assert cfg.reply_server.find_push_target("muted") is None
    assert cfg.reply_server.find_push_target("muted", include_disabled=True) is not None
    assert cfg.reply_server.find_push_target("no_umo") is None
    assert cfg.reply_server.all_allowed_push_umos() == {
        "wechat_native:FriendMessage:legacy",
        "wechat_native:GroupMessage:account-demo|group|10001%40chatroom",
    }

    low_cfg = BridgeConfig.from_mapping(
        {
            "reply_server": {
                "chunk_delay_seconds": -1.0,
                "max_chunks_per_request": 0,
            }
        }
    )
    assert low_cfg.reply_server.chunk_delay_seconds == 0.0
    assert low_cfg.reply_server.max_chunks_per_request == 1


def test_session_config_defaults_and_float_guards() -> None:
    cfg = BridgeConfig.from_mapping(
        {
            "session": {
                "coalesce_seconds": True,
                "idle_timeout_minutes": "bad",
                "ack_cooldown_seconds": False,
            }
        }
    )
    assert cfg.reply_server.public_base_url == ""
    assert cfg.session.enabled is True
    assert cfg.session.auto_attach_private is True
    assert cfg.session.auto_attach_group is False
    assert cfg.session.group_require_at is True
    assert cfg.session.idle_timeout_minutes == 30
    assert cfg.session.pass_through_slash_commands is True
    assert cfg.session.ack_cooldown_seconds == 15
    assert cfg.session.coalesce_seconds == 0.0

    cfg_nan = BridgeConfig.from_mapping({"session": {"coalesce_seconds": float("nan")}})
    assert cfg_nan.session.coalesce_seconds == 0.0

    cfg_neg = BridgeConfig.from_mapping({"session": {"coalesce_seconds": -2.5}})
    assert cfg_neg.session.coalesce_seconds == 0.0


def test_default_route_fallback_rules() -> None:
    single_cfg = BridgeConfig.from_mapping(
        {
            "routes": [
                {"name": "only_one", "enabled": True, "webhook_url": "https://example.invalid/1"},
                {"name": "off", "enabled": False, "webhook_url": "https://example.invalid/2"},
            ]
        }
    )
    assert single_cfg.resolve_default_route() is not None
    assert single_cfg.resolve_default_route().name == "only_one"

    multi_cfg = BridgeConfig.from_mapping(
        {
            "routes": [
                {"name": "a", "enabled": True, "webhook_url": "https://example.invalid/a"},
                {"name": "b", "enabled": True, "webhook_url": "https://example.invalid/b"},
            ]
        }
    )
    assert multi_cfg.resolve_default_route() is None

    invalid_default_cfg = BridgeConfig.from_mapping(
        {
            "default_route": "missing",
            "routes": [
                {"name": "a", "enabled": True, "webhook_url": "https://example.invalid/a"},
            ],
        }
    )
    assert invalid_default_cfg.resolve_default_route() is None


def test_repo_hygiene_no_stdlib_logging_or_personal_identifiers() -> None:
    prod_files = [ROOT / "main.py", *sorted((ROOT / "orca_bridge").glob("*.py"))]
    logging_import_re = re.compile(r"^(?:import|from)\s+logging\b", flags=re.MULTILINE)
    for path in prod_files:
        text = path.read_text(encoding="utf-8")
        assert not logging_import_re.search(text), f"stdlib logging import found in {path}"

    banned_ip = f"{192}.{168}.{123}.{43}"
    banned_id = f"{19065}{94458}"
    skip_dirs = {".git", ".pytest_cache", ".ruff_cache", "__pycache__"}
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in skip_dirs for part in path.parts):
            continue
        if path.suffix.lower() in {".pyc", ".db", ".png", ".jpg", ".jpeg", ".webp", ".ico"}:
            continue
        text = path.read_text(encoding="utf-8")
        assert banned_ip not in text, f"personal IP found in {path}"
        assert banned_id not in text, f"personal ID found in {path}"
