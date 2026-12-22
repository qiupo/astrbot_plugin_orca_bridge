"""AstrBot v4.30.5 plugin entry point for astrbot_plugin_orca_bridge."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star, StarTools

from .orca_bridge import PLUGIN_NAME, PLUGIN_VERSION
from .orca_bridge.auth import check_global_access, check_route_access
from .orca_bridge.commands import (
    extract_quote_and_attachments,
    extract_sender_context,
    format_bots_reply,
    format_help_reply,
    format_whoami_reply,
    has_at_component,
    parse_command,
)
from .orca_bridge.config import BridgeConfig
from .orca_bridge.reply_server import (
    ReplyServer,
    list_loaded_platforms,
    resolve_auth_token,
)
from .orca_bridge.session_store import SessionStore
from .orca_bridge.webhook import WebhookClient, build_webhook_payload, redact_secrets

_HANDLED_EXTRA_KEY = "_orca_bridge_handled"


def _build_message_chain(text: str, images: list[str]) -> MessageChain:
    components: list[Any] = []
    if text:
        components.append(Plain(text))
    for image_url in images:
        components.append(Image.fromURL(image_url))
    return MessageChain(chain=components)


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
                    "[%s] Cleared %d expired reply session(s).",
                    PLUGIN_NAME,
                    purged,
                )

            cfg = self._current_config()
            if cfg.reply_server.enabled:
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
        """Gracefully close reply server, outbound HTTP session, and SQLite store."""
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
        """Handle prefixed /orca and custom route shortcut aliases on all platforms."""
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

    async def _handle_event(
        self,
        event: AstrMessageEvent,
        *,
        allow_bare_orca: bool,
    ) -> None:
        if event.get_extra(_HANDLED_EXTRA_KEY, False):
            return

        cfg = self._current_config()
        consumed_prefix = str(event.get_extra("_consumed_wake_prefix", "") or "")
        parsed = parse_command(
            event.get_message_str(),
            cfg,
            consumed_wake_prefix=consumed_prefix,
            allow_bare_orca=allow_bare_orca,
            has_at_component=has_at_component(event),
        )
        if parsed is None:
            return

        event.set_extra(_HANDLED_EXTRA_KEY, True)
        event.stop_event()

        sender_ctx = extract_sender_context(event)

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

        route = parsed.route
        if route is None:
            return

        auth = check_route_access(cfg, route, sender_ctx)
        if not auth.allowed:
            self._log_denied(sender_ctx, route.name, auth.reason)
            await self._maybe_send_reject(event, cfg)
            return

        if not route.webhook_url or not route.webhook_url.startswith(
            ("http://", "https://")
        ):
            self._log.error(
                "[%s] Route '%s' has missing or invalid webhook_url.",
                PLUGIN_NAME,
                route.name,
            )
            await self._send_plain(
                event,
                f"路由（{route.name}）尚未配置有效的 Webhook 地址，请联系管理员检查。",
            )
            return

        quote_text, attachments = extract_quote_and_attachments(event)
        if not parsed.text and not quote_text and not attachments:
            await self._send_plain(
                event,
                "请在指令后输入要转发给 Orca 的内容（或引用/附带消息）。",
            )
            return

        request_id = str(uuid.uuid4())
        if self._session_store is not None:
            # Record before POST so fast callbacks can immediately pass /reply checks.
            self._session_store.record(
                reply_id=request_id,
                umo=sender_ctx.umo,
                route=route.name,
                sender_id=sender_ctx.sender_id,
                platform_name=sender_ctx.platform_name,
                platform_id=sender_ctx.platform_id,
                ttl_hours=cfg.reply_server.session_ttl_hours,
            )

        payload = build_webhook_payload(
            request_id=request_id,
            route=route.name,
            command=parsed.command,
            text=parsed.text,
            raw_text=parsed.raw_text,
            quote_text=quote_text,
            attachments=attachments,
            sender_ctx=sender_ctx,
            reply_config=cfg.reply_server,
        )

        result = await self._webhook_client.post(
            route.webhook_url,
            payload,
            timeout_seconds=route.timeout_seconds,
        )
        if result.ok:
            self._log.info(
                "[%s] Forwarded request_id=%s route=%s platform=%s status=%s",
                PLUGIN_NAME,
                request_id,
                route.name,
                sender_ctx.platform_name,
                result.status,
            )
            if route.ack_message:
                await self._send_plain(
                    event,
                    route.ack_message.replace("{route}", route.name),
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
            event,
            f"转发给 Orca（{route.name}）失败：{safe_error}",
        )

    def _log_denied(
        self,
        ctx: Any,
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
