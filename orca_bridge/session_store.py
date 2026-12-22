"""SQLite persistence for reply sessions, sticky chat sessions, and conversations."""

from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SessionRecord:
    """Persisted authorization record created when an allowed request forwards."""

    reply_id: str
    umo: str
    route: str
    sender_id: str
    platform_name: str
    platform_id: str
    created_at: float
    expires_at: float
    conversation_id: str = ""


@dataclass(frozen=True)
class ActiveSession:
    """Sticky continuous chat session binding a sender in a chat to one route."""

    umo: str
    sender_id: str
    route: str
    platform_name: str
    platform_id: str
    created_at: float
    updated_at: float
    expires_at: float  # 0.0 means never expires automatically


@dataclass(frozen=True)
class ConversationState:
    """Cross-turn conversation tracking and ack cooldown state for a route."""

    umo: str
    sender_id: str
    route: str
    conversation_id: str
    turn_count: int
    last_request_id: str
    last_ack_at: float
    last_reply_at: float
    updated_at: float


class SessionStore:
    """Durable SQLite store tracking reply authorization and multi-turn state."""

    def __init__(
        self,
        db_path: Path,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db_path = Path(db_path)
        self._clock = clock
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS reply_sessions (
                    reply_id TEXT PRIMARY KEY,
                    umo TEXT NOT NULL,
                    route TEXT NOT NULL,
                    sender_id TEXT NOT NULL,
                    platform_name TEXT NOT NULL,
                    platform_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    conversation_id TEXT NOT NULL DEFAULT ''
                )
                """
            )
            columns = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(reply_sessions)").fetchall()
            }
            if "conversation_id" not in columns:
                self._conn.execute(
                    "ALTER TABLE reply_sessions "
                    "ADD COLUMN conversation_id TEXT NOT NULL DEFAULT ''"
                )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_reply_sessions_umo "
                "ON reply_sessions(umo)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_reply_sessions_expires_at "
                "ON reply_sessions(expires_at)"
            )

            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS active_sessions (
                    umo TEXT NOT NULL,
                    sender_id TEXT NOT NULL,
                    route TEXT NOT NULL,
                    platform_name TEXT NOT NULL,
                    platform_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    PRIMARY KEY (umo, sender_id)
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_active_sessions_umo "
                "ON active_sessions(umo)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_active_sessions_expires_at "
                "ON active_sessions(expires_at)"
            )

            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    umo TEXT NOT NULL,
                    sender_id TEXT NOT NULL,
                    route TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    turn_count INTEGER NOT NULL,
                    last_request_id TEXT NOT NULL,
                    last_ack_at REAL NOT NULL,
                    last_reply_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (umo, sender_id, route)
                )
                """
            )
            self._conn.commit()

    def _now(self, override: float | None = None) -> float:
        return float(self._clock() if override is None else override)

    @staticmethod
    def _compute_active_expiry(now: float, idle_timeout_minutes: int) -> float:
        minutes = max(0, int(idle_timeout_minutes))
        if minutes == 0:
            return 0.0
        return now + minutes * 60.0

    @staticmethod
    def _row_to_active_session(row: sqlite3.Row) -> ActiveSession:
        return ActiveSession(
            umo=row["umo"],
            sender_id=row["sender_id"],
            route=row["route"],
            platform_name=row["platform_name"],
            platform_id=row["platform_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            expires_at=row["expires_at"],
        )

    @staticmethod
    def _row_to_conversation(row: sqlite3.Row) -> ConversationState:
        return ConversationState(
            umo=row["umo"],
            sender_id=row["sender_id"],
            route=row["route"],
            conversation_id=row["conversation_id"],
            turn_count=int(row["turn_count"]),
            last_request_id=row["last_request_id"],
            last_ack_at=float(row["last_ack_at"]),
            last_reply_at=float(row["last_reply_at"]),
            updated_at=float(row["updated_at"]),
        )

    def record(
        self,
        *,
        reply_id: str,
        umo: str,
        route: str,
        sender_id: str,
        platform_name: str,
        platform_id: str,
        ttl_hours: int = 72,
        conversation_id: str = "",
    ) -> SessionRecord:
        now = self._now()
        expires_at = now + max(1, int(ttl_hours)) * 3600.0
        rec = SessionRecord(
            reply_id=reply_id,
            umo=umo,
            route=route,
            sender_id=sender_id,
            platform_name=platform_name,
            platform_id=platform_id,
            created_at=now,
            expires_at=expires_at,
            conversation_id=conversation_id,
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO reply_sessions (
                    reply_id, umo, route, sender_id, platform_name,
                    platform_id, created_at, expires_at, conversation_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec.reply_id,
                    rec.umo,
                    rec.route,
                    rec.sender_id,
                    rec.platform_name,
                    rec.platform_id,
                    rec.created_at,
                    rec.expires_at,
                    rec.conversation_id,
                ),
            )
            self._conn.commit()
        return rec

    def get_by_reply_id(
        self,
        reply_id: str,
        *,
        now: float | None = None,
    ) -> SessionRecord | None:
        key = str(reply_id or "").strip()
        if not key:
            return None
        current = self._now(now)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT reply_id, umo, route, sender_id, platform_name,
                       platform_id, created_at, expires_at, conversation_id
                FROM reply_sessions
                WHERE reply_id = ? AND expires_at > ?
                """,
                (key, current),
            ).fetchone()
        if row is None:
            return None
        return SessionRecord(
            reply_id=row["reply_id"],
            umo=row["umo"],
            route=row["route"],
            sender_id=row["sender_id"],
            platform_name=row["platform_name"],
            platform_id=row["platform_id"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
            conversation_id=row["conversation_id"],
        )

    def has_recent_umo(self, umo: str, *, now: float | None = None) -> bool:
        target = str(umo or "").strip()
        if not target:
            return False
        current = self._now(now)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT 1 FROM reply_sessions
                WHERE umo = ? AND expires_at > ?
                LIMIT 1
                """,
                (target, current),
            ).fetchone()
        return row is not None

    def set_active_session(
        self,
        *,
        umo: str,
        sender_id: str,
        route: str,
        platform_name: str,
        platform_id: str,
        idle_timeout_minutes: int,
        now: float | None = None,
    ) -> ActiveSession:
        current = self._now(now)
        expires_at = self._compute_active_expiry(current, idle_timeout_minutes)
        with self._lock:
            existing = self._conn.execute(
                """
                SELECT route, created_at, expires_at
                FROM active_sessions
                WHERE umo = ? AND sender_id = ?
                """,
                (umo, sender_id),
            ).fetchone()
            same_live_route = (
                existing is not None
                and existing["route"] == route
                and (
                    float(existing["expires_at"]) == 0.0
                    or float(existing["expires_at"]) > current
                )
            )
            created_at = float(existing["created_at"]) if same_live_route else current
            self._conn.execute(
                """
                INSERT OR REPLACE INTO active_sessions (
                    umo, sender_id, route, platform_name, platform_id,
                    created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    umo,
                    sender_id,
                    route,
                    platform_name,
                    platform_id,
                    created_at,
                    current,
                    expires_at,
                ),
            )
            self._conn.commit()
        return ActiveSession(
            umo=umo,
            sender_id=sender_id,
            route=route,
            platform_name=platform_name,
            platform_id=platform_id,
            created_at=created_at,
            updated_at=current,
            expires_at=expires_at,
        )

    def get_active_session(
        self,
        umo: str,
        sender_id: str,
        *,
        now: float | None = None,
    ) -> ActiveSession | None:
        current = self._now(now)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT umo, sender_id, route, platform_name, platform_id,
                       created_at, updated_at, expires_at
                FROM active_sessions
                WHERE umo = ? AND sender_id = ?
                """,
                (umo, sender_id),
            ).fetchone()
            if row is None:
                return None
            expires_at = float(row["expires_at"])
            if expires_at > 0.0 and expires_at <= current:
                self._conn.execute(
                    "DELETE FROM active_sessions WHERE umo = ? AND sender_id = ?",
                    (umo, sender_id),
                )
                self._conn.commit()
                return None
            return self._row_to_active_session(row)

    def touch_active_session(
        self,
        umo: str,
        sender_id: str = "",
        *,
        idle_timeout_minutes: int,
        now: float | None = None,
    ) -> bool:
        current = self._now(now)
        expires_at = self._compute_active_expiry(current, idle_timeout_minutes)
        with self._lock:
            if sender_id:
                cursor = self._conn.execute(
                    """
                    UPDATE active_sessions
                    SET updated_at = ?, expires_at = ?
                    WHERE umo = ? AND sender_id = ?
                      AND (expires_at = 0.0 OR expires_at > ?)
                    """,
                    (current, expires_at, umo, sender_id, current),
                )
            else:
                cursor = self._conn.execute(
                    """
                    UPDATE active_sessions
                    SET updated_at = ?, expires_at = ?
                    WHERE umo = ?
                      AND (expires_at = 0.0 OR expires_at > ?)
                    """,
                    (current, expires_at, umo, current),
                )
            self._conn.commit()
            return int(cursor.rowcount or 0) > 0

    def has_active_session_for_umo(
        self,
        umo: str,
        sender_id: str = "",
        *,
        now: float | None = None,
    ) -> bool:
        current = self._now(now)
        with self._lock:
            if sender_id:
                row = self._conn.execute(
                    """
                    SELECT 1 FROM active_sessions
                    WHERE umo = ? AND sender_id = ?
                      AND (expires_at = 0.0 OR expires_at > ?)
                    LIMIT 1
                    """,
                    (umo, sender_id, current),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT 1 FROM active_sessions
                    WHERE umo = ?
                      AND (expires_at = 0.0 OR expires_at > ?)
                    LIMIT 1
                    """,
                    (umo, current),
                ).fetchone()
        return row is not None

    def clear_active_session(self, umo: str, sender_id: str = "") -> int:
        with self._lock:
            if sender_id:
                cursor = self._conn.execute(
                    "DELETE FROM active_sessions WHERE umo = ? AND sender_id = ?",
                    (umo, sender_id),
                )
            else:
                cursor = self._conn.execute(
                    "DELETE FROM active_sessions WHERE umo = ?",
                    (umo,),
                )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def get_conversation(
        self,
        umo: str,
        sender_id: str,
        route: str,
    ) -> ConversationState | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT umo, sender_id, route, conversation_id, turn_count,
                       last_request_id, last_ack_at, last_reply_at, updated_at
                FROM conversations
                WHERE umo = ? AND sender_id = ? AND route = ?
                """,
                (umo, sender_id, route),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_conversation(row)

    def reset_conversation(
        self,
        *,
        umo: str,
        sender_id: str,
        route: str,
        new_conversation_id: str | None = None,
        now: float | None = None,
    ) -> ConversationState:
        current = self._now(now)
        conv_id = new_conversation_id or str(uuid.uuid4())
        state = ConversationState(
            umo=umo,
            sender_id=sender_id,
            route=route,
            conversation_id=conv_id,
            turn_count=0,
            last_request_id="",
            last_ack_at=0.0,
            last_reply_at=0.0,
            updated_at=current,
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO conversations (
                    umo, sender_id, route, conversation_id, turn_count,
                    last_request_id, last_ack_at, last_reply_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    state.umo,
                    state.sender_id,
                    state.route,
                    state.conversation_id,
                    state.turn_count,
                    state.last_request_id,
                    state.last_ack_at,
                    state.last_reply_at,
                    state.updated_at,
                ),
            )
            self._conn.commit()
        return state

    def begin_turn(
        self,
        *,
        umo: str,
        sender_id: str,
        route: str,
        request_id: str,
        force_new: bool = False,
        new_conversation_id: str | None = None,
        now: float | None = None,
    ) -> tuple[ConversationState, str, bool]:
        current = self._now(now)
        with self._lock:
            existing = self._conn.execute(
                """
                SELECT conversation_id, turn_count, last_request_id,
                       last_ack_at, last_reply_at
                FROM conversations
                WHERE umo = ? AND sender_id = ? AND route = ?
                """,
                (umo, sender_id, route),
            ).fetchone()

            if existing is None or force_new:
                conv_id = new_conversation_id or str(uuid.uuid4())
                turn_count = 1
                previous_request_id = ""
                is_new = True
                last_ack_at = 0.0
                last_reply_at = 0.0
            elif int(existing["turn_count"]) == 0:
                conv_id = existing["conversation_id"]
                turn_count = 1
                previous_request_id = ""
                is_new = True
                last_ack_at = 0.0
                last_reply_at = 0.0
            else:
                conv_id = existing["conversation_id"]
                turn_count = int(existing["turn_count"]) + 1
                previous_request_id = existing["last_request_id"]
                is_new = False
                last_ack_at = float(existing["last_ack_at"])
                last_reply_at = float(existing["last_reply_at"])

            self._conn.execute(
                """
                INSERT OR REPLACE INTO conversations (
                    umo, sender_id, route, conversation_id, turn_count,
                    last_request_id, last_ack_at, last_reply_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    umo,
                    sender_id,
                    route,
                    conv_id,
                    turn_count,
                    request_id,
                    last_ack_at,
                    last_reply_at,
                    current,
                ),
            )
            self._conn.commit()

        state = ConversationState(
            umo=umo,
            sender_id=sender_id,
            route=route,
            conversation_id=conv_id,
            turn_count=turn_count,
            last_request_id=request_id,
            last_ack_at=last_ack_at,
            last_reply_at=last_reply_at,
            updated_at=current,
        )
        return state, previous_request_id, is_new

    def should_send_ack(
        self,
        umo: str,
        sender_id: str,
        route: str,
        *,
        cooldown_seconds: int,
        now: float | None = None,
    ) -> bool:
        cooldown = max(0, int(cooldown_seconds))
        if cooldown == 0:
            return True
        conv = self.get_conversation(umo, sender_id, route)
        if conv is None or conv.last_ack_at <= 0.0:
            return True
        if conv.last_reply_at > conv.last_ack_at:
            return True
        return (self._now(now) - conv.last_ack_at) >= cooldown

    def mark_ack_sent(
        self,
        umo: str,
        sender_id: str,
        route: str,
        *,
        now: float | None = None,
    ) -> None:
        current = self._now(now)
        with self._lock:
            self._conn.execute(
                """
                UPDATE conversations
                SET last_ack_at = ?, updated_at = ?
                WHERE umo = ? AND sender_id = ? AND route = ?
                """,
                (current, current, umo, sender_id, route),
            )
            self._conn.commit()

    def mark_reply_received(
        self,
        *,
        umo: str,
        sender_id: str = "",
        route: str = "",
        now: float | None = None,
    ) -> None:
        current = self._now(now)
        with self._lock:
            if sender_id and route:
                self._conn.execute(
                    """
                    UPDATE conversations
                    SET last_reply_at = ?, updated_at = ?
                    WHERE umo = ? AND sender_id = ? AND route = ?
                    """,
                    (current, current, umo, sender_id, route),
                )
            elif sender_id:
                self._conn.execute(
                    """
                    UPDATE conversations
                    SET last_reply_at = ?, updated_at = ?
                    WHERE umo = ? AND sender_id = ?
                    """,
                    (current, current, umo, sender_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE conversations
                    SET last_reply_at = ?, updated_at = ?
                    WHERE umo = ?
                    """,
                    (current, current, umo),
                )
            self._conn.commit()

    def purge_expired(self, *, now: float | None = None) -> int:
        current = self._now(now)
        with self._lock:
            reply_cursor = self._conn.execute(
                "DELETE FROM reply_sessions WHERE expires_at <= ?",
                (current,),
            )
            active_cursor = self._conn.execute(
                "DELETE FROM active_sessions WHERE expires_at > 0.0 AND expires_at <= ?",
                (current,),
            )
            self._conn.commit()
            return int(reply_cursor.rowcount or 0) + int(active_cursor.rowcount or 0)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
