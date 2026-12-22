"""Command parsing, event metadata extraction, and safe reply formatters."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any

from .auth import AuthResult, SenderContext
from .config import BridgeConfig, RouteConfig
from .session_store import ActiveSession, ConversationState

_LEADING_MENTIONS_RE = re.compile(r"^(?:@[^\s\u2005]+[\s\u2005]+)+")
_HEAD_TAIL_RE = re.compile(r"^(\S+)(?:[ \t\r\n\u2005]+(.*))?$", flags=re.DOTALL)
_SUBCOMMANDS = frozenset({"whoami", "bots", "targets", "help", "status"})
_WHOAMI_ALIASES = frozenset({"whoami", "id", "umo"})
_EXIT_ALIASES = frozenset({"exit", "stop", "leave", "quit", "退出"})
_ATTACH_ALIASES = frozenset({"use", "chat", "switch", "bind", "进入", "切换"})
_NEW_ALIASES = frozenset({"new", "reset", "新对话", "重置"})
_COMMAND_PREFIXES = ("/", "／")


@dataclass(frozen=True)
class ParsedCommand:
    """Result of parsing an incoming message against bridge commands and aliases."""

    kind: str
    command: str
    text: str
    raw_text: str
    route: RouteConfig | None = None
    requested_target: str = ""


def _split_head_tail(text: str) -> tuple[str, str]:
    match = _HEAD_TAIL_RE.match(text)
    if not match:
        return "", ""
    return match.group(1), match.group(2) or ""


def strip_leading_mentions(text: str, *, force_strip: bool = True) -> str:
    """Strip leading @mentions from text (always when force_strip or before a prefix)."""
    match = _LEADING_MENTIONS_RE.match(text)
    if not match:
        return text
    remainder = text[match.end() :]
    if force_strip or remainder.startswith(_COMMAND_PREFIXES):
        return remainder
    return text


def is_other_slash_command(message_str: str) -> bool:
    """Return True when text after stripping leading mentions starts with / or ／."""
    cleaned = strip_leading_mentions((message_str or "").lstrip(), force_strip=True).lstrip()
    return cleaned.startswith(_COMMAND_PREFIXES)


def parse_command(
    message_str: str,
    config: BridgeConfig,
    *,
    consumed_wake_prefix: str = "",
    allow_bare_orca: bool = False,
    has_at_component: bool = False,
) -> ParsedCommand | None:
    """Parse ``/orca`` commands or configured route shortcut aliases.

    Returns ``None`` when the message should not be intercepted as an explicit command.
    """
    text = message_str or ""
    if consumed_wake_prefix and not text.startswith(consumed_wake_prefix):
        raw_text = f"{consumed_wake_prefix}{text}"
    else:
        raw_text = text

    working = text.lstrip()
    working = strip_leading_mentions(
        working,
        force_strip=has_at_component or allow_bare_orca,
    ).lstrip()

    has_prefix = bool(consumed_wake_prefix)
    if working.startswith(_COMMAND_PREFIXES):
        has_prefix = True
        working = working[1:].lstrip()

    head, rest = _split_head_tail(working)
    if not head:
        return None

    if head.lower() == "orca" and (has_prefix or allow_bare_orca):
        if not rest:
            return ParsedCommand(
                kind="help",
                command="orca",
                text="",
                raw_text=raw_text,
            )
        first_word, tail = _split_head_tail(rest)
        lower_first = first_word.lower()
        if not tail and lower_first in _WHOAMI_ALIASES:
            return ParsedCommand(
                kind="whoami",
                command="orca",
                text="",
                raw_text=raw_text,
            )
        if not tail and lower_first in _SUBCOMMANDS:
            return ParsedCommand(
                kind=lower_first,
                command="orca",
                text="",
                raw_text=raw_text,
            )
        if not tail and lower_first in _EXIT_ALIASES:
            return ParsedCommand(
                kind="exit",
                command="orca",
                text="",
                raw_text=raw_text,
            )
        if lower_first in _ATTACH_ALIASES:
            if not tail:
                return ParsedCommand(
                    kind="attach_session",
                    command="orca",
                    text="",
                    raw_text=raw_text,
                )
            arg1, remainder = _split_head_tail(tail)
            matched = config.find_route(arg1)
            if matched is not None:
                return ParsedCommand(
                    kind="attach_session",
                    command="orca",
                    text=remainder,
                    raw_text=raw_text,
                    route=matched,
                    requested_target=arg1,
                )
            return ParsedCommand(
                kind="unknown_route",
                command="orca",
                text=remainder,
                raw_text=raw_text,
                requested_target=arg1,
            )
        if lower_first in _NEW_ALIASES:
            if not tail:
                return ParsedCommand(
                    kind="new_session",
                    command="orca",
                    text="",
                    raw_text=raw_text,
                )
            arg1, remainder = _split_head_tail(tail)
            matched = config.find_route(arg1)
            if matched is not None:
                return ParsedCommand(
                    kind="new_session",
                    command="orca",
                    text=remainder,
                    raw_text=raw_text,
                    route=matched,
                    requested_target=arg1,
                )
            return ParsedCommand(
                kind="new_session",
                command="orca",
                text=tail,
                raw_text=raw_text,
            )

        matched_route = config.find_route(first_word)
        if matched_route is not None:
            return ParsedCommand(
                kind="forward",
                command="orca",
                text=tail,
                raw_text=raw_text,
                route=matched_route,
                requested_target=first_word,
            )

        default_route = config.resolve_default_route()
        if default_route is not None:
            return ParsedCommand(
                kind="forward",
                command="orca",
                text=rest,
                raw_text=raw_text,
                route=default_route,
            )

        return ParsedCommand(
            kind="no_default_route",
            command="orca",
            text=rest,
            raw_text=raw_text,
            requested_target=first_word,
        )

    if has_prefix:
        alias_match = config.find_route_by_alias(head)
        if alias_match is not None:
            route, canonical_alias = alias_match
            return ParsedCommand(
                kind="forward",
                command=canonical_alias,
                text=rest,
                raw_text=raw_text,
                route=route,
                requested_target=canonical_alias,
            )

    return None


def _component_kind(comp: Any) -> str:
    comp_type = getattr(comp, "type", None)
    if comp_type is not None:
        value = getattr(comp_type, "value", comp_type)
        name = str(value).strip()
        if "." in name:
            name = name.rsplit(".", 1)[-1]
        return name.lower()
    return comp.__class__.__name__.lower()


def _safe_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _extract_reply_text(comp: Any) -> str:
    message_str = _safe_str(getattr(comp, "message_str", ""))
    if message_str:
        return message_str

    chain = getattr(comp, "chain", None)
    if isinstance(chain, (list, tuple)):
        parts: list[str] = []
        for child in chain:
            if _component_kind(child) == "plain":
                child_text = _safe_str(getattr(child, "text", ""))
                if child_text:
                    parts.append(child_text)
        if parts:
            return " ".join(parts)

    return _safe_str(getattr(comp, "text", ""))


def _extract_attachment_info(comp: Any, kind: str) -> dict[str, str]:
    url = _safe_str(getattr(comp, "url", ""))
    name = _safe_str(getattr(comp, "name", ""))

    if kind == "file":
        # CRITICAL: Never access comp.file on AstrBot's File component because
        # that property triggers a warning/sync download attempt.
        raw_path = _safe_str(getattr(comp, "file_", ""))
    else:
        raw_path = _safe_str(getattr(comp, "file", ""))

    if not url and raw_path.startswith(("http://", "https://")):
        url = raw_path
    if not name:
        path_candidate = _safe_str(getattr(comp, "path", "")) or raw_path
        if path_candidate and not path_candidate.startswith(
            ("http://", "https://", "base64://")
        ):
            name = os.path.basename(path_candidate)
        elif url:
            name = os.path.basename(url.split("?", 1)[0].split("#", 1)[0])

    return {
        "type": kind,
        "name": name,
        "url": url,
    }


def _get_event_messages(event: Any) -> list[Any]:
    getter = getattr(event, "get_messages", None)
    if callable(getter):
        messages = getter()
        if isinstance(messages, (list, tuple)):
            return list(messages)
    msg_obj = getattr(event, "message_obj", None)
    raw_messages = getattr(msg_obj, "message", None)
    if isinstance(raw_messages, (list, tuple)):
        return list(raw_messages)
    return []


def has_at_component(event: Any) -> bool:
    """Return True if the event message chain contains an At mention component."""
    for comp in _get_event_messages(event):
        if _component_kind(comp) in {"at", "atall"}:
            return True
    return False


def _call_or_default(obj: Any, attr: str, default: Any) -> Any:
    value = getattr(obj, attr, default)
    if callable(value):
        try:
            return value()
        except TypeError:
            return default
    return value


def extract_message_id(event: Any) -> str:
    """Extract platform message ID when exposed by the event, else empty string."""
    msg_obj = getattr(event, "message_obj", None)
    msg_id = _safe_str(getattr(msg_obj, "message_id", ""))
    if msg_id:
        return msg_id
    return _safe_str(_call_or_default(event, "get_message_id", ""))


def is_bot_mentioned(event: Any, message_str: str = "") -> bool:
    """Return True when the event explicitly mentions or wakes the bot."""
    if has_at_component(event):
        return True
    get_extra = getattr(event, "get_extra", None)
    if callable(get_extra) and _safe_str(get_extra("_consumed_wake_prefix", "")):
        return True
    if bool(getattr(event, "is_at_or_wake_command", False)):
        return True
    return bool(_LEADING_MENTIONS_RE.match((message_str or "").lstrip()))


def extract_quote_and_attachments(
    event: Any,
) -> tuple[str, list[dict[str, str]]]:
    """Extract quoted reply text and attachment metadata without downloading media."""
    quote_parts: list[str] = []
    attachments: list[dict[str, str]] = []

    for comp in _get_event_messages(event):
        kind = _component_kind(comp)
        if kind == "reply":
            reply_text = _extract_reply_text(comp)
            if reply_text:
                quote_parts.append(reply_text)
        elif kind in {"image", "file", "video", "record"}:
            attachments.append(_extract_attachment_info(comp, kind))

    return "\n".join(quote_parts).strip(), attachments


def extract_sender_context(event: Any) -> SenderContext:
    """Extract platform-agnostic sender and chat context from an AstrBot event."""
    platform_name = _safe_str(_call_or_default(event, "get_platform_name", ""))
    platform_id = _safe_str(_call_or_default(event, "get_platform_id", ""))
    sender_id = _safe_str(_call_or_default(event, "get_sender_id", ""))
    sender_name = _safe_str(_call_or_default(event, "get_sender_name", ""))
    is_admin = bool(_call_or_default(event, "is_admin", False))
    is_private = bool(_call_or_default(event, "is_private_chat", False))
    group_id = _safe_str(_call_or_default(event, "get_group_id", ""))
    session_id = _safe_str(_call_or_default(event, "get_session_id", ""))
    umo = _safe_str(getattr(event, "unified_msg_origin", ""))
    return SenderContext(
        sender_id=sender_id,
        sender_name=sender_name,
        platform_name=platform_name,
        platform_id=platform_id,
        is_admin=is_admin,
        is_private=is_private,
        group_id=group_id,
        session_id=session_id,
        umo=umo,
    )


def derive_group_push_umo(umo: str) -> str:
    """Derive a 3-segment group push UMO for pipe-delimited GroupMessage sessions."""
    raw = str(umo or "").strip()
    if not raw:
        return ""
    parts = raw.split(":", 2)
    if len(parts) != 3 or parts[1] != "GroupMessage":
        return ""
    platform_id, msg_type, session_id = parts
    segments = session_id.split("|")
    if len(segments) not in {3, 4} or segments[1] != "group" or not segments[2]:
        return ""
    base_session = "|".join(segments[:3])
    return f"{platform_id}:{msg_type}:{base_session}"


def _infer_target_chat_type(umo: str) -> str:
    raw = str(umo or "").strip()
    parts = raw.split(":", 2)
    if len(parts) != 3:
        return "未知"
    msg_type = parts[1]
    if msg_type == "GroupMessage":
        return "群聊"
    if msg_type == "FriendMessage":
        return "私聊"
    return "未知"


def format_whoami_reply(ctx: SenderContext, auth: AuthResult) -> str:
    """Format caller-only identity info for allowlist onboarding (zero secrets)."""
    status_label = "已授权" if auth.allowed else f"未授权（{auth.reason}）"
    suggested = (
        f"{ctx.platform_name}:{ctx.sender_id}"
        if ctx.platform_name and ctx.sender_id
        else ctx.sender_id
    )
    lines = [
        "当前会话信息：",
        f"- sender_id: {ctx.sender_id or '(空)'}",
        f"- platform_name: {ctx.platform_name or '(空)'}",
        f"- platform_id: {ctx.platform_id or '(空)'}",
        f"- umo: {ctx.umo or '(空)'}",
    ]
    if not ctx.is_private:
        recommended_group_umo = derive_group_push_umo(ctx.umo)
        if recommended_group_umo:
            lines.append(f"- 群推送推荐 UMO（3段）：{recommended_group_umo}")
    lines.append(f"- 白名单状态: {status_label}")
    if suggested:
        lines.append(f"- 推荐白名单条目: {suggested}")
    return "\n".join(lines)


def format_targets_reply(config: BridgeConfig) -> str:
    """Format configured push targets without exposing raw UMOs or secrets."""
    targets = config.reply_server.push_targets
    legacy_count = len(config.reply_server.allowed_reply_umos)
    if not targets:
        msg = "当前尚未配置任何命名推送目标（reply_server.push_targets）。请在 AstrBot WebUI 中添加。"
        if legacy_count:
            msg += f"\n另有 {legacy_count} 条兼容白名单 UMO（allowed_reply_umos，已隐藏）。"
        return msg

    lines = ["已配置的命名推送目标："]
    for target in targets:
        status_label = "启用" if (target.enabled and target.umo) else "已禁用"
        type_label = _infer_target_chat_type(target.umo)
        note_text = f" - {target.note}" if target.note else ""
        lines.append(f"- {target.name} [{status_label} | {type_label}]{note_text}")
    if legacy_count:
        lines.append(f"（另有 {legacy_count} 条兼容白名单 UMO 已隐藏）")
    return "\n".join(lines)


def format_bots_reply(config: BridgeConfig) -> str:
    """Format enabled routes without exposing Webhook URLs, tokens, or allowlists."""
    enabled = config.enabled_routes()
    if not enabled:
        return "当前没有已启用的 Orca 路由。请在 AstrBot WebUI 中配置 routes。"

    default_route = config.resolve_default_route()
    default_name = default_route.name if default_route else ""
    lines = ["已启用的 Orca 路由："]
    for route in enabled:
        tag = " [默认]" if route.name == default_name else ""
        alias_text = (
            f" | 别名: {', '.join('/' + a for a in route.aliases)}"
            if route.aliases
            else ""
        )
        desc_text = f" - {route.description}" if route.description else ""
        lines.append(f"- {route.name}{tag}{alias_text}{desc_text}")
    return "\n".join(lines)


def format_session_attached_reply(
    route_name: str,
    *,
    idle_timeout_minutes: int,
    group_require_at: bool,
    is_private: bool,
) -> str:
    """Format confirmation when a sticky continuous chat session is attached."""
    if idle_timeout_minutes > 0:
        timeout_hint = f"空闲 {idle_timeout_minutes} 分钟自动退出"
    else:
        timeout_hint = "不自动超时"
    if not is_private and group_require_at:
        send_hint = "后续 @机器人 发消息即可继续对话"
    else:
        send_hint = "后续直接发消息即可继续对话"
    return (
        f"已进入 Orca 连续对话（{route_name}），{send_hint}（{timeout_hint}）。\n"
        "发送 /orca new 开启新对话，发送 /orca status 查看状态，发送 /orca exit 退出。"
    )


def format_status_reply(
    active: ActiveSession | None,
    conversation: ConversationState | None,
    *,
    now: float,
    pending_count: int = 0,
) -> str:
    """Format current continuous session and conversation state without secrets."""
    if active is None:
        return (
            "当前未进入 Orca 连续对话。\n"
            "发送 /orca use <路由名> 或 /<别名> 即可进入。"
        )
    if active.expires_at > 0.0:
        remaining = max(0, int(active.expires_at - now))
        mins, secs = divmod(remaining, 60)
        ttl_text = f"约 {mins} 分 {secs} 秒"
    else:
        ttl_text = "永不自动超时"

    lines = [
        "当前 Orca 连续对话状态：",
        f"- 路由: {active.route}",
        f"- 剩余有效期: {ttl_text}",
    ]
    if conversation is not None:
        lines.append(f"- 会话 ID: {conversation.conversation_id}")
        lines.append(f"- 已发送轮次: {conversation.turn_count}")
    if pending_count > 0:
        lines.append(f"- 待合并消息: {pending_count} 条")
    lines.append("提示：发送 /orca new 开启新对话，发送 /orca exit 退出连续对话。")
    return "\n".join(lines)


def format_help_reply() -> str:
    """Format concise usage instructions without leaking routes or secrets."""
    return (
        "Orca Bridge 使用说明：\n"
        "- /orca <路由名或别名> <消息内容>：转发到指定 Orca Bot\n"
        "- /orca <消息内容>：转发到默认路由（或唯一已启用路由）\n"
        "- /<别名> <消息内容>：通过路由快捷别名直接触发（不带内容则进入连续对话）\n"
        "- /orca use <路由名> [消息]：进入连续对话模式，后续直接发消息即可续聊\n"
        "- /orca status：查看当前连续对话状态与轮次\n"
        "- /orca new [路由名] [消息]：开启新对话（重置会话 ID 与轮次）\n"
        "- /orca exit：退出当前连续对话模式\n"
        "- /orca whoami（或 /orca id、/orca umo）：查看身份与 umo（群聊附带 3 段推荐推送 UMO）\n"
        "- /orca bots：查看已启用的路由列表（仅白名单用户可用）\n"
        "- /orca targets：查看已配置的命名推送目标（仅白名单用户可用，不显示完整 UMO）\n"
        "- /orca help：显示本帮助信息"
    )
