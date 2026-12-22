"""AstrBot plugin entry point for astrbot_plugin_orca_bridge."""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star, StarTools

from .orca_bridge import PLUGIN_NAME, PLUGIN_VERSION
from .orca_bridge.auth import SenderContext, check_global_access, check_route_access
from .orca_bridge.commands import (
    extract_message_id,
    extract_quote_and_attachments,
    extract_sender_context,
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
    strip_leading_mentions,
)
from .orca_bridge.config import BridgeConfig, RouteConfig
from .orca_bridge.reply_server import (
    ReplyServer,
    list_loaded_platforms,
    resolve_auth_token,
)
from .orca_bridge.session_store import SessionStore
from .orca_bridge.webhook import WebhookClient, build_webhook_payload, redact_secrets

_HANDLED_EXTRA_KEY = "_orca_bridge_handled"
_DEDUPE_TTL_SECONDS = 60.0
_DEDUPE_MAX_ENTRIES = 500


@dataclass
class _PendingItem:
    event: AstrMessageEvent
    command: str
    text: str
    raw_text: str
    quote_text: str
    attachments: list[dict[str, str]]
    sender_ctx: SenderContext
    route: RouteConfig
    trigger_mode: str


@dataclass
class _PendingBatch:
    items: list[_PendingItem] = field(default_factory=list)
    timer_task: asyncio.Task[None] | None = None


def _build_message_chain(text: str, images: list[str]) -> MessageChain:
    components: list[Any] = []
    if text:
        components.append(Plain(text))
    for image_url in images:
        components.append(Image.fromURL(image_url))
    return MessageChain(chain=components)


def _format_ack_message(
    template: str,
    *,
    route_name: str,
    turn: int,
    conversation_id: str,
) -> str:
    return (
        template.replace("{route}", route_name)
        .replace("{turn}", str(turn))
        .replace("{conversation_id}", conversation_id)
    )


