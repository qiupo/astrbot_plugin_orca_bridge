"""Fail-closed sender, platform, group, and route authorization."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from .config import BridgeConfig, RouteConfig


@dataclass(frozen=True)
class SenderContext:
    """Platform-agnostic sender and chat metadata extracted from an event."""

    sender_id: str
    sender_name: str
    platform_name: str
    platform_id: str
    is_admin: bool
    is_private: bool
    group_id: str
    session_id: str
    umo: str


@dataclass(frozen=True)
class AuthResult:
    """Outcome of an authorization check."""

    allowed: bool
    reason: str


def match_scoped_id(
    entries: Iterable[str],
    target_id: str,
    platform_name: str,
    platform_id: str,
) -> bool:
    """Match an ID against raw or platform-scoped allowlist entries.

    Supported formats:
    - ``<target_id>``
    - ``<platform_name>:<target_id>``
    - ``<platform_id>:<target_id>``
    """
    clean_target = str(target_id or "").strip()
    if not clean_target:
        return False
    clean_platform_name = str(platform_name or "").strip()
    clean_platform_id = str(platform_id or "").strip()

    candidates = {clean_target}
    if clean_platform_name:
        candidates.add(f"{clean_platform_name}:{clean_target}")
    if clean_platform_id:
        candidates.add(f"{clean_platform_id}:{clean_target}")

    for entry in entries:
        clean_entry = str(entry or "").strip()
        if clean_entry and clean_entry in candidates:
            return True
    return False


def check_global_access(config: BridgeConfig, ctx: SenderContext) -> AuthResult:
    """Evaluate platform, group, and global sender allowlist rules (fail-closed)."""
    if config.allowed_platforms:
        allowed_platforms = {p.strip() for p in config.allowed_platforms if p.strip()}
        if (
            ctx.platform_name not in allowed_platforms
            and ctx.platform_id not in allowed_platforms
        ):
            return AuthResult(False, "platform_not_allowed")

    if (
        not ctx.is_private
        and config.allowed_groups
        and not match_scoped_id(
            config.allowed_groups,
            ctx.group_id,
            ctx.platform_name,
            ctx.platform_id,
        )
    ):
        return AuthResult(False, "group_not_allowed")

    if not config.has_any_global_access_rule():
        return AuthResult(False, "empty_whitelist")

    if match_scoped_id(
        config.allowed_users,
        ctx.sender_id,
        ctx.platform_name,
        ctx.platform_id,
    ):
        return AuthResult(True, "allowed_user")

    if config.allow_astrbot_admins and ctx.is_admin:
        return AuthResult(True, "allowed_admin")

    return AuthResult(False, "user_not_allowed")


def check_route_access(
    config: BridgeConfig,
    route: RouteConfig,
    ctx: SenderContext,
) -> AuthResult:
    """Evaluate both global access and optional route-level user allowlist."""
    global_result = check_global_access(config, ctx)
    if not global_result.allowed:
        return global_result

    if route.allowed_users and not match_scoped_id(
        route.allowed_users,
        ctx.sender_id,
        ctx.platform_name,
        ctx.platform_id,
    ):
        return AuthResult(False, "route_user_not_allowed")

    return global_result
