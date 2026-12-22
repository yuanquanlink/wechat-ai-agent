from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx

from app.models import IncomingMessage, generate_msg_id


_MEDIA_TYPE_LABELS = {
    "image": "图片",
    "voice": "语音",
    "file": "文件",
}


@dataclass
class AdapterInboundResult:
    """Normalized inbound result produced by StandardGatewayAdapter."""

    message: IncomingMessage | None
    ignored_reason: str | None = None


class StandardGatewayAdapter:
    """Adapter translating between the standardized WeChat HTTP gateway contract and internal WeChatBridge models."""

    @staticmethod
    def is_gateway_payload(payload: dict[str, Any]) -> bool:
        return any(
            k in payload for k in ("message_id", "chat_id", "sender_id", "is_group", "is_self")
        )

    @staticmethod
    def verify_gateway_token(provided_token: str | None, expected_token: str) -> bool:
        if not expected_token:
            return True
        if not provided_token:
            return False
        return hmac.compare_digest(provided_token.strip(), expected_token.strip())

    @staticmethod
    def parse_inbound(payload: dict[str, Any]) -> AdapterInboundResult:
        """Map standardized gateway inbound JSON into IncomingMessage."""
        if bool(payload.get("is_self", False)):
            return AdapterInboundResult(message=None, ignored_reason="is_self")

        msg_id = str(payload.get("message_id") or "").strip() or generate_msg_id("gw")
        chat_id = str(payload.get("chat_id") or "").strip()
        sender_id = str(payload.get("sender_id") or chat_id or "wx_unknown").strip()
        sender_name = str(payload.get("sender_name") or "").strip()
        is_group = bool(payload.get("is_group", False))
        msg_type = str(payload.get("type") or "text").strip().lower()
        raw_content = payload.get("content")
        content = str(raw_content).strip() if raw_content is not None else ""
        media_url_raw = payload.get("media_url")
        media_url = str(media_url_raw).strip() if media_url_raw else None
        is_mentioned = bool(payload.get("mentioned", payload.get("is_mentioned", False)))

        ts_raw = payload.get("timestamp")
        timestamp: int | None = None
        if ts_raw is not None:
            try:
                timestamp = int(ts_raw)
            except (TypeError, ValueError):
                timestamp = None

        # For media types when text content is empty, keep a clear semantic placeholder
        if not content and msg_type in _MEDIA_TYPE_LABELS:
            label = _MEDIA_TYPE_LABELS[msg_type]
            if media_url:
                content = f"[收到{label}消息: {media_url}]"
            else:
                content = f"[收到{label}消息]"

        if not content:
            return AdapterInboundResult(message=None, ignored_reason="empty_content")

        msg = IncomingMessage(
            msg_id=msg_id,
            user_id=sender_id,
            content=content,
            chat_type="group" if is_group else "private",
            group_id=chat_id if is_group else "",
            chat_id=chat_id or sender_id,
            sender_name=sender_name,
            is_mentioned=is_mentioned,
            msg_type=msg_type,
            media_url=media_url,
            is_self=False,
            timestamp=timestamp,
            raw=payload,
        )
        return AdapterInboundResult(message=msg, ignored_reason=None)

    @staticmethod
    def build_outbound_payload(
        reply_text: str,
        origin_msg: IncomingMessage,
        request_id: str,
        msg_type: str = "text",
    ) -> dict[str, Any]:
        """Map internal reply + origin message into standardized gateway POST /send JSON."""
        to_chat_id = (
            origin_msg.chat_id
            or (origin_msg.group_id if origin_msg.chat_type == "group" else origin_msg.user_id)
        )
        return {
            "request_id": request_id,
            "to_chat_id": to_chat_id,
            "type": msg_type,
            "content": reply_text,
            "reply_to_message_id": origin_msg.msg_id or None,
        }

    @staticmethod
    def derive_health_url(send_url: str, explicit_health_url: str = "") -> str:
        if explicit_health_url.strip():
            return explicit_health_url.strip()
        if not send_url.strip():
            return ""
        parsed = urlparse(send_url.strip())
        path = parsed.path.rstrip("/")
        if path.endswith("/send"):
            health_path = path[: -len("/send")] + "/health"
        else:
            health_path = "/health"
        return urlunparse((parsed.scheme, parsed.netloc, health_path, "", "", ""))

    @staticmethod
    async def probe_gateway_health(health_url: str, token: str = "") -> dict[str, Any]:
        if not health_url:
            return {"ok": False, "configured": False, "detail": "WECHAT_BRIDGE_SEND_URL not configured"}
        headers: dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(health_url, headers=headers)
                data = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {"text": resp.text}
                return {
                    "ok": resp.status_code == 200 and bool(data.get("ok", True)),
                    "configured": True,
                    "status_code": resp.status_code,
                    "url": health_url,
                    "gateway": data,
                }
        except Exception as exc:
            return {"ok": False, "configured": True, "url": health_url, "error": str(exc)}
