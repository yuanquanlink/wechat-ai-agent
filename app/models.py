from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any


@dataclass
class IncomingMessage:
    msg_id: str
    user_id: str
    content: str
    chat_type: str = "private"  # "private" | "group"
    group_id: str = ""
    chat_id: str = ""
    sender_name: str = ""
    is_mentioned: bool = False
    msg_type: str = "text"
    media_url: str | None = None
    is_self: bool = False
    timestamp: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class DeliveryRecord:
    user_id: str
    msg_ids: list[str]
    merged_input: str
    reply: str
    status: str  # "delivered_mock" | "delivered_remote" | "send_failed" | "ignored"
    used_mock: bool = True
    used_tools: list[str] = field(default_factory=list)
    recalled_memories: list[str] = field(default_factory=list)
    saved_memories: list[str] = field(default_factory=list)
    attempts: int = 1
    request_id: str = ""
    gateway_message_id: str = ""


def generate_msg_id(prefix: str = "msg") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"
