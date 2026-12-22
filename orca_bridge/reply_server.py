"""Embedded aiohttp reply server for Orca -> AstrBot cross-platform delivery."""

from __future__ import annotations

import asyncio
import hmac
import os
import secrets
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from aiohttp import web

from . import PLUGIN_NAME, PLUGIN_VERSION
from .config import ReplyServerConfig
from .session_store import SessionRecord, SessionStore
from .webhook import redact_secrets


class _NullLogger:
    """No-op fallback logger so core modules avoid importing stdlib logging."""

    def debug(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def info(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def warning(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def error(self, *_args: Any, **_kwargs: Any) -> None:
        return None


_DEFAULT_LOGGER = _NullLogger()


def resolve_auth_token(
    configured_token: str,
    data_dir: Path,
) -> tuple[str, Path | None]:
    """Return configured Bearer token or load/create a 0600 file in data_dir."""
    token = str(configured_token or "").strip()
    if token:
        return token, None

    target_dir = Path(data_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    token_path = target_dir / "reply_token.txt"

    if token_path.exists():
        existing = token_path.read_text(encoding="utf-8").strip()
        if existing:
            os.chmod(token_path, 0o600)
            return existing, token_path

    generated = secrets.token_hex(32)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(str(token_path), flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"{generated}\n")
    finally:
        os.chmod(token_path, 0o600)
    return generated, token_path


def _find_split_point(text: str, max_chars: int) -> int:
    window = text[:max_chars]
    min_pos = max(1, max_chars // 4)

    for sep in ("\n\n", "\n"):
        idx = window.rfind(sep)
        if idx >= min_pos:
            return idx + len(sep)

    best_sentence = -1
    for punct in ("。", "！", "？", ".", "!", "?"):
        idx = window.rfind(punct)
        best_sentence = max(best_sentence, idx)
    if best_sentence >= min_pos:
        return best_sentence + 1

    space_idx = window.rfind(" ")
    if space_idx >= min_pos:
        return space_idx + 1

    return max_chars


def split_text_chunks(text: str, max_chars: int) -> list[str]:
    """Split long text cleanly into non-empty chunks each <= max_chars."""
    limit = max(1, int(max_chars))
    remaining = str(text or "").strip()
    if not remaining:
        return []

    chunks: list[str] = []
    while len(remaining) > limit:
        split_at = _find_split_point(remaining, limit)
        head = remaining[:split_at].strip()
        tail = remaining[split_at:].strip()
        if not head:
            head = remaining[:limit]
            tail = remaining[limit:].strip()
        if head:
            chunks.append(head)
        remaining = tail

    if remaining:
        chunks.append(remaining)
    return chunks


def list_loaded_platforms(context: Any) -> list[dict[str, str]]:
    """Safely enumerate loaded AstrBot platform adapters for /health."""
    manager = getattr(context, "platform_manager", None)
    insts = getattr(manager, "platform_insts", None) or []
    result: list[dict[str, str]] = []
    for inst in insts:
        meta_fn = getattr(inst, "meta", None)
        if not callable(meta_fn):
            continue
        try:
            meta = meta_fn()
        except Exception:  # noqa: BLE001, S112
            continue
        name = str(getattr(meta, "name", "") or "").strip()
        platform_id = str(getattr(meta, "id", "") or "").strip()
        if name or platform_id:
            result.append({"name": name, "id": platform_id})
    return result


class ReplyServer:
    """Lightweight aiohttp server implementing GET /health, POST /reply, and POST /push."""

    def __init__(
        self,
        *,
        config: ReplyServerConfig,
        auth_token: str,
        session_store: SessionStore,
        send_message: Callable[[str, Any], Awaitable[bool]],
        list_platforms: Callable[[], list[dict[str, str]]],
        build_message_chain: Callable[[str, list[str]], Any],
        get_idle_timeout_minutes: Callable[[], int] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        logger: Any = None,
    ) -> None:
        self._config = config
        self._auth_token = auth_token
        self._session_store = session_store
        self._send_message = send_message
        self._list_platforms = list_platforms
        self._build_message_chain = build_message_chain
        self._get_idle_timeout_minutes = (
            get_idle_timeout_minutes if get_idle_timeout_minutes is not None else lambda: 30
        )
        self._sleep = sleep if sleep is not None else asyncio.sleep
        self._logger = logger if logger is not None else _DEFAULT_LOGGER
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._bound_port: int | None = None

    @property
    def bound_port(self) -> int | None:
        return self._bound_port

    def _create_app(self) -> web.Application:
        app = web.Application(client_max_size=2 * 1024 * 1024)
        app.router.add_get("/health", self._handle_health)
        app.router.add_post("/reply", self._handle_reply)
        app.router.add_post("/push", self._handle_push)
        return app

    async def start(self) -> None:
        if self._runner is not None:
            return
        app = self._create_app()
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(
            runner,
            host=self._config.host,
            port=self._config.port,
            reuse_address=True,
        )
        try:
            await site.start()
        except BaseException:
            await runner.cleanup()
            raise

        self._runner = runner
        self._site = site
        server = getattr(site, "_server", None)
        sockets = getattr(server, "sockets", None) or []
        if sockets:
            try:
                self._bound_port = int(sockets[0].getsockname()[1])
            except (OSError, IndexError, ValueError, TypeError):
                self._bound_port = self._config.port
        else:
            self._bound_port = self._config.port

    async def stop(self) -> None:
        runner = self._runner
        self._runner = None
        self._site = None
        self._bound_port = None
        if runner is not None:
            await runner.cleanup()

    def _verify_bearer(self, request: web.Request) -> bool:
        if not self._auth_token:
            return False
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return False
        provided = auth_header[len("Bearer ") :].strip()
        if not provided:
            return False
        return hmac.compare_digest(provided, self._auth_token)

    def _resolve_named_target(
        self,
        *,
        target: str,
        umo: str,
    ) -> tuple[str | None, str, int, str]:
        entry = self._config.find_push_target(target, include_disabled=True)
        if entry is None:
            return None, "", 404, "push target not found"
        if not entry.enabled or not entry.umo:
            return None, "", 403, "push target is disabled"
        if umo and umo != entry.umo:
            return None, "", 403, "target 与 umo 不匹配"
        return entry.umo, entry.name, 200, ""

    def _authorize_target(
        self,
        *,
        reply_id: str,
        umo: str,
    ) -> tuple[str | None, SessionRecord | None, str]:
        allowed_umos = self._config.all_allowed_push_umos()

        if reply_id:
            record = self._session_store.get_by_reply_id(reply_id)
            if record is not None:
                if umo and umo != record.umo:
                    return None, None, "reply_id 与 umo 不匹配"
                return record.umo, record, ""
            if umo and umo in allowed_umos:
                return umo, None, ""
            return None, None, "reply_id 不存在或已过期"

        if not self._config.require_recent_session:
            return umo, None, ""

        if umo in allowed_umos or self._session_store.has_recent_umo(umo):
            return umo, None, ""
        return None, None, "目标会话未获得近期授权"

    async def _parse_json_object(
        self,
        request: web.Request,
    ) -> tuple[dict[str, Any] | None, web.Response | None]:
        if not self._verify_bearer(request):
            return None, web.json_response(
                {"ok": False, "error": "unauthorized"},
                status=401,
            )

        try:
            payload = await request.json()
        except (ValueError, UnicodeDecodeError):
            return None, web.json_response(
                {"ok": False, "error": "invalid JSON body"},
                status=400,
            )

        if not isinstance(payload, dict):
            return None, web.json_response(
                {"ok": False, "error": "JSON body must be an object"},
                status=400,
            )
        return payload, None

    def _parse_content_fields(
        self,
        payload: dict[str, Any],
    ) -> tuple[str, list[str], web.Response | None]:
        raw_text = payload.get("text")
        if raw_text is None:
            text = ""
        elif isinstance(raw_text, str):
            text = raw_text.strip()
        else:
            return "", [], web.json_response(
                {"ok": False, "error": "text must be a string"},
                status=400,
            )

        raw_images = payload.get("images")
        images: list[str] = []
        if raw_images is not None:
            if not isinstance(raw_images, list):
                return "", [], web.json_response(
                    {"ok": False, "error": "images must be a list of HTTP(S) URLs"},
                    status=400,
                )
            for item in raw_images:
                if not isinstance(item, str) or not item.strip().startswith(
                    ("http://", "https://")
                ):
                    return "", [], web.json_response(
                        {"ok": False, "error": "invalid image URL"},
                        status=400,
                    )
                images.append(item.strip())

        if not text and not images:
            return "", [], web.json_response(
                {"ok": False, "error": "text or images is required"},
                status=400,
            )
        return text, images, None

    def _parse_optional_str(
        self,
        payload: dict[str, Any],
        field_name: str,
    ) -> tuple[str, web.Response | None]:
        raw = payload.get(field_name)
        if raw is None:
            return "", None
        if isinstance(raw, str):
            return raw.strip(), None
        return "", web.json_response(
            {"ok": False, "error": f"{field_name} must be a string"},
            status=400,
        )

    async def _deliver_chunks(
        self,
        target_umo: str,
        text: str,
        images: list[str],
    ) -> tuple[int, int, web.Response | None]:
        chunks = split_text_chunks(text, self._config.max_chunk_chars)
        chunks_required = len(chunks) + len(images)
        if chunks_required > self._config.max_chunks_per_request:
            return 0, chunks_required, web.json_response(
                {
                    "ok": False,
                    "error": "too_many_chunks",
                    "chunks_required": chunks_required,
                    "max_chunks_per_request": self._config.max_chunks_per_request,
                },
                status=400,
            )

        messages_to_send: list[tuple[str, list[str]]] = []
        if chunks:
            for idx, chunk in enumerate(chunks):
                chunk_images = images if idx == len(chunks) - 1 else []
                messages_to_send.append((chunk, chunk_images))
        else:
            messages_to_send.append(("", images))

        chunks_sent = 0
        delay = float(self._config.chunk_delay_seconds)
        last_idx = len(messages_to_send) - 1
        for idx, (chunk_text, chunk_images) in enumerate(messages_to_send):
            chain = self._build_message_chain(chunk_text, chunk_images)
            try:
                sent = await self._send_message(target_umo, chain)
            except ValueError as exc:
                return chunks_sent, chunks_required, web.json_response(
                    {
                        "ok": False,
                        "error": redact_secrets(str(exc), (self._auth_token,)),
                    },
                    status=400,
                )
            except Exception as exc:  # noqa: BLE001
                safe_err = redact_secrets(
                    f"{type(exc).__name__}: {exc}",
                    (self._auth_token,),
                )
                self._logger.error(
                    "Reply delivery failed for umo=%s: %s",
                    target_umo,
                    safe_err,
                )
                return chunks_sent, chunks_required, web.json_response(
                    {"ok": False, "error": "delivery failed"},
                    status=502,
                )

            if sent is False:
                return chunks_sent, chunks_required, web.json_response(
                    {"ok": False, "error": "platform for target umo not found"},
                    status=404,
                )
            chunks_sent += 1
            if idx < last_idx and delay > 0.0:
                await self._sleep(delay)

        return chunks_sent, chunks_required, None

    async def _handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "plugin": PLUGIN_NAME,
                "version": PLUGIN_VERSION,
                "reply_enabled": self._config.enabled,
                "push_targets": self._config.enabled_push_target_names(),
                "platforms": self._list_platforms(),
            }
        )

    async def _handle_push(self, request: web.Request) -> web.Response:
        payload, err_resp = await self._parse_json_object(request)
        if err_resp is not None or payload is None:
            return err_resp  # type: ignore[return-value]

        if payload.get("reply_id") is not None:
            return web.json_response(
                {"ok": False, "error": "reply_id is not allowed on /push"},
                status=400,
            )

        target, err_resp = self._parse_optional_str(payload, "target")
        if err_resp is not None:
            return err_resp
        umo, err_resp = self._parse_optional_str(payload, "umo")
        if err_resp is not None:
            return err_resp
        if not target and not umo:
            return web.json_response(
                {"ok": False, "error": "target or umo is required"},
                status=400,
            )

        text, images, err_resp = self._parse_content_fields(payload)
        if err_resp is not None:
            return err_resp

        resolved_target = ""
        if target:
            target_umo, resolved_target, status_code, error_msg = (
                self._resolve_named_target(target=target, umo=umo)
            )
            if not target_umo:
                return web.json_response(
                    {"ok": False, "error": error_msg},
                    status=status_code,
                )
        else:
            if umo not in self._config.all_allowed_push_umos():
                return web.json_response(
                    {"ok": False, "error": "目标会话未在主动推送白名单中"},
                    status=403,
                )
            target_umo = umo

        chunks_sent, parts_sent, err_resp = await self._deliver_chunks(
            target_umo,
            text,
            images,
        )
        if err_resp is not None:
            return err_resp

        return web.json_response(
            {
                "ok": True,
                "target": resolved_target,
                "umo": target_umo,
                "chunks_sent": chunks_sent,
                "parts_sent": parts_sent,
            }
        )

    async def _handle_reply(self, request: web.Request) -> web.Response:
        payload, err_resp = await self._parse_json_object(request)
        if err_resp is not None or payload is None:
            return err_resp  # type: ignore[return-value]

        reply_id, err_resp = self._parse_optional_str(payload, "reply_id")
        if err_resp is not None:
            return err_resp
        target, err_resp = self._parse_optional_str(payload, "target")
        if err_resp is not None:
            return err_resp
        umo, err_resp = self._parse_optional_str(payload, "umo")
        if err_resp is not None:
            return err_resp
        if not reply_id and not target and not umo:
            return web.json_response(
                {"ok": False, "error": "reply_id, target, or umo is required"},
                status=400,
            )

        text, images, err_resp = self._parse_content_fields(payload)
        if err_resp is not None:
            return err_resp

        raw_status = payload.get("status")
        if raw_status is None:
            status = ""
        elif isinstance(raw_status, str):
            status = raw_status.strip().lower()
        else:
            return web.json_response(
                {"ok": False, "error": "status must be a string"},
                status=400,
            )

        raw_end_session = payload.get("end_session")
        if raw_end_session is None:
            end_session = False
        elif isinstance(raw_end_session, bool):
            end_session = raw_end_session
        else:
            return web.json_response(
                {"ok": False, "error": "end_session must be a boolean"},
                status=400,
            )

        if target:
            resolved_umo, _target_name, status_code, error_msg = (
                self._resolve_named_target(target=target, umo=umo)
            )
            if not resolved_umo:
                return web.json_response(
                    {"ok": False, "error": error_msg},
                    status=status_code,
                )
            umo = resolved_umo

        target_umo, record, auth_error = self._authorize_target(
            reply_id=reply_id,
            umo=umo,
        )
        if not target_umo:
            return web.json_response(
                {"ok": False, "error": auth_error},
                status=403,
            )

        chunks_sent, _parts_sent, err_resp = await self._deliver_chunks(
            target_umo,
            text,
            images,
        )
        if err_resp is not None:
            return err_resp

        sender_id = record.sender_id if record is not None else ""
        route = record.route if record is not None else ""
        conversation_id = record.conversation_id if record is not None else ""

        if end_session:
            self._session_store.clear_active_session(target_umo, sender_id)
            session_active = False
        else:
            self._session_store.touch_active_session(
                target_umo,
                sender_id,
                idle_timeout_minutes=int(self._get_idle_timeout_minutes()),
            )
            session_active = self._session_store.has_active_session_for_umo(
                target_umo,
                sender_id,
            )

        if status != "progress":
            self._session_store.mark_reply_received(
                umo=target_umo,
                sender_id=sender_id,
                route=route,
            )

        return web.json_response(
            {
                "ok": True,
                "umo": target_umo,
                "chunks_sent": chunks_sent,
                "conversation_id": conversation_id,
                "session_active": session_active,
            }
        )
