"""Tests for metadata.yaml, _conf_schema.json, and BridgeConfig parsing."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

from orca_bridge.config import BridgeConfig

ROOT = Path(__file__).resolve().parent.parent


def test_metadata_yaml_valid() -> None:
    data = yaml.safe_load((ROOT / "metadata.yaml").read_text(encoding="utf-8"))
    assert data["name"] == "astrbot_plugin_orca_bridge"
    assert data["display_name"] == "Orca Bridge"
    assert data["version"] == "v0.1.0"
    assert data["astrbot_version"] == ">=4.29.4"
    assert data["repo"] == "https://github.com/qiupo/astrbot_plugin_orca_bridge"


def test_conf_schema_valid_structure_and_defaults() -> None:
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    allowed_types = {"string", "int", "bool", "list", "object", "template_list"}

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

    reply = schema["reply_server"]
    assert reply["type"] == "object"
    items = reply["items"]
    assert items["enabled"]["default"] is True
    assert items["host"]["default"] == "0.0.0.0"
    assert items["port"]["default"] == 6189
    assert items["public_base_url"]["default"] == "http://192.168.123.43:6189"
    assert items["auth_token"]["default"] == ""
    assert items["require_recent_session"]["default"] is True
    assert items["session_ttl_hours"]["default"] == 72
    assert items["allowed_reply_umos"]["default"] == []
    assert items["max_chunk_chars"]["default"] == 1500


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
            "reply_server": {
                "enabled": True,
                "public_base_url": "http://example.invalid:6189///",
                "session_ttl_hours": -5,
                "max_chunk_chars": 10,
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
    assert cfg.reply_server.public_base_url == "http://example.invalid:6189"
    assert cfg.reply_server.reply_url == "http://example.invalid:6189/reply"
    assert cfg.reply_server.session_ttl_hours == 1
    assert cfg.reply_server.max_chunk_chars == 100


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
