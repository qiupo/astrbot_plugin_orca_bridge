"""Tests for SQLite persistence, legacy migration, sticky sessions, and conversations."""

from __future__ import annotations

import sqlite3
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
        conversation_id="conv-1",
    )
    assert rec.expires_at == 1_000_000.0 + 7200.0
    assert rec.conversation_id == "conv-1"
    assert store.has_recent_umo("wechat_native:FriendMessage:u1") is True
    assert store.has_recent_umo("wechat_native:FriendMessage:u2") is False
    store.close()

    # Reopen simulates container restart.
    reopened = SessionStore(db_path, clock=lambda: now[0])
    loaded = reopened.get_by_reply_id("req-1")
    assert loaded is not None
    assert loaded.umo == "wechat_native:FriendMessage:u1"
    assert loaded.route == "review"
    assert loaded.conversation_id == "conv-1"

    # Advance past TTL -> expired.
    now[0] += 7201.0
    assert reopened.get_by_reply_id("req-1") is None
    assert reopened.has_recent_umo("wechat_native:FriendMessage:u1") is False
    assert reopened.purge_expired() == 1
    assert reopened.purge_expired() == 0
    reopened.close()


def test_legacy_db_migrates_conversation_id_column(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE reply_sessions (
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
    conn.execute(
        """
        INSERT INTO reply_sessions VALUES (
            'old-req', 'wx:FriendMessage:u1', 'review', 'u1',
            'wechat_native', 'wx', 100.0, 999999.0
        )
        """
    )
    conn.commit()
    conn.close()

    store = SessionStore(db_path, clock=lambda: 200.0)
    old_rec = store.get_by_reply_id("old-req")
    assert old_rec is not None
    assert old_rec.conversation_id == ""

    store.record(
        reply_id="new-req",
        umo="wx:FriendMessage:u1",
        route="review",
        sender_id="u1",
        platform_name="wechat_native",
        platform_id="wx",
        ttl_hours=1,
        conversation_id="conv-new",
    )
    new_rec = store.get_by_reply_id("new-req")
    assert new_rec is not None
    assert new_rec.conversation_id == "conv-new"
    store.close()


def test_active_session_lifecycle_touch_expiry_and_never_expire(tmp_path: Path) -> None:
    now = [1000.0]
    db_path = tmp_path / "active.db"
    store = SessionStore(db_path, clock=lambda: now[0])

    s1 = store.set_active_session(
        umo="wx:FriendMessage:u1",
        sender_id="u1",
        route="review",
        platform_name="wechat_native",
        platform_id="wx",
        idle_timeout_minutes=10,
    )
    assert s1.created_at == 1000.0
    assert s1.expires_at == 1600.0

    # Updating same route preserves created_at and slides expires_at.
    now[0] = 1200.0
    s2 = store.set_active_session(
        umo="wx:FriendMessage:u1",
        sender_id="u1",
        route="review",
        platform_name="wechat_native",
        platform_id="wx",
        idle_timeout_minutes=10,
    )
    assert s2.created_at == 1000.0
    assert s2.expires_at == 1800.0

    # Switching route resets created_at.
    now[0] = 1300.0
    s3 = store.set_active_session(
        umo="wx:FriendMessage:u1",
        sender_id="u1",
        route="ops",
        platform_name="wechat_native",
        platform_id="wx",
        idle_timeout_minutes=10,
    )
    assert s3.created_at == 1300.0
    assert s3.route == "ops"
    assert s3.expires_at == 1900.0

    # Touch slides expiry forward.
    now[0] = 1500.0
    assert store.touch_active_session(
        "wx:FriendMessage:u1",
        "u1",
        idle_timeout_minutes=10,
    ) is True
    assert store.get_active_session("wx:FriendMessage:u1", "u1").expires_at == 2100.0

    # Persists across reopen.
    store.close()
    reopened = SessionStore(db_path, clock=lambda: now[0])
    assert reopened.has_active_session_for_umo("wx:FriendMessage:u1", "u1") is True

    # idle_timeout_minutes=0 never expires.
    s_never = reopened.set_active_session(
        umo="wx:FriendMessage:u2",
        sender_id="u2",
        route="ops",
        platform_name="wechat_native",
        platform_id="wx",
        idle_timeout_minutes=0,
    )
    assert s_never.expires_at == 0.0

    # Advance past u1 expiry: u1 expires and is purged, u2 remains.
    now[0] = 5000.0
    assert reopened.get_active_session("wx:FriendMessage:u1", "u1") is None
    assert reopened.get_active_session("wx:FriendMessage:u2", "u2") is not None

    # Create another expired session and verify purge_expired cleans it up.
    reopened.set_active_session(
        umo="wx:FriendMessage:u3",
        sender_id="u3",
        route="ops",
        platform_name="wechat_native",
        platform_id="wx",
        idle_timeout_minutes=1,
    )
    now[0] = 5100.0
    assert reopened.purge_expired() == 1
    assert reopened.clear_active_session("wx:FriendMessage:u2", "u2") == 1
    assert reopened.clear_active_session("wx:FriendMessage:u2", "u2") == 0
    reopened.close()


def test_conversation_turns_reset_and_ack_cooldown(tmp_path: Path) -> None:
    now = [100.0]
    store = SessionStore(tmp_path / "conv.db", clock=lambda: now[0])

    # Turn 1 starts a new conversation.
    c1, prev1, is_new1 = store.begin_turn(
        umo="wx:FriendMessage:u1",
        sender_id="u1",
        route="review",
        request_id="req-1",
    )
    assert is_new1 is True
    assert prev1 == ""
    assert c1.turn_count == 1
    assert store.should_send_ack("wx:FriendMessage:u1", "u1", "review", cooldown_seconds=15) is True
    store.mark_ack_sent("wx:FriendMessage:u1", "u1", "review")

    # Within cooldown -> suppress ack.
    now[0] = 105.0
    assert store.should_send_ack("wx:FriendMessage:u1", "u1", "review", cooldown_seconds=15) is False
    # Cooldown 0 always sends ack.
    assert store.should_send_ack("wx:FriendMessage:u1", "u1", "review", cooldown_seconds=0) is True

    # Turn 2 continues the same conversation.
    c2, prev2, is_new2 = store.begin_turn(
        umo="wx:FriendMessage:u1",
        sender_id="u1",
        route="review",
        request_id="req-2",
    )
    assert is_new2 is False
    assert prev2 == "req-1"
    assert c2.conversation_id == c1.conversation_id
    assert c2.turn_count == 2

    # Receiving a reply resets cooldown immediately.
    now[0] = 106.0
    store.mark_reply_received(umo="wx:FriendMessage:u1", sender_id="u1", route="review")
    assert store.should_send_ack("wx:FriendMessage:u1", "u1", "review", cooldown_seconds=15) is True

    # Mark ack again, then verify cooldown elapses after 15s.
    store.mark_ack_sent("wx:FriendMessage:u1", "u1", "review")
    now[0] = 120.0
    assert store.should_send_ack("wx:FriendMessage:u1", "u1", "review", cooldown_seconds=15) is False
    now[0] = 121.0
    assert store.should_send_ack("wx:FriendMessage:u1", "u1", "review", cooldown_seconds=15) is True

    # Explicit reset sets turn_count=0; next begin_turn reuses that new conversation_id.
    reset_state = store.reset_conversation(
        umo="wx:FriendMessage:u1",
        sender_id="u1",
        route="review",
    )
    assert reset_state.conversation_id != c1.conversation_id
    assert reset_state.turn_count == 0
    c3, prev3, is_new3 = store.begin_turn(
        umo="wx:FriendMessage:u1",
        sender_id="u1",
        route="review",
        request_id="req-3",
    )
    assert is_new3 is True
    assert prev3 == ""
    assert c3.conversation_id == reset_state.conversation_id
    assert c3.turn_count == 1

    # force_new mints a brand-new conversation_id immediately.
    c4, prev4, is_new4 = store.begin_turn(
        umo="wx:FriendMessage:u1",
        sender_id="u1",
        route="review",
        request_id="req-4",
        force_new=True,
    )
    assert is_new4 is True
    assert prev4 == ""
    assert c4.conversation_id != c3.conversation_id
    assert c4.turn_count == 1
    store.close()
