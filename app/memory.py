from __future__ import annotations

import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _extract_tokens(text: str) -> list[str]:
    """Extract Latin/digit words and CJK unigrams+bigrams for lightweight keyword matching."""
    tokens: list[str] = []
    for word in re.findall(r"[a-zA-Z0-9_]{2,}", text.lower()):
        tokens.append(word)
    for seq in re.findall(r"[\u4e00-\u9fff]+", text):
        if len(seq) == 1:
            tokens.append(seq)
        else:
            for i in range(len(seq) - 1):
                tokens.append(seq[i : i + 2])
            for ch in seq:
                tokens.append(ch)
    # Deduplicate while preserving order
    seen: set[str] = set()
    unique: list[str] = []
    for tok in tokens:
        if tok not in seen:
            seen.add(tok)
            unique.append(tok)
    return unique


class MemoryStore:
    """SQLite-backed store for message deduplication, recent turns, rolling summaries, and long-term memories."""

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
                CREATE TABLE IF NOT EXISTS processed_messages (
                    msg_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    msg_id TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_conv_user_id ON conversations(user_id, id);"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS user_profiles (
                    user_id TEXT PRIMARY KEY,
                    display_name TEXT DEFAULT '',
                    summary TEXT DEFAULT '',
                    turn_count INTEGER DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS long_term_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    fact TEXT NOT NULL,
                    keywords TEXT NOT NULL,
                    importance INTEGER DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_ltm_user ON long_term_memories(user_id);"
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- Message Deduplication ----------

    def try_claim_message(self, msg_id: str, user_id: str) -> bool:
        """Atomically claim a msg_id. Returns False if msg_id was already seen."""
        if not msg_id:
            return True
        now = _now_iso()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT OR IGNORE INTO processed_messages (msg_id, user_id, status, created_at, updated_at)
                VALUES (?, ?, 'processing', ?, ?)
                """,
                (msg_id, user_id, now, now),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def mark_message_status(self, msg_id: str, status: str) -> None:
        if not msg_id:
            return
        with self._lock:
            self._conn.execute(
                "UPDATE processed_messages SET status = ?, updated_at = ? WHERE msg_id = ?",
                (status, _now_iso(), msg_id),
            )
            self._conn.commit()

    def is_message_processed(self, msg_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM processed_messages WHERE msg_id = ?",
                (msg_id,),
            ).fetchone()
            return row is not None

    # ---------- User Profiles & Rolling Summary ----------

    def ensure_user(self, user_id: str, display_name: str = "") -> None:
        now = _now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO user_profiles (user_id, display_name, summary, turn_count, updated_at)
                VALUES (?, ?, '', 0, ?)
                """,
                (user_id, display_name, now),
            )
            if display_name:
                self._conn.execute(
                    "UPDATE user_profiles SET display_name = ?, updated_at = ? WHERE user_id = ? AND display_name = ''",
                    (display_name, now, user_id),
                )
            self._conn.commit()

    def get_user_profile(self, user_id: str) -> dict[str, Any]:
        self.ensure_user(user_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT user_id, display_name, summary, turn_count, updated_at FROM user_profiles WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            return dict(row) if row else {
                "user_id": user_id,
                "display_name": "",
                "summary": "",
                "turn_count": 0,
                "updated_at": _now_iso(),
            }

    def list_users(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT p.user_id, p.display_name, p.summary, p.turn_count, p.updated_at,
                       (SELECT COUNT(*) FROM long_term_memories m WHERE m.user_id = p.user_id) AS memory_count
                FROM user_profiles p
                ORDER BY p.updated_at DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def update_summary(self, user_id: str, summary: str) -> None:
        self.ensure_user(user_id)
        with self._lock:
            self._conn.execute(
                "UPDATE user_profiles SET summary = ?, updated_at = ? WHERE user_id = ?",
                (summary.strip(), _now_iso(), user_id),
            )
            self._conn.commit()

    # ---------- Recent Conversation Turns ----------

    def add_message(self, user_id: str, role: str, content: str, msg_id: str | None = None) -> None:
        self.ensure_user(user_id)
        now = _now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO conversations (user_id, role, content, msg_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, role, content, msg_id, now),
            )
            if role == "user":
                self._conn.execute(
                    "UPDATE user_profiles SET turn_count = turn_count + 1, updated_at = ? WHERE user_id = ?",
                    (now, user_id),
                )
            else:
                self._conn.execute(
                    "UPDATE user_profiles SET updated_at = ? WHERE user_id = ?",
                    (now, user_id),
                )
            self._conn.commit()

    def get_recent_messages(self, user_id: str, turns_limit: int = 6) -> list[dict[str, str]]:
        """Fetch only the last N turns (up to turns_limit * 2 messages) for this user."""
        limit = max(1, turns_limit) * 2
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT role, content, created_at
                FROM conversations
                WHERE user_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
        return [
            {"role": r["role"], "content": r["content"], "created_at": r["created_at"]}
            for r in reversed(rows)
        ]

    def get_older_messages_for_summary(self, user_id: str, keep_recent_turns: int = 6) -> list[dict[str, str]]:
        """Return messages older than the recent window for rolling summary updates."""
        keep_count = max(1, keep_recent_turns) * 2
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT role, content
                FROM conversations
                WHERE user_id = ?
                ORDER BY id ASC
                """,
                (user_id,),
            ).fetchall()
        if len(rows) <= keep_count:
            return []
        older = rows[:-keep_count]
        return [{"role": r["role"], "content": r["content"]} for r in older[-10:]]

    # ---------- Long-Term Memory (Keyword Retrieval) ----------

    def add_long_term_memory(
        self,
        user_id: str,
        fact: str,
        keywords: str = "",
        importance: int = 1,
    ) -> bool:
        """Store a long-term memory fact if not already recorded for this user."""
        fact_clean = fact.strip()
        if not fact_clean:
            return False
        kw_clean = keywords.strip() or " ".join(_extract_tokens(fact_clean)[:12])
        now = _now_iso()
        with self._lock:
            existing = self._conn.execute(
                "SELECT id FROM long_term_memories WHERE user_id = ? AND fact = ?",
                (user_id, fact_clean),
            ).fetchone()
            if existing:
                self._conn.execute(
                    "UPDATE long_term_memories SET updated_at = ?, importance = MAX(importance, ?) WHERE id = ?",
                    (now, importance, existing["id"]),
                )
                self._conn.commit()
                return False

            self._conn.execute(
                """
                INSERT INTO long_term_memories (user_id, fact, keywords, importance, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (user_id, fact_clean, kw_clean, importance, now, now),
            )
            self._conn.commit()
            return True

    def list_long_term_memories(self, user_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, fact, keywords, importance, created_at, updated_at
                FROM long_term_memories
                WHERE user_id = ?
                ORDER BY importance DESC, id DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def search_memories(self, user_id: str, query: str, top_k: int = 4) -> list[dict[str, Any]]:
        """Retrieve only the most relevant long-term memories by keyword overlap + importance."""
        memories = self.list_long_term_memories(user_id, limit=200)
        if not memories:
            return []

        query_tokens = set(_extract_tokens(query))
        scored: list[tuple[float, dict[str, Any]]] = []

        for mem in memories:
            haystack = f"{mem['fact']} {mem['keywords']}".lower()
            mem_tokens = set(_extract_tokens(haystack))
            overlap = len(query_tokens & mem_tokens)
            substring_bonus = sum(1 for tok in query_tokens if len(tok) >= 2 and tok in haystack)
            score = overlap * 2.0 + substring_bonus * 1.5 + mem["importance"] * 0.25
            if overlap > 0 or substring_bonus > 0:
                scored.append((score, mem))

        if not scored:
            # Fallback: return at most 1-2 highest-importance profile facts if nothing matched
            return memories[: min(2, top_k)]

        scored.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in scored[:top_k]]

    def extract_memories_from_turn(self, user_id: str, user_text: str) -> list[str]:
        """Lightweight heuristic extractor for preferences, identity, and explicit 'remember' requests."""
        extracted: list[str] = []
        patterns = [
            (r"(?:记住|帮我记一下|别忘了)[：:，,\s]*(.+)", 3),
            (r"我叫([^\s，,。.!！]{1,12})", 3),
            (r"我在([^\s，,。.!！]{2,15})(?:工作|上班|上学|生活|住)", 2),
            (r"我(不吃[^\s，,。.!！]{1,12}|喜欢[^\s，,。.!！]{1,16}|讨厌[^\s，,。.!！]{1,16})", 2),
            (r"我的(?:生日|职业|工作|目标)是([^\s，,。.!！]{1,20})", 2),
        ]
        for segment in re.split(r"[。！？\n]+", user_text):
            seg = segment.strip()
            if not seg:
                continue
            for pattern, importance in patterns:
                match = re.search(pattern, seg)
                if match:
                    fact = seg if len(seg) <= 60 else match.group(0)
                    if self.add_long_term_memory(user_id, fact, importance=importance):
                        extracted.append(fact)
                    break
        return extracted

    def refresh_compact_summary(self, user_id: str, keep_recent_turns: int = 6) -> str:
        """Build a compact rule-based rolling summary of older turns so SQLite stays self-contained."""
        older = self.get_older_messages_for_summary(user_id, keep_recent_turns=keep_recent_turns)
        if not older:
            return self.get_user_profile(user_id)["summary"]

        snippets: list[str] = []
        for msg in older:
            if msg["role"] == "user":
                text = msg["content"].replace("\n", " ").strip()
                snippets.append(text[:45] + ("..." if len(text) > 45 else ""))
        if snippets:
            summary_text = "早期聊过：" + "；".join(snippets[-5:])
            self.update_summary(user_id, summary_text)
            return summary_text
        return ""

    def clear_user_data(self, user_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM conversations WHERE user_id = ?", (user_id,))
            self._conn.execute("DELETE FROM long_term_memories WHERE user_id = ?", (user_id,))
            self._conn.execute("DELETE FROM user_profiles WHERE user_id = ?", (user_id,))
            self._conn.commit()
