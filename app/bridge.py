from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from typing import Any

import httpx

from app.adapter import StandardGatewayAdapter
from app.config import Settings
from app.llm import BrainResult, LLMBrain
from app.memory import MemoryStore
from app.models import DeliveryRecord, IncomingMessage, generate_msg_id
from app.outbox import ReliabilityStore


class WeChatBridge:
    """Layer 3 & 5 bridge: signature verification, msg_id deduplication, burst-message debounce queue, and retryable outbound send."""

    def __init__(
        self,
        settings: Settings,
        memory: MemoryStore,
        brain: LLMBrain,
        logger: Any,
    ) -> None:
        self.settings = settings
        self.memory = memory
        self.brain = brain
        self.logger = logger
        self.outbox = ReliabilityStore(settings.db_path)
        self._pending_buffers: dict[str, list[IncomingMessage]] = {}
        self._pending_tasks: dict[str, asyncio.Task[None]] = {}
        self._buffer_lock = asyncio.Lock()
        self.recent_deliveries: list[DeliveryRecord] = []

    def close(self) -> None:
        self.outbox.close()

    # ---------- Signature Verification ----------

    def verify_hmac_signature(self, body_bytes: bytes, signature_header: str | None) -> bool:
        """Verify X-Webhook-Signature: sha256=<hex> (or raw hex) against WEBHOOK_SECRET."""
        if not self.settings.verify_signature:
            return True
        secret = self.settings.webhook_secret
        if not secret:
            return True
        if not signature_header:
            return False
        provided = signature_header.strip()
        if provided.startswith("sha256="):
            provided = provided[len("sha256=") :]
        expected = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected.lower(), provided.lower())

    def verify_wechat_query_signature(
        self, signature: str | None, timestamp: str | None, nonce: str | None
    ) -> bool:
        """Verify classic WeChat SHA1(sort([token, timestamp, nonce])) signature."""
        if not self.settings.verify_signature:
            return True
        secret = self.settings.webhook_secret
        if not secret:
            return True
        if not (signature and timestamp and nonce):
            return False
        parts = sorted([secret, timestamp, nonce])
        digest = hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()
        return hmac.compare_digest(digest.lower(), signature.strip().lower())

    # ---------- Group Chat Mention Filter ----------

    def should_reply(self, msg: IncomingMessage) -> bool:
        if msg.chat_type != "group":
            return True
        if msg.is_mentioned:
            return True
        lowered = msg.content.lower()
        return any(alias.lower() in lowered for alias in self.settings.bot_aliases)

    def _strip_bot_mention(self, content: str) -> str:
        cleaned = content
        for alias in self.settings.bot_aliases:
            cleaned = cleaned.replace(alias, "").strip()
        return cleaned or content.strip()

    def _conversation_key(self, msg: IncomingMessage) -> str:
        if msg.chat_type == "group" and msg.group_id:
            return f"group:{msg.group_id}:{msg.user_id}"
        return msg.user_id

    # ---------- Immediate Processing (CLI / Sync Chat) ----------

    async def process_immediate(self, msg: IncomingMessage) -> DeliveryRecord:
        """Process a single message immediately (used by CLI mock chat and direct Web UI chat)."""
        if msg.sender_name:
            self.memory.ensure_user(self._conversation_key(msg), msg.sender_name)

        if not self.memory.try_claim_message(msg.msg_id, self._conversation_key(msg)):
            self.logger.info("Duplicate msg_id skipped: %s", msg.msg_id)
            return DeliveryRecord(
                user_id=self._conversation_key(msg),
                msg_ids=[msg.msg_id],
                merged_input=msg.content,
                reply="",
                status="ignored",
            )

        if not self.should_reply(msg):
            self.memory.mark_message_status(msg.msg_id, "ignored_group")
            return DeliveryRecord(
                user_id=self._conversation_key(msg),
                msg_ids=[msg.msg_id],
                merged_input=msg.content,
                reply="",
                status="ignored",
            )

        conv_key = self._conversation_key(msg)
        clean_text = self._strip_bot_mention(msg.content) if msg.chat_type == "group" else msg.content.strip()

        try:
            brain_res = await self.brain.generate_reply(conv_key, clean_text, msg_id=msg.msg_id)
            if self.settings.natural_delay_enabled and self.settings.natural_delay_max_seconds > 0:
                delay = min(self.settings.natural_delay_max_seconds, 0.3 + len(brain_res.reply) * 0.015)
                await asyncio.sleep(delay)

            send_status, req_id, gw_msg_id = await self._deliver_outbound(
                conv_key, brain_res.reply, msg, msg_ids=[msg.msg_id]
            )
            self.memory.mark_message_status(msg.msg_id, "done")
            self.outbox.mark_inbound_status(msg.msg_id, "done")
            record = DeliveryRecord(
                user_id=conv_key,
                msg_ids=[msg.msg_id],
                merged_input=clean_text,
                reply=brain_res.reply,
                status=send_status,
                used_mock=brain_res.used_mock,
                used_tools=brain_res.used_tools,
                recalled_memories=brain_res.recalled_memories,
                saved_memories=brain_res.saved_memories,
                attempts=brain_res.attempts,
                request_id=req_id,
                gateway_message_id=gw_msg_id,
            )
            self._append_delivery(record)
            return record
        except Exception as exc:
            self.memory.mark_message_status(msg.msg_id, "failed")
            self.outbox.mark_inbound_status(msg.msg_id, "failed")
            self.logger.exception("Failed processing msg_id=%s: %s", msg.msg_id, exc)
            raise

    # ---------- Webhook Debounce Queue (Layer 3) ----------

    async def enqueue_webhook_message(
        self, msg: IncomingMessage, force_async: bool = False
    ) -> dict[str, Any]:
        """Deduplicate by msg_id, filter self/group noise, and queue into per-user debounce buffer."""
        if msg.is_self:
            self.logger.info("Self message ignored: %s", msg.msg_id)
            return {"accepted": True, "duplicate": False, "ignored": True, "reason": "is_self"}

        conv_key = self._conversation_key(msg)
        if msg.sender_name:
            self.memory.ensure_user(conv_key, msg.sender_name)

        if not self.memory.try_claim_message(msg.msg_id, conv_key):
            self.logger.info("Webhook duplicate msg_id ignored: %s (user=%s)", msg.msg_id, conv_key)
            return {"accepted": True, "duplicate": True, "ignored": True, "reason": "duplicate_msg_id"}

        if not self.should_reply(msg):
            self.memory.mark_message_status(msg.msg_id, "ignored_group")
            self.logger.info("Group message without @mention ignored: %s", msg.msg_id)
            return {"accepted": True, "duplicate": False, "ignored": True, "reason": "group_not_mentioned"}

        # Persist normalized inbound message as 'pending' so process crash can recover it on restart
        self.outbox.save_inbound_pending(conv_key, msg)

        if self.settings.debounce_seconds <= 0:
            clean_text = self._strip_bot_mention(msg.content) if msg.chat_type == "group" else msg.content.strip()
            if force_async:
                task = asyncio.create_task(self._execute_turn(conv_key, [msg], clean_text))
                self._pending_tasks[f"imm:{msg.msg_id}"] = task
                task.add_done_callback(lambda _t, k=f"imm:{msg.msg_id}": self._pending_tasks.pop(k, None))
                return {
                    "accepted": True,
                    "duplicate": False,
                    "ignored": False,
                    "queued": True,
                    "debounce_seconds": 0.0,
                }
            record = await self._execute_turn(conv_key, [msg], clean_text)
            return {
                "accepted": True,
                "duplicate": False,
                "ignored": False,
                "queued": False,
                "reply": record.reply,
                "status": record.status,
                "used_tools": record.used_tools,
            }

        async with self._buffer_lock:
            self._pending_buffers.setdefault(conv_key, []).append(msg)
            old_task = self._pending_tasks.get(conv_key)
            if old_task and not old_task.done():
                old_task.cancel()
            task = asyncio.create_task(self._debounced_flush(conv_key))
            self._pending_tasks[conv_key] = task

        self.logger.info(
            "Queued msg_id=%s for user=%s (debounce=%.2fs)",
            msg.msg_id,
            conv_key,
            self.settings.debounce_seconds,
        )
        return {
            "accepted": True,
            "duplicate": False,
            "ignored": False,
            "queued": True,
            "debounce_seconds": self.settings.debounce_seconds,
        }

    async def _debounced_flush(self, conv_key: str) -> None:
        try:
            await asyncio.sleep(self.settings.debounce_seconds)
            await self.flush_user_queue(conv_key)
        except asyncio.CancelledError:
            # Timer reset because another consecutive message arrived from the same user
            return

    async def flush_user_queue(self, conv_key: str) -> DeliveryRecord | None:
        async with self._buffer_lock:
            buffered = self._pending_buffers.pop(conv_key, [])
            self._pending_tasks.pop(conv_key, None)

        if not buffered:
            return None

        parts = [
            self._strip_bot_mention(m.content) if m.chat_type == "group" else m.content.strip()
            for m in buffered
            if m.content.strip()
        ]
        merged_text = "\n".join(parts)
        return await self._execute_turn(conv_key, buffered, merged_text)

    async def flush_all_queues(self) -> list[DeliveryRecord]:
        async with self._buffer_lock:
            keys = list(self._pending_buffers.keys())
            for t in self._pending_tasks.values():
                if not t.done():
                    t.cancel()
            self._pending_tasks.clear()
        results: list[DeliveryRecord] = []
        for key in keys:
            rec = await self.flush_user_queue(key)
            if rec is not None:
                results.append(rec)
        return results

    async def recover_pending_inbound(self) -> int:
        """Re-process inbound messages left in pending/failed state after a crash/restart."""
        pending_items = self.outbox.list_recoverable_inbound()
        if not pending_items:
            return 0
        recovered = 0
        for conv_key, msg in pending_items:
            dedup_key = f"{conv_key}::{msg.msg_id}"
            existing_out = self.outbox.get_or_create_outbound_request(
                dedup_key=dedup_key,
                request_id=generate_msg_id("req_probe"),
                conv_key=conv_key,
                to_chat_id=msg.chat_id or msg.user_id,
                payload_json="{}",
            )
            # Only skip LLM if outbound was already sent; otherwise clean probe row if freshly inserted
            if existing_out["status"] == "sent":
                self.memory.mark_message_status(msg.msg_id, "done")
                self.outbox.mark_inbound_status(msg.msg_id, "done")
                self.logger.info("Recovered already-sent msg_id=%s -> marked done", msg.msg_id)
                recovered += 1
                continue
            if existing_out["request_id"].startswith("req_probe"):
                # Clean probe row by reusing real flow; delete probe or let _execute_turn reuse dedup_key
                with self.outbox._lock:
                    self.outbox._conn.execute(
                        "DELETE FROM outbound_requests WHERE request_id = ?",
                        (existing_out["request_id"],),
                    )
                    self.outbox._conn.commit()
            clean_text = self._strip_bot_mention(msg.content) if msg.chat_type == "group" else msg.content.strip()
            self.logger.info("Recovering unfinished inbound msg_id=%s (user=%s)", msg.msg_id, conv_key)
            await self._execute_turn(conv_key, [msg], clean_text)
            recovered += 1
        return recovered

    async def _execute_turn(
        self, conv_key: str, msgs: list[IncomingMessage], merged_text: str
    ) -> DeliveryRecord:
        msg_ids = [m.msg_id for m in msgs]
        primary_msg = msgs[-1]
        try:
            brain_res: BrainResult = await self.brain.generate_reply(
                conv_key, merged_text, msg_id=",".join(msg_ids)
            )
            if self.settings.natural_delay_enabled and self.settings.natural_delay_max_seconds > 0:
                delay = min(self.settings.natural_delay_max_seconds, 0.3 + len(brain_res.reply) * 0.015)
                await asyncio.sleep(delay)

            send_status, req_id, gw_msg_id = await self._deliver_outbound(
                conv_key, brain_res.reply, primary_msg, msg_ids=msg_ids
            )
            for mid in msg_ids:
                self.memory.mark_message_status(mid, "done")
                self.outbox.mark_inbound_status(mid, "done")

            record = DeliveryRecord(
                user_id=conv_key,
                msg_ids=msg_ids,
                merged_input=merged_text,
                reply=brain_res.reply,
                status=send_status,
                used_mock=brain_res.used_mock,
                used_tools=brain_res.used_tools,
                recalled_memories=brain_res.recalled_memories,
                saved_memories=brain_res.saved_memories,
                attempts=brain_res.attempts,
                request_id=req_id,
                gateway_message_id=gw_msg_id,
            )
            self._append_delivery(record)
            return record
        except Exception as exc:
            for mid in msg_ids:
                self.memory.mark_message_status(mid, "failed")
                self.outbox.mark_inbound_status(mid, "failed")
            self.logger.exception("Failed executing merged turn %s: %s", msg_ids, exc)
            raise

    async def _deliver_outbound(
        self,
        conv_key: str,
        reply_text: str,
        origin_msg: IncomingMessage,
        msg_ids: list[str] | None = None,
    ) -> tuple[str, str, str]:
        """Send reply back to WeChat gateway via StandardGatewayAdapter with persisted request_id & safe retry."""
        dedup_ids = msg_ids or [origin_msg.msg_id]
        dedup_key = f"{conv_key}::{','.join(dedup_ids)}"
        initial_request_id = generate_msg_id("req")
        payload = StandardGatewayAdapter.build_outbound_payload(
            reply_text=reply_text,
            origin_msg=origin_msg,
            request_id=initial_request_id,
            msg_type="text",
        )
        to_chat_id = str(payload["to_chat_id"])

        # Persist request_id BEFORE sending so crash/restart cannot double-send with a new request_id
        out_rec = self.outbox.get_or_create_outbound_request(
            dedup_key=dedup_key,
            request_id=initial_request_id,
            conv_key=conv_key,
            to_chat_id=to_chat_id,
            payload_json=json.dumps(payload, ensure_ascii=False),
        )
        request_id = out_rec["request_id"]
        payload["request_id"] = request_id

        if out_rec["status"] == "sent":
            self.logger.info(
                "Outbound skipped (already sent) -> to=%s | request_id=%s",
                conv_key,
                request_id,
            )
            return "delivered_remote", request_id, out_rec.get("gateway_message_id", "")

        send_url = self.settings.wechat_bridge_send_url
        if not send_url:
            self.logger.info(
                "Mock Outbound -> to=%s | request_id=%s | reply=%s",
                conv_key,
                request_id,
                reply_text.replace("\n", " "),
            )
            self.outbox.mark_outbound_sent(request_id, "", 1)
            return "delivered_mock", request_id, ""

        headers = {"Content-Type": "application/json"}
        if self.settings.wechat_bridge_token:
            headers["Authorization"] = f"Bearer {self.settings.wechat_bridge_token}"

        max_retries = self.settings.wechat_send_max_retries
        last_error = ""
        attempts_used = 0
        async with httpx.AsyncClient(timeout=15.0) as client:
            for attempt in range(1, max_retries + 1):
                attempts_used = attempt
                try:
                    resp = await client.post(send_url, headers=headers, json=payload)
                    if 400 <= resp.status_code < 500:
                        body_snippet = getattr(resp, "text", "")[:200]
                        # Fallback: if gateway rejects reply_to_message_id (quote unsupported), retry once without it
                        if (
                            payload.get("reply_to_message_id") is not None
                            and any(k in body_snippet.lower() for k in ("reply_to", "quote", "reference", "unsupported"))
                        ):
                            self.logger.warning(
                                "Gateway rejected reply_to_message_id, retrying without quote -> request_id=%s",
                                request_id,
                            )
                            payload["reply_to_message_id"] = None
                            resp = await client.post(send_url, headers=headers, json=payload)
                            if 400 <= resp.status_code < 500:
                                body_snippet = getattr(resp, "text", "")[:200]
                            elif resp.status_code >= 500:
                                raise httpx.HTTPStatusError(
                                    f"Gateway 5xx {resp.status_code}: {getattr(resp, 'text', '')[:200]}",
                                    request=resp.request,
                                    response=resp,
                                )

                    if 400 <= resp.status_code < 500:
                        self.logger.error(
                            "Outbound 4xx (no retry) -> to=%s | request_id=%s | status=%d | body=%s",
                            conv_key,
                            request_id,
                            resp.status_code,
                            getattr(resp, "text", "")[:200],
                        )
                        self.outbox.mark_outbound_failed(request_id, attempts_used, f"HTTP {resp.status_code}")
                        return "send_failed", request_id, ""
                    if resp.status_code >= 500:
                        raise httpx.HTTPStatusError(
                            f"Gateway 5xx {resp.status_code}: {getattr(resp, 'text', '')[:200]}",
                            request=resp.request,
                            response=resp,
                        )
                    resp.raise_for_status()
                    gw_msg_id = ""
                    try:
                        data = resp.json()
                        if isinstance(data, dict):
                            if data.get("ok") is False:
                                err = str(data.get("error", ""))
                                self.logger.error(
                                    "Outbound rejected by gateway -> to=%s | request_id=%s | error=%s",
                                    conv_key,
                                    request_id,
                                    err,
                                )
                                self.outbox.mark_outbound_failed(request_id, attempts_used, err)
                                return "send_failed", request_id, ""
                            gw_msg_id = str(data.get("message_id") or "")
                    except ValueError:
                        pass
                    self.outbox.mark_outbound_sent(request_id, gw_msg_id, attempts_used)
                    self.logger.info(
                        "Outbound delivered -> to=%s | request_id=%s | gw_msg_id=%s (attempt %d)",
                        conv_key,
                        request_id,
                        gw_msg_id or "-",
                        attempt,
                    )
                    return "delivered_remote", request_id, gw_msg_id
                except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
                    last_error = str(exc)
                    self.logger.warning(
                        "Outbound send attempt %d/%d failed for %s (request_id=%s): %s",
                        attempt,
                        max_retries,
                        conv_key,
                        request_id,
                        exc,
                    )
                    if attempt < max_retries:
                        await asyncio.sleep(0.5 * (2 ** (attempt - 1)))

        self.outbox.mark_outbound_failed(request_id, attempts_used, last_error)
        return "send_failed", request_id, ""

    def _append_delivery(self, record: DeliveryRecord) -> None:
        self.recent_deliveries.append(record)
        if len(self.recent_deliveries) > 100:
            self.recent_deliveries = self.recent_deliveries[-100:]
