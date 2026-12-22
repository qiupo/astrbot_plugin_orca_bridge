"""Tests for fail-closed authorization rules."""

from __future__ import annotations

from orca_bridge.auth import SenderContext, check_global_access, check_route_access
from orca_bridge.config import BridgeConfig, RouteConfig


def _ctx(**overrides) -> SenderContext:
    defaults = {
        "sender_id": "12345",
        "sender_name": "Owner",
        "platform_name": "wechat_native",
        "platform_id": "wx_main",
        "is_admin": False,
        "is_private": True,
        "group_id": "",
        "session_id": "12345",
        "umo": "wx_main:FriendMessage:12345",
    }
    defaults.update(overrides)
    return SenderContext(**defaults)


def test_empty_whitelist_fails_closed_even_for_admin() -> None:
    cfg = BridgeConfig.from_mapping({})
    result = check_global_access(cfg, _ctx(is_admin=True))
    assert result.allowed is False
    assert result.reason == "empty_whitelist"


def test_raw_and_platform_scoped_user_matching() -> None:
    cfg_raw = BridgeConfig.from_mapping({"allowed_users": ["12345"]})
    assert check_global_access(cfg_raw, _ctx()).allowed is True
    assert check_global_access(cfg_raw, _ctx(sender_id="99999")).allowed is False

    cfg_name = BridgeConfig.from_mapping({"allowed_users": ["wechat_native:12345"]})
    assert check_global_access(cfg_name, _ctx()).allowed is True
    assert (
        check_global_access(cfg_name, _ctx(platform_name="qq_official")).allowed
        is False
    )

    cfg_id = BridgeConfig.from_mapping({"allowed_users": ["wx_main:12345"]})
    assert check_global_access(cfg_id, _ctx()).allowed is True
    assert check_global_access(cfg_id, _ctx(platform_id="wx_other")).allowed is False


def test_allow_astrbot_admins_toggle() -> None:
    cfg = BridgeConfig.from_mapping({"allow_astrbot_admins": True})
    assert check_global_access(cfg, _ctx(is_admin=True)).allowed is True
    assert check_global_access(cfg, _ctx(is_admin=False)).allowed is False


def test_allowed_platforms_and_groups() -> None:
    cfg = BridgeConfig.from_mapping(
        {
            "allowed_users": ["12345"],
            "allowed_platforms": ["wechat_native"],
            "allowed_groups": ["grp_ok", "qq_official:grp_qq"],
        }
    )
    # Private chat is NOT blocked by allowed_groups.
    assert check_global_access(cfg, _ctx(is_private=True, group_id="")).allowed is True
    # Allowed group passes.
    assert (
        check_global_access(cfg, _ctx(is_private=False, group_id="grp_ok")).allowed
        is True
    )
    # Disallowed group fails.
    res_group = check_global_access(cfg, _ctx(is_private=False, group_id="grp_no"))
    assert res_group.allowed is False
    assert res_group.reason == "group_not_allowed"
    # Disallowed platform fails.
    res_plat = check_global_access(cfg, _ctx(platform_name="telegram", platform_id="tg"))
    assert res_plat.allowed is False
    assert res_plat.reason == "platform_not_allowed"


def test_route_level_whitelist_requires_global_and_route_match() -> None:
    cfg = BridgeConfig.from_mapping({"allowed_users": ["u1", "u2"]})
    route = RouteConfig(name="vip", webhook_url="https://example.invalid/vip", allowed_users=("wechat_native:u1",))

    assert check_route_access(cfg, route, _ctx(sender_id="u1")).allowed is True
    res = check_route_access(cfg, route, _ctx(sender_id="u2"))
    assert res.allowed is False
    assert res.reason == "route_user_not_allowed"

    # Global deny overrides route allowlist.
    res_unlisted = check_route_access(cfg, route, _ctx(sender_id="u3"))
    assert res_unlisted.allowed is False
    assert res_unlisted.reason == "user_not_allowed"
