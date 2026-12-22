from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.models import IncomingMessage


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class ReliabilityStore:
    """SQLite-backed inbound pending queue and outbound idempotent request_id log (separate from memory.py)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS inbound_inbox (
                    msg_id TEXT PRIMARY KEY,
                    conv_key TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_inbox_status ON inbound_inbox(status, created_at);"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS outbound_requests (
                    request_id TEXT PRIMARY KEY,
                    dedup_key TEXT UNIQUE NOT NULL,
                    conv_key TEXT NOT NULL,
                    to_chat_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    gateway_message_id TEXT DEFAULT '',
                    attempts INTEGER DEFAULT 0,
                    error TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- Inbound Inbox (pending / done / failed) ----------

    def save_inbound_pending(self, conv_key: str, msg: IncomingMessage) -> None:
        now = _now_iso()
        payload = {
            "msg_id": msg.msg_id,
            "user_id": msg.user_id,
            "content": msg.content,
            "chat_type": msg.chat_type,
            "group_id": msg.group_id,
            "chat_id": msg.chat_id,
            "sender_name": msg.sender_name,
            "is_mentioned": msg.is_mentioned,
            "msg_type": msg.msg_type,
            "media_url": msg.media_url,
            "is_self": msg.is_self,
            "timestamp": msg.timestamp,
            "raw": msg.raw,
        }
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO inbound_inbox (msg_id, conv_key, payload_json, status, created_at, updated_at)
                VALUES (?, ?, ?, 'pending', ?, ?)
                """,
                (msg.msg_id, conv_key, json.dumps(payload, ensure_ascii=False), now, now),
            )
            self._conn.commit()

    def mark_inbound_status(self, msg_id: str, status: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE inbound_inbox SET status = ?, updated_at = ? WHERE msg_id = ?",
                (status, _now_iso(), msg_id),
            )
            self._conn.commit()

    def list_recoverable_inbound(self) -> list[tuple[str, IncomingMessage]]:
        """Return inbound messages still in pending/failed state so a restart can re-process them."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT conv_key, payload_json
                FROM inbound_inbox
                WHERE status IN ('pending', 'failed')
                ORDER BY created_at ASC
                """
            ).fetchall()
        results: list[tuple[str, IncomingMessage]] = []
        for row in rows:
            data = json.loads(row["payload_json"])
            results.append((row["conv_key"], IncomingMessage(**data)))
        return results

    # ---------- Outbound Outbox (request_id persisted BEFORE sending) ----------

    def get_or_create_outbound_request(
        self,
        dedup_key: str,
        request_id: str,
        conv_key: str,
        to_chat_id: str,
        payload_json: str,
    ) -> dict[str, Any]:
        """Persist request_id before sending; return existing record if already created/sent."""
        now = _now_iso()
        with self._lock:
            existing = self._conn.execute(
                """
                SELECT request_id, status, gateway_message_id, attempts
                FROM outbound_requests
                WHERE dedup_key = ?
                """,
                (dedup_key,),
            ).fetchone()
            if existing:
                return dict(existing)

            self._conn.execute(
                """
                INSERT INTO outbound_requests (
                    request_id, dedup_key, conv_key, to_chat_id, payload_json,
                    status, gateway_message_id, attempts, error, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 'pending', '', 0, '', ?, ?)
                """,
                (request_id, dedup_key, conv_key, to_chat_id, payload_json, now, now),
            )
            self._conn.commit()
            return {
                "request_id": request_id,
                "status": "pending",
                "gateway_message_id": "",
                "attempts": 0,
            }

    def mark_outbound_sent(
        self, request_id: str, gateway_message_id: str, attempts: int
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE outbound_requests
                SET status = 'sent', gateway_message_id = ?, attempts = ?, error = '', updated_at = ?
                WHERE request_id = ?
                """,
                (gateway_message_id, attempts, _now_iso(), request_id),
            )
            self._conn.commit()

    def mark_outbound_failed(self, request_id: str, attempts: int, error: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE outbound_requests
                SET status = 'failed', attempts = ?, error = ?, updated_at = ?
                WHERE request_id = ?
                """,
                (attempts, error[:300], _now_iso(), request_id),
            )
            self._conn.commit()

    def get_outbound_record(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM outbound_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            return dict(row) if row else None
