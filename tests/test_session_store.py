"""Tests for SQLite-backed session persistence and TTL expiry."""

from __future__ import annotations

from pathlib import Path

from orca_bridge.session_store import SessionStore


def test_session_store_persists_across_reopen_and_expires(tmp_path: Path) -> None:
    now = [1_000_000.0]
    db_path = tmp_path / "sessions.db"

    store = SessionStore(db_path, clock=lambda: now[0])
    rec = store.record(
        reply_id="req-1",
        umo="wechat_native:FriendMessage:u1",
        route="review",
        sender_id="u1",
        platform_name="wechat_native",
        platform_id="wechat_native",
        ttl_hours=2,
    )
    assert rec.expires_at == 1_000_000.0 + 7200.0
    assert store.has_recent_umo("wechat_native:FriendMessage:u1") is True
    assert store.has_recent_umo("wechat_native:FriendMessage:u2") is False
    store.close()

    # Reopen simulates container restart.
    reopened = SessionStore(db_path, clock=lambda: now[0])
    loaded = reopened.get_by_reply_id("req-1")
    assert loaded is not None
    assert loaded.umo == "wechat_native:FriendMessage:u1"
    assert loaded.route == "review"

    # Advance past TTL -> expired.
    now[0] += 7201.0
    assert reopened.get_by_reply_id("req-1") is None
    assert reopened.has_recent_umo("wechat_native:FriendMessage:u1") is False
    assert reopened.purge_expired() == 1
    assert reopened.purge_expired() == 0
    reopened.close()
