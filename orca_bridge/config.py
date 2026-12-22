"""Defensive configuration parsing for astrbot_plugin_orca_bridge."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


def _to_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def _to_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    return default


def _to_int(
    value: Any,
    default: int,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if isinstance(value, bool):
        result = default
    else:
        try:
            result = int(value) if value is not None else default
        except (TypeError, ValueError):
            result = default
    if min_value is not None and result < min_value:
        return min_value
    if max_value is not None and result > max_value:
        return max_value
    return result


def _to_float(
    value: Any,
    default: float,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    if isinstance(value, bool):
        result = default
    else:
        try:
            result = float(value) if value is not None else default
        except (TypeError, ValueError):
            result = default
    if math.isnan(result):
        result = default
    if min_value is not None and result < min_value:
        result = min_value
    if max_value is not None and result > max_value:
        result = max_value
    return result


def _to_str_tuple(value: Any) -> tuple[str, ...]:
    if not value:
        return ()
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item).strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return tuple(result)


def _normalize_aliases(value: Any) -> tuple[str, ...]:
    raw_items = _to_str_tuple(value)
    result: list[str] = []
    seen_lower: set[str] = set()
    for item in raw_items:
        cleaned = item.lstrip("/／").strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            result.append(cleaned)
    return tuple(result)


@dataclass(frozen=True)
class RouteConfig:
    """Configuration for a single Orca bot webhook route."""

    name: str
    enabled: bool = True
    description: str = ""
    webhook_url: str = ""
    aliases: tuple[str, ...] = ()
    ack_message: str = "已转发给 Orca（{route}），处理完成后会回复到这里。"
    timeout_seconds: int = 15
    allowed_users: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> RouteConfig | None:
        name = _to_str(raw.get("name"))
        if not name:
            return None
        ack_raw = raw.get("ack_message")
        ack_message = (
            "已转发给 Orca（{route}），处理完成后会回复到这里。"
            if ack_raw is None
            else str(ack_raw).strip()
        )
        return cls(
            name=name,
            enabled=_to_bool(raw.get("enabled"), True),
            description=_to_str(raw.get("description")),
            webhook_url=_to_str(raw.get("webhook_url")),
            aliases=_normalize_aliases(raw.get("aliases")),
            ack_message=ack_message,
            timeout_seconds=_to_int(raw.get("timeout_seconds"), 15, min_value=1),
            allowed_users=_to_str_tuple(raw.get("allowed_users")),
        )


@dataclass(frozen=True)
class SessionConfig:
    """Configuration for sticky multi-turn chat sessions and burst handling."""

    enabled: bool = True
    auto_attach_private: bool = True
    auto_attach_group: bool = False
    group_require_at: bool = True
    idle_timeout_minutes: int = 30
    pass_through_slash_commands: bool = True
    ack_cooldown_seconds: int = 15
    coalesce_seconds: float = 0.0

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> SessionConfig:
        data = raw if isinstance(raw, Mapping) else {}
        return cls(
            enabled=_to_bool(data.get("enabled"), True),
            auto_attach_private=_to_bool(data.get("auto_attach_private"), True),
            auto_attach_group=_to_bool(data.get("auto_attach_group"), False),
            group_require_at=_to_bool(data.get("group_require_at"), True),
            idle_timeout_minutes=_to_int(
                data.get("idle_timeout_minutes"),
                30,
                min_value=0,
            ),
            pass_through_slash_commands=_to_bool(
                data.get("pass_through_slash_commands"),
                True,
            ),
            ack_cooldown_seconds=_to_int(
                data.get("ack_cooldown_seconds"),
                15,
                min_value=0,
            ),
            coalesce_seconds=_to_float(
                data.get("coalesce_seconds"),
                0.0,
                min_value=0.0,
                max_value=30.0,
            ),
        )


@dataclass(frozen=True)
class PushTargetConfig:
    """Configuration for a named proactive push destination."""

    name: str
    umo: str = ""
    enabled: bool = True
    note: str = ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> PushTargetConfig | None:
        name = _to_str(raw.get("name"))
        if not name:
            return None
        return cls(
            name=name,
            umo=_to_str(raw.get("umo")),
            enabled=_to_bool(raw.get("enabled"), True),
            note=_to_str(raw.get("note")),
        )


@dataclass(frozen=True)
class ReplyServerConfig:
    """Configuration for the embedded aiohttp reply server."""

    enabled: bool = True
    host: str = "0.0.0.0"
    port: int = 6189
    public_base_url: str = ""
    auth_token: str = ""
    require_recent_session: bool = True
    session_ttl_hours: int = 72
    allowed_reply_umos: tuple[str, ...] = ()
    push_targets: tuple[PushTargetConfig, ...] = ()
    max_chunk_chars: int = 1500
    chunk_delay_seconds: float = 0.5
    max_chunks_per_request: int = 6

    @property
    def reply_url(self) -> str:
        if not self.public_base_url:
            return ""
        return f"{self.public_base_url}/reply"

    def enabled_push_targets(self) -> list[PushTargetConfig]:
        return [target for target in self.push_targets if target.enabled and target.umo]

    def enabled_push_target_names(self) -> list[str]:
        return [target.name for target in self.enabled_push_targets()]

    def find_push_target(
        self,
        name: str,
        *,
        include_disabled: bool = False,
    ) -> PushTargetConfig | None:
        key = str(name or "").strip().lower()
        if not key:
            return None
        for target in self.push_targets:
            if target.name.lower() != key:
                continue
            if include_disabled or (target.enabled and target.umo):
                return target
            return None
        return None

    def all_allowed_push_umos(self) -> set[str]:
        return set(self.allowed_reply_umos) | {
            target.umo for target in self.enabled_push_targets()
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> ReplyServerConfig:
        data = raw if isinstance(raw, Mapping) else {}
        host = _to_str(data.get("host"), "0.0.0.0") or "0.0.0.0"
        port = _to_int(data.get("port"), 6189, min_value=0)
        if port > 65535:
            port = 6189
        public_base_raw = data.get("public_base_url")
        if public_base_raw is None:
            public_base_url = ""
        else:
            public_base_url = str(public_base_raw).strip().rstrip("/")

        push_targets: list[PushTargetConfig] = []
        seen_target_names: set[str] = set()
        raw_targets = data.get("push_targets")
        if isinstance(raw_targets, (list, tuple)):
            for item in raw_targets:
                if not isinstance(item, Mapping):
                    continue
                parsed = PushTargetConfig.from_mapping(item)
                if parsed is None:
                    continue
                name_key = parsed.name.lower()
                if name_key in seen_target_names:
                    continue
                seen_target_names.add(name_key)
                push_targets.append(parsed)

        return cls(
            enabled=_to_bool(data.get("enabled"), True),
            host=host,
            port=port,
            public_base_url=public_base_url,
            auth_token=_to_str(data.get("auth_token")),
            require_recent_session=_to_bool(data.get("require_recent_session"), True),
            session_ttl_hours=_to_int(data.get("session_ttl_hours"), 72, min_value=1),
            allowed_reply_umos=_to_str_tuple(data.get("allowed_reply_umos")),
            push_targets=tuple(push_targets),
            max_chunk_chars=_to_int(data.get("max_chunk_chars"), 1500, min_value=100),
            chunk_delay_seconds=_to_float(
                data.get("chunk_delay_seconds"),
                0.5,
                min_value=0.0,
                max_value=5.0,
            ),
            max_chunks_per_request=_to_int(
                data.get("max_chunks_per_request"),
                6,
                min_value=1,
                max_value=20,
            ),
        )


@dataclass(frozen=True)
class BridgeConfig:
    """Top-level parsed plugin configuration."""

    allowed_users: tuple[str, ...] = ()
    allow_astrbot_admins: bool = False
    allowed_platforms: tuple[str, ...] = ()
    allowed_groups: tuple[str, ...] = ()
    default_route: str = ""
    reject_reply_enabled: bool = False
    reject_reply_message: str = "当前账号无权使用 Orca 桥接功能。"
    routes: tuple[RouteConfig, ...] = ()
    session: SessionConfig = field(default_factory=SessionConfig)
    reply_server: ReplyServerConfig = field(default_factory=ReplyServerConfig)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> BridgeConfig:
        data = raw if isinstance(raw, Mapping) else {}
        raw_routes = data.get("routes")
        routes: list[RouteConfig] = []
        if isinstance(raw_routes, (list, tuple)):
            for item in raw_routes:
                if not isinstance(item, Mapping):
                    continue
                parsed = RouteConfig.from_mapping(item)
                if parsed is not None:
                    routes.append(parsed)

        reject_msg_raw = data.get("reject_reply_message")
        reject_reply_message = (
            "当前账号无权使用 Orca 桥接功能。"
            if reject_msg_raw is None
            else str(reject_msg_raw).strip()
        )
        return cls(
            allowed_users=_to_str_tuple(data.get("allowed_users")),
            allow_astrbot_admins=_to_bool(data.get("allow_astrbot_admins"), False),
            allowed_platforms=_to_str_tuple(data.get("allowed_platforms")),
            allowed_groups=_to_str_tuple(data.get("allowed_groups")),
            default_route=_to_str(data.get("default_route")).lstrip("/／").strip(),
            reject_reply_enabled=_to_bool(data.get("reject_reply_enabled"), False),
            reject_reply_message=reject_reply_message,
            routes=tuple(routes),
            session=SessionConfig.from_mapping(data.get("session")),
            reply_server=ReplyServerConfig.from_mapping(data.get("reply_server")),
        )

    def enabled_routes(self) -> list[RouteConfig]:
        return [route for route in self.routes if route.enabled]

    def find_route(self, name_or_alias: str) -> RouteConfig | None:
        key = str(name_or_alias).lstrip("/／").strip().lower()
        if not key:
            return None
        enabled = self.enabled_routes()
        for route in enabled:
            if route.name.lower() == key:
                return route
        for route in enabled:
            for alias in route.aliases:
                if alias.lower() == key:
                    return route
        return None

    def find_route_by_alias(self, alias: str) -> tuple[RouteConfig, str] | None:
        key = str(alias).lstrip("/／").strip().lower()
        if not key:
            return None
        for route in self.enabled_routes():
            for candidate in route.aliases:
                if candidate.lower() == key:
                    return route, candidate
        return None

    def resolve_default_route(self) -> RouteConfig | None:
        if self.default_route:
            return self.find_route(self.default_route)
        enabled = self.enabled_routes()
        if len(enabled) == 1:
            return enabled[0]
        return None

    def has_any_global_access_rule(self) -> bool:
        return bool(self.allowed_users) or self.allow_astrbot_admins