class OrcaBridgePlugin(Star):
    """Cross-platform AstrBot <-> Orca webhook bridge plugin."""

    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | dict[str, Any] | None = None,
        *,
        data_dir: Path | None = None,
    ) -> None:
        super().__init__(context)
        self.context = context
        self.config = config if config is not None else {}
        self._explicit_data_dir = Path(data_dir) if data_dir is not None else None
        self._log = getattr(self, "logger", None) or logger
        self._webhook_client = WebhookClient()
        self._session_store: SessionStore | None = None
        self._reply_server: ReplyServer | None = None
        self._auth_token: str = ""
        self._seen_message_ids: dict[tuple[str, str], float] = {}
        self._conv_locks: dict[tuple[str, str, str], asyncio.Lock] = {}
        self._pending_batches: dict[tuple[str, str, str], _PendingBatch] = {}

        cfg = self._current_config()
        if not cfg.has_any_global_access_rule():
            self._log.warning(
                "[%s] allowed_users 为空且 allow_astrbot_admins=false，"
                "当前默认拒绝所有转发。请在 AstrBot WebUI 插件配置中填入白名单"
                "（可先在聊天中发送 /orca whoami 获取 sender_id）。",
                PLUGIN_NAME,
            )

    def _current_config(self) -> BridgeConfig:
        raw = self.config if isinstance(self.config, dict) else dict(self.config or {})
        return BridgeConfig.from_mapping(raw)

    def _resolve_data_dir(self) -> Path:
        if self._explicit_data_dir is not None:
            self._explicit_data_dir.mkdir(parents=True, exist_ok=True)
            return self._explicit_data_dir.resolve()
        return StarTools.get_data_dir(PLUGIN_NAME)

    async def initialize(self) -> None:
        """Initialize persistent session store and optional aiohttp reply server."""
        try:
            data_dir = self._resolve_data_dir()
            self._session_store = SessionStore(data_dir / "sessions.db")
            purged = self._session_store.purge_expired()
            if purged:
                self._log.info(
                    "[%s] Cleared %d expired session record(s).",
                    PLUGIN_NAME,
                    purged,
                )

            cfg = self._current_config()
            if cfg.reply_server.enabled:
                if not cfg.reply_server.public_base_url:
                    self._log.warning(
                        "[%s] reply_server.public_base_url 为空，Webhook payload 的 "
                        "reply.url 将为空字符串。如需 Orca 自动回发，请在 WebUI 中填写对外可访问地址。",
                        PLUGIN_NAME,
                    )
                token, token_path = resolve_auth_token(
                    cfg.reply_server.auth_token,
                    data_dir,
                )
                self._auth_token = token
                if token_path is not None:
                    self._log.info(
                        "[%s] Reply auth token ready at %s (mode 0600, value not logged).",
                        PLUGIN_NAME,
                        token_path,
                    )
                else:
                    self._log.info(
                        "[%s] Reply auth token loaded from plugin config (value not logged).",
                        PLUGIN_NAME,
                    )

                self._reply_server = ReplyServer(
                    config=cfg.reply_server,
                    auth_token=token,
                    session_store=self._session_store,
                    send_message=self.context.send_message,
                    list_platforms=lambda: list_loaded_platforms(self.context),
                    build_message_chain=_build_message_chain,
                    get_idle_timeout_minutes=lambda: (
                        self._current_config().session.idle_timeout_minutes
                    ),
                    logger=self._log,
                )
                await self._reply_server.start()
                self._log.info(
                    "[%s] v%s reply server listening on %s:%s.",
                    PLUGIN_NAME,
                    PLUGIN_VERSION,
                    cfg.reply_server.host,
                    self._reply_server.bound_port,
                )
            else:
                self._log.info(
                    "[%s] v%s initialized with reply server disabled.",
                    PLUGIN_NAME,
                    PLUGIN_VERSION,
                )
        except BaseException:
            await self.terminate()
            raise

    async def terminate(self) -> None:
        """Cancel pending coalesce timers and close server, HTTP client, and DB."""
        batches = list(self._pending_batches.values())
        self._pending_batches.clear()
        tasks: list[asyncio.Task[None]] = []
        for batch in batches:
            if batch.timer_task is not None and not batch.timer_task.done():
                batch.timer_task.cancel()
                tasks.append(batch.timer_task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        reply_server = self._reply_server
        self._reply_server = None
        session_store = self._session_store
        self._session_store = None
        self._auth_token = ""

        try:
            if reply_server is not None:
                await reply_server.stop()
        finally:
            try:
                await self._webhook_client.close()
            finally:
                if session_store is not None:
                    session_store.close()

    @filter.command("orca")
    async def on_orca_command(self, event: AstrMessageEvent) -> None:
        """Handle /orca commands and subcommands across all AstrBot platforms."""
        await self._handle_event(event, allow_bare_orca=True)

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_all_messages(self, event: AstrMessageEvent) -> None:
        """Handle prefixed /orca, shortcut aliases, and sticky session follow-ups."""
        await self._handle_event(event, allow_bare_orca=False)

    async def _send_plain(self, event: AstrMessageEvent, text: str) -> None:
        if text:
            await event.send(event.plain_result(text))

    async def _maybe_send_reject(
        self,
        event: AstrMessageEvent,
        cfg: BridgeConfig,
    ) -> None:
        if cfg.reject_reply_enabled and cfg.reject_reply_message:
            await self._send_plain(event, cfg.reject_reply_message)

    def _is_duplicate_message_id(self, umo: str, message_id: str) -> bool:
        if not message_id:
            return False
        now = time.monotonic()
        expired = [
            key
            for key, seen_at in self._seen_message_ids.items()
            if (now - seen_at) > _DEDUPE_TTL_SECONDS
        ]
        for key in expired:
            del self._seen_message_ids[key]

        dedupe_key = (umo, message_id)
        if dedupe_key in self._seen_message_ids:
            return True

        self._seen_message_ids[dedupe_key] = now
        while len(self._seen_message_ids) > _DEDUPE_MAX_ENTRIES:
            oldest_key = next(iter(self._seen_message_ids))
            del self._seen_message_ids[oldest_key]
        return False

    def _get_conv_lock(self, key: tuple[str, str, str]) -> asyncio.Lock:
        lock = self._conv_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._conv_locks[key] = lock
        return lock

    def _should_auto_attach(self, cfg: BridgeConfig, sender_ctx: SenderContext) -> bool:
        if not cfg.session.enabled or self._session_store is None:
            return False
        if sender_ctx.is_private:
            return cfg.session.auto_attach_private
        return cfg.session.auto_attach_group

    def _validate_webhook_url(self, route: RouteConfig) -> bool:
        return bool(
            route.webhook_url and route.webhook_url.startswith(("http://", "https://"))
        )

    async def _reply_invalid_webhook(
        self,
        event: AstrMessageEvent,
        route: RouteConfig,
    ) -> None:
        self._log.error(
            "[%s] Route '%s' has missing or invalid webhook_url.",
            PLUGIN_NAME,
            route.name,
        )
        await self._send_plain(
            event,
            f"路由（{route.name}）尚未配置有效的 Webhook 地址，请联系管理员检查。",
        )

    async def _handle_event(
        self,
        event: AstrMessageEvent,
        *,
        allow_bare_orca: bool,
    ) -> None:
        if event.get_extra(_HANDLED_EXTRA_KEY, False):
            return

        cfg = self._current_config()
        raw_msg = event.get_message_str() or ""
        consumed_prefix = str(event.get_extra("_consumed_wake_prefix", "") or "")
        parsed = parse_command(
            raw_msg,
            cfg,
            consumed_wake_prefix=consumed_prefix,
            allow_bare_orca=allow_bare_orca,
            has_at_component=has_at_component(event),
        )

        sender_ctx = extract_sender_context(event)

        if parsed is None:
            await self._handle_sticky_session_message(
                event,
                cfg,
                sender_ctx,
                raw_msg,
                allow_bare_orca=allow_bare_orca,
            )
            return

        event.set_extra(_HANDLED_EXTRA_KEY, True)
        event.stop_event()

        if self._is_duplicate_message_id(sender_ctx.umo, extract_message_id(event)):
            return

        if parsed.kind == "help":
            await self._send_plain(event, format_help_reply())
            return

        if parsed.kind == "whoami":
            auth = check_global_access(cfg, sender_ctx)
            await self._send_plain(event, format_whoami_reply(sender_ctx, auth))
            return

        if parsed.kind == "bots":
            auth = check_global_access(cfg, sender_ctx)
            if not auth.allowed:
                self._log_denied(sender_ctx, "bots", auth.reason)
                await self._maybe_send_reject(event, cfg)
                return
            await self._send_plain(event, format_bots_reply(cfg))
            return

        if parsed.kind == "targets":
            auth = check_global_access(cfg, sender_ctx)
            if not auth.allowed:
                self._log_denied(sender_ctx, "targets", auth.reason)
                await self._maybe_send_reject(event, cfg)
                return
            await self._send_plain(event, format_targets_reply(cfg))
            return

        if parsed.kind == "status":
            auth = check_global_access(cfg, sender_ctx)
            if not auth.allowed:
                self._log_denied(sender_ctx, "status", auth.reason)
                await self._maybe_send_reject(event, cfg)
                return
            active = (
                self._session_store.get_active_session(
                    sender_ctx.umo,
                    sender_ctx.sender_id,
                )
                if self._session_store is not None
                else None
            )
            conv = None
            pending_count = 0
            if active is not None and self._session_store is not None:
                conv = self._session_store.get_conversation(
                    sender_ctx.umo,
                    sender_ctx.sender_id,
                    active.route,
                )
                batch = self._pending_batches.get(
                    (sender_ctx.umo, sender_ctx.sender_id, active.route)
                )
                if batch is not None:
                    pending_count = len(batch.items)
            await self._send_plain(
                event,
                format_status_reply(
                    active,
                    conv,
                    now=time.time(),
                    pending_count=pending_count,
                ),
            )
            return

        if parsed.kind == "exit":
            auth = check_global_access(cfg, sender_ctx)
            if not auth.allowed:
                self._log_denied(sender_ctx, "exit", auth.reason)
                await self._maybe_send_reject(event, cfg)
                return
            await self._flush_pending_batches(sender_ctx.umo, sender_ctx.sender_id)
            cleared = (
                self._session_store.clear_active_session(
                    sender_ctx.umo,
                    sender_ctx.sender_id,
                )
                if self._session_store is not None
                else 0
            )
            if cleared > 0:
                await self._send_plain(event, "已退出 Orca 连续对话。")
            else:
                await self._send_plain(event, "当前未进入 Orca 连续对话。")
            return

        if parsed.kind == "unknown_route":
            auth = check_global_access(cfg, sender_ctx)
            if not auth.allowed:
                self._log_denied(sender_ctx, "orca", auth.reason)
                await self._maybe_send_reject(event, cfg)
                return
            await self._send_plain(
                event,
                f"未找到匹配的路由（{parsed.requested_target}）。请发送 /orca bots 查看可用路由。",
            )
            return

        if parsed.kind == "no_default_route":
            auth = check_global_access(cfg, sender_ctx)
            if not auth.allowed:
                self._log_denied(sender_ctx, "orca", auth.reason)
                await self._maybe_send_reject(event, cfg)
                return
            if not cfg.enabled_routes():
                await self._send_plain(
                    event,
                    "当前尚未配置任何已启用的 Orca 路由，请先在 AstrBot WebUI 中添加。",
                )
            else:
                await self._send_plain(
                    event,
                    f"未找到匹配的路由（{parsed.requested_target}），且未设置默认路由。"
                    "请发送 /orca bots 查看可用路由。",
                )
            return

        if parsed.kind == "attach_session":
            await self._handle_attach_command(event, cfg, sender_ctx, parsed)
            return

        if parsed.kind == "new_session":
            await self._handle_new_session_command(event, cfg, sender_ctx, parsed)
            return

        route = parsed.route
        if route is None:
            return

        auth = check_route_access(cfg, route, sender_ctx)
        if not auth.allowed:
            self._log_denied(sender_ctx, route.name, auth.reason)
            await self._maybe_send_reject(event, cfg)
            return

        if not self._validate_webhook_url(route):
            await self._reply_invalid_webhook(event, route)
            return

        quote_text, attachments = extract_quote_and_attachments(event)
        if not parsed.text and not quote_text and not attachments:
            if cfg.session.enabled and self._session_store is not None:
                self._session_store.set_active_session(
                    umo=sender_ctx.umo,
                    sender_id=sender_ctx.sender_id,
                    route=route.name,
                    platform_name=sender_ctx.platform_name,
                    platform_id=sender_ctx.platform_id,
                    idle_timeout_minutes=cfg.session.idle_timeout_minutes,
                )
                await self._send_plain(
                    event,
                    format_session_attached_reply(
                        route.name,
                        idle_timeout_minutes=cfg.session.idle_timeout_minutes,
                        group_require_at=cfg.session.group_require_at,
                        is_private=sender_ctx.is_private,
                    ),
                )
            else:
                await self._send_plain(
                    event,
                    "请在指令后输入要转发给 Orca 的内容（或引用/附带消息）。",
                )
            return

        if self._should_auto_attach(cfg, sender_ctx) and self._session_store is not None:
            self._session_store.set_active_session(
                umo=sender_ctx.umo,
                sender_id=sender_ctx.sender_id,
                route=route.name,
                platform_name=sender_ctx.platform_name,
                platform_id=sender_ctx.platform_id,
                idle_timeout_minutes=cfg.session.idle_timeout_minutes,
            )

        await self._enqueue_or_dispatch(
            _PendingItem(
                event=event,
                command=parsed.command,
                text=parsed.text,
                raw_text=parsed.raw_text,
                quote_text=quote_text,
                attachments=attachments,
                sender_ctx=sender_ctx,
                route=route,
                trigger_mode="command",
            ),
            cfg,
        )

    async def _handle_sticky_session_message(
        self,
        event: AstrMessageEvent,
        cfg: BridgeConfig,
        sender_ctx: SenderContext,
        raw_msg: str,
        *,
        allow_bare_orca: bool,
    ) -> None:
        if allow_bare_orca or not cfg.session.enabled or self._session_store is None:
            return

        active = self._session_store.get_active_session(
            sender_ctx.umo,
            sender_ctx.sender_id,
        )
        if active is None:
            return

        if cfg.session.pass_through_slash_commands and is_other_slash_command(raw_msg):
            return

        route = cfg.find_route(active.route)
        if route is None:
            self._session_store.clear_active_session(
                sender_ctx.umo,
                sender_ctx.sender_id,
            )
            return

        auth = check_route_access(cfg, route, sender_ctx)
        if not auth.allowed:
            self._session_store.clear_active_session(
                sender_ctx.umo,
                sender_ctx.sender_id,
            )
            self._log_denied(sender_ctx, route.name, auth.reason)
            return

        if (
            not sender_ctx.is_private
            and cfg.session.group_require_at
            and not is_bot_mentioned(event, raw_msg)
        ):
            return

        working_text = raw_msg.strip()
        if not sender_ctx.is_private or has_at_component(event):
            working_text = strip_leading_mentions(working_text, force_strip=True).strip()

        quote_text, attachments = extract_quote_and_attachments(event)
        if not working_text and not quote_text and not attachments:
            return

        event.set_extra(_HANDLED_EXTRA_KEY, True)
        event.stop_event()

        if self._is_duplicate_message_id(sender_ctx.umo, extract_message_id(event)):
            return

        if not self._validate_webhook_url(route):
            await self._reply_invalid_webhook(event, route)
            return

        self._session_store.touch_active_session(
            sender_ctx.umo,
            sender_ctx.sender_id,
            idle_timeout_minutes=cfg.session.idle_timeout_minutes,
        )

        await self._enqueue_or_dispatch(
            _PendingItem(
                event=event,
                command=route.name,
                text=working_text,
                raw_text=raw_msg,
                quote_text=quote_text,
                attachments=attachments,
                sender_ctx=sender_ctx,
                route=route,
                trigger_mode="session",
            ),
            cfg,
        )

    async def _handle_attach_command(
        self,
        event: AstrMessageEvent,
        cfg: BridgeConfig,
        sender_ctx: SenderContext,
        parsed: Any,
    ) -> None:
        route = parsed.route or (
            cfg.resolve_default_route() if not parsed.requested_target else None
        )
        if route is None:
            auth = check_global_access(cfg, sender_ctx)
            if not auth.allowed:
                self._log_denied(sender_ctx, "use", auth.reason)
                await self._maybe_send_reject(event, cfg)
                return
            if not cfg.enabled_routes():
                await self._send_plain(
                    event,
                    "当前尚未配置任何已启用的 Orca 路由，请先在 AstrBot WebUI 中添加。",
                )
            else:
                await self._send_plain(
                    event,
                    "请指定要进入的路由名，例如 /orca use <路由名>。发送 /orca bots 查看可用路由。",
                )
            return

        auth = check_route_access(cfg, route, sender_ctx)
        if not auth.allowed:
            self._log_denied(sender_ctx, route.name, auth.reason)
            await self._maybe_send_reject(event, cfg)
            return

        if not self._validate_webhook_url(route):
            await self._reply_invalid_webhook(event, route)
            return

        if not cfg.session.enabled or self._session_store is None:
            await self._send_plain(
                event,
                "当前未启用连续对话会话模式（可在 AstrBot WebUI 开启 session.enabled）。",
            )
            return

        self._session_store.set_active_session(
            umo=sender_ctx.umo,
            sender_id=sender_ctx.sender_id,
            route=route.name,
            platform_name=sender_ctx.platform_name,
            platform_id=sender_ctx.platform_id,
            idle_timeout_minutes=cfg.session.idle_timeout_minutes,
        )

        quote_text, attachments = extract_quote_and_attachments(event)
        if parsed.text or quote_text or attachments:
            await self._enqueue_or_dispatch(
                _PendingItem(
                    event=event,
                    command=parsed.command,
                    text=parsed.text,
                    raw_text=parsed.raw_text,
                    quote_text=quote_text,
                    attachments=attachments,
                    sender_ctx=sender_ctx,
                    route=route,
                    trigger_mode="command",
                ),
                cfg,
            )
            return

        await self._send_plain(
            event,
            format_session_attached_reply(
                route.name,
                idle_timeout_minutes=cfg.session.idle_timeout_minutes,
                group_require_at=cfg.session.group_require_at,
                is_private=sender_ctx.is_private,
            ),
        )

    async def _handle_new_session_command(
        self,
        event: AstrMessageEvent,
        cfg: BridgeConfig,
        sender_ctx: SenderContext,
        parsed: Any,
    ) -> None:
        active = (
            self._session_store.get_active_session(
                sender_ctx.umo,
                sender_ctx.sender_id,
            )
            if self._session_store is not None
            else None
        )
        route = parsed.route
        if route is None and active is not None:
            route = cfg.find_route(active.route)
        if route is None:
            route = cfg.resolve_default_route()

        if route is None:
            auth = check_global_access(cfg, sender_ctx)
            if not auth.allowed:
                self._log_denied(sender_ctx, "new", auth.reason)
                await self._maybe_send_reject(event, cfg)
                return
            await self._send_plain(
                event,
                "当前未进入连续对话且未设置默认路由，请指定路由名：/orca new <路由名>。",
            )
            return

        auth = check_route_access(cfg, route, sender_ctx)
        if not auth.allowed:
            self._log_denied(sender_ctx, route.name, auth.reason)
            await self._maybe_send_reject(event, cfg)
            return

        await self._flush_pending_batches(
            sender_ctx.umo,
            sender_ctx.sender_id,
            route.name,
        )

        new_conv_id = ""
        if self._session_store is not None:
            new_state = self._session_store.reset_conversation(
                umo=sender_ctx.umo,
                sender_id=sender_ctx.sender_id,
                route=route.name,
            )
            new_conv_id = new_state.conversation_id
            if cfg.session.enabled and (
                parsed.route is not None
                or active is not None
                or self._should_auto_attach(cfg, sender_ctx)
            ):
                self._session_store.set_active_session(
                    umo=sender_ctx.umo,
                    sender_id=sender_ctx.sender_id,
                    route=route.name,
                    platform_name=sender_ctx.platform_name,
                    platform_id=sender_ctx.platform_id,
                    idle_timeout_minutes=cfg.session.idle_timeout_minutes,
                )

        quote_text, attachments = extract_quote_and_attachments(event)
        if parsed.text or quote_text or attachments:
            if not self._validate_webhook_url(route):
                await self._reply_invalid_webhook(event, route)
                return
            await self._enqueue_or_dispatch(
                _PendingItem(
                    event=event,
                    command=parsed.command,
                    text=parsed.text,
                    raw_text=parsed.raw_text,
                    quote_text=quote_text,
                    attachments=attachments,
                    sender_ctx=sender_ctx,
                    route=route,
                    trigger_mode="command",
                ),
                cfg,
            )
            return

        await self._send_plain(
            event,
            f"已为路由（{route.name}）开启新对话（会话 ID: {new_conv_id}）。",
        )

    async def _enqueue_or_dispatch(
        self,
        item: _PendingItem,
        cfg: BridgeConfig,
    ) -> None:
        key = (item.sender_ctx.umo, item.sender_ctx.sender_id, item.route.name)
        delay = cfg.session.coalesce_seconds
        if delay <= 0.0:
            if key in self._pending_batches:
                await self._flush_pending_batches(
                    item.sender_ctx.umo,
                    item.sender_ctx.sender_id,
                    item.route.name,
                )
            await self._dispatch_batch([item])
            return

        batch = self._pending_batches.get(key)
        if batch is None:
            batch = _PendingBatch()
            self._pending_batches[key] = batch
        batch.items.append(item)

        if batch.timer_task is not None and not batch.timer_task.done():
            batch.timer_task.cancel()
        batch.timer_task = asyncio.create_task(self._coalesce_timer(key, delay))

    async def _coalesce_timer(
        self,
        key: tuple[str, str, str],
        delay: float,
    ) -> None:
        await asyncio.sleep(delay)
        batch = self._pending_batches.pop(key, None)
        if batch is not None and batch.items:
            await self._dispatch_batch(batch.items)

    async def _flush_pending_batches(
        self,
        umo: str,
        sender_id: str,
        route_name: str | None = None,
    ) -> None:
        matching_keys = [
            key
            for key in list(self._pending_batches)
            if key[0] == umo
            and key[1] == sender_id
            and (route_name is None or key[2] == route_name)
        ]
        for key in matching_keys:
            batch = self._pending_batches.pop(key, None)
            if batch is None:
                continue
            if batch.timer_task is not None and not batch.timer_task.done():
                batch.timer_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await batch.timer_task
            if batch.items:
                await self._dispatch_batch(batch.items)

    async def _dispatch_batch(self, items: list[_PendingItem]) -> None:
        last = items[-1]
        sender_ctx = last.sender_ctx
        route = last.route
        key = (sender_ctx.umo, sender_ctx.sender_id, route.name)

        merged_text = "\n".join(item.text for item in items if item.text)
        merged_raw_text = "\n".join(item.raw_text for item in items if item.raw_text)
        merged_quote_text = "\n".join(
            item.quote_text for item in items if item.quote_text
        )
        merged_attachments = [
            attachment for item in items for attachment in item.attachments
        ]
        merged_count = len(items)

        async with self._get_conv_lock(key):
            cfg = self._current_config()
            request_id = str(uuid.uuid4())
            if self._session_store is not None:
                conv_state, previous_request_id, is_new = self._session_store.begin_turn(
                    umo=sender_ctx.umo,
                    sender_id=sender_ctx.sender_id,
                    route=route.name,
                    request_id=request_id,
                )
                conversation_id = conv_state.conversation_id
                turn = conv_state.turn_count
                # Record before POST so fast callbacks immediately pass /reply checks.
                self._session_store.record(
                    reply_id=request_id,
                    umo=sender_ctx.umo,
                    route=route.name,
                    sender_id=sender_ctx.sender_id,
                    platform_name=sender_ctx.platform_name,
                    platform_id=sender_ctx.platform_id,
                    ttl_hours=cfg.reply_server.session_ttl_hours,
                    conversation_id=conversation_id,
                )
            else:
                conversation_id = request_id
                turn = 1
                previous_request_id = ""
                is_new = True

            payload = build_webhook_payload(
                request_id=request_id,
                route=route.name,
                command=last.command,
                text=merged_text,
                raw_text=merged_raw_text,
                quote_text=merged_quote_text,
                attachments=merged_attachments,
                sender_ctx=sender_ctx,
                reply_config=cfg.reply_server,
                conversation_id=conversation_id,
                turn=turn,
                is_new_conversation=is_new,
                previous_request_id=previous_request_id,
                trigger_mode=last.trigger_mode,
                merged_messages=merged_count,
            )

            result = await self._webhook_client.post(
                route.webhook_url,
                payload,
                timeout_seconds=route.timeout_seconds,
            )
            if result.ok:
                self._log.info(
                    "[%s] Forwarded request_id=%s route=%s turn=%d merged=%d "
                    "platform=%s status=%s",
                    PLUGIN_NAME,
                    request_id,
                    route.name,
                    turn,
                    merged_count,
                    sender_ctx.platform_name,
                    result.status,
                )
                if route.ack_message and (
                    self._session_store is None
                    or self._session_store.should_send_ack(
                        sender_ctx.umo,
                        sender_ctx.sender_id,
                        route.name,
                        cooldown_seconds=cfg.session.ack_cooldown_seconds,
                    )
                ):
                    await self._send_plain(
                        last.event,
                        _format_ack_message(
                            route.ack_message,
                            route_name=route.name,
                            turn=turn,
                            conversation_id=conversation_id,
                        ),
                    )
                    if self._session_store is not None:
                        self._session_store.mark_ack_sent(
                            sender_ctx.umo,
                            sender_ctx.sender_id,
                            route.name,
                        )
                return

            safe_error = redact_secrets(
                result.error,
                (route.webhook_url, self._auth_token),
            )
            self._log.error(
                "[%s] Failed forwarding request_id=%s route=%s platform=%s error=%s",
                PLUGIN_NAME,
                request_id,
                route.name,
                sender_ctx.platform_name,
                safe_error,
            )
            await self._send_plain(
                last.event,
                f"转发给 Orca（{route.name}）失败：{safe_error}",
            )

    def _log_denied(
        self,
        ctx: SenderContext,
        target: str,
        reason: str,
    ) -> None:
        if reason == "empty_whitelist":
            self._log.warning(
                "[%s] Denied target=%s reason=empty_whitelist "
                "(platform=%s sender_id=%s). 请在 AstrBot WebUI 中配置 allowed_users。",
                PLUGIN_NAME,
                target,
                ctx.platform_name,
                ctx.sender_id,
            )
        else:
            self._log.info(
                "[%s] Denied target=%s reason=%s platform=%s sender_id=%s",
                PLUGIN_NAME,
                target,
                reason,
                ctx.platform_name,
                ctx.sender_id,
            )
