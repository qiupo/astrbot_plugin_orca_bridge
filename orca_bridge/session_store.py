"""SQLite persistence for authorized reply_id / UMO sessions with TTL."""

from __future__ import annotations

import sqlite3
import threading
import time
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


class SessionStore:
    """Durable SQLite store tracking recent authorized sessions across restarts."""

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
                    expires_at REAL NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_reply_sessions_umo "
                "ON reply_sessions(umo)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_reply_sessions_expires_at "
                "ON reply_sessions(expires_at)"
            )
            self._conn.commit()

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
    ) -> SessionRecord:
        now = float(self._clock())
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
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO reply_sessions (
                    reply_id, umo, route, sender_id, platform_name,
                    platform_id, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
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
        current = float(self._clock() if now is None else now)
        with self._lock:
            row = self._conn.execute(
                """
                SELECT reply_id, umo, route, sender_id, platform_name,
                       platform_id, created_at, expires_at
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
        )

    def has_recent_umo(self, umo: str, *, now: float | None = None) -> bool:
        target = str(umo or "").strip()
        if not target:
            return False
        current = float(self._clock() if now is None else now)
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

    def purge_expired(self, *, now: float | None = None) -> int:
        current = float(self._clock() if now is None else now)
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM reply_sessions WHERE expires_at <= ?",
                (current,),
            )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
