from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.bridge import IncomingMessage, WeChatBridge
from app.config import Settings
from app.llm import LLMBrain
from app.logger import setup_logger
from app.memory import MemoryStore
from app.persona import PersonaLoader
from app.server import create_app


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    defaults = dict(
        mock_llm=True,
        llm_base_url="https://api.openai.com/v1",
        llm_api_key="",
        llm_model="gpt-4o-mini",
        llm_timeout_seconds=10.0,
        llm_max_retries=3,
        llm_temperature=0.7,
        bot_name="小满",
        bot_aliases=["@小满", "小满"],
        persona_file=tmp_path / "personal.md",
        db_path=tmp_path / "test_memory.db",
        log_level="INFO",
        log_file=tmp_path / "logs" / "bot.log",
        webhook_secret="test-secret-123",
        verify_signature=True,
        debounce_seconds=0.15,
        recent_turns_limit=3,
        memory_top_k=3,
        natural_delay_enabled=False,
        natural_delay_max_seconds=0.0,
        wechat_bridge_send_url="",
        wechat_bridge_token="",
        wechat_send_max_retries=2,
        host="127.0.0.1",
        port=8000,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_memory_dedup_and_keyword_retrieval(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "mem.db")
    try:
        assert store.try_claim_message("m_001", "u1") is True
        assert store.try_claim_message("m_001", "u1") is False

        store.add_long_term_memory("u1", "我不吃香菜，喜欢喝美式咖啡", importance=3)
        store.add_long_term_memory("u1", "我在上海徐汇上班", importance=2)
        store.add_long_term_memory("u2", "我喜欢吃辣火锅", importance=3)

        u1_hits = store.search_memories("u1", "点菜的时候注意香菜吗", top_k=2)
        assert any("香菜" in item["fact"] for item in u1_hits)
        assert all("火锅" not in item["fact"] for item in u1_hits)

        # Recent turns limit + summary
        for i in range(5):
            store.add_message("u1", "user", f"第{i}轮问题")
            store.add_message("u1", "assistant", f"第{i}轮回答")

        recent = store.get_recent_messages("u1", turns_limit=2)
        assert len(recent) == 4
        summary = store.refresh_compact_summary("u1", keep_recent_turns=2)
        assert "早期聊过" in summary
    finally:
        store.close()


def test_webhook_signature_and_dedup(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, debounce_seconds=0.0)
    app = create_app(settings)

    with TestClient(app) as client:
        # 1. Missing signature -> 401
        resp = client.post("/webhook/wechat", json={"msg_id": "m1", "user_id": "u1", "content": "在吗"})
        assert resp.status_code == 401

        # 2. Valid HMAC-SHA256 signature -> accepted
        payload = {"msg_id": "m1", "user_id": "u1", "content": "帮我算下 12 * 15"}
        body = json.dumps(payload).encode("utf-8")
        sig = "sha256=" + hmac.new(b"test-secret-123", body, hashlib.sha256).hexdigest()

        resp2 = client.post("/webhook/wechat", content=body, headers={"X-Webhook-Signature": sig})
        assert resp2.status_code == 200
        data2 = resp2.json()
        assert data2["accepted"] is True
        assert data2["duplicate"] is False
        assert "180" in data2["reply"]

        # 3. Duplicate msg_id -> ignored
        resp3 = client.post("/webhook/wechat", content=body, headers={"X-Webhook-Signature": sig})
        assert resp3.status_code == 200
        assert resp3.json()["duplicate"] is True

        # 4. Group message without @mention -> ignored
        grp_payload = {"msg_id": "m_grp_1", "user_id": "u1", "chat_type": "group", "group_id": "g1", "content": "大家中午吃啥"}
        grp_body = json.dumps(grp_payload).encode("utf-8")
        grp_sig = "sha256=" + hmac.new(b"test-secret-123", grp_body, hashlib.sha256).hexdigest()
        resp4 = client.post("/webhook/wechat", content=grp_body, headers={"X-Webhook-Signature": grp_sig})
        assert resp4.status_code == 200
        assert resp4.json()["ignored"] is True
        assert resp4.json()["reason"] == "group_not_mentioned"

        # 5. Classic WeChat GET echostr verification
        ts, nonce = "1700000000", "abc"
        wx_sig = hashlib.sha1("".join(sorted(["test-secret-123", ts, nonce])).encode("utf-8")).hexdigest()
        resp5 = client.get("/webhook/wechat", params={"signature": wx_sig, "timestamp": ts, "nonce": nonce, "echostr": "hello_wx"})
        assert resp5.status_code == 200
        assert resp5.text == "hello_wx"


def test_debounce_merges_burst_messages(tmp_path: Path) -> None:
    async def _run() -> None:
        settings = _make_settings(tmp_path, debounce_seconds=0.12)
        logger = setup_logger("test.debounce", "INFO")
        persona = PersonaLoader(settings.persona_file)
        memory = MemoryStore(settings.db_path)
        brain = LLMBrain(settings, persona, memory, logger)
        bridge = WeChatBridge(settings, memory, brain, logger)

        try:
            await bridge.enqueue_webhook_message(IncomingMessage(msg_id="b1", user_id="u_burst", content="在吗"))
            await asyncio.sleep(0.03)
            await bridge.enqueue_webhook_message(IncomingMessage(msg_id="b2", user_id="u_burst", content="刚加班回来"))
            await asyncio.sleep(0.03)
            await bridge.enqueue_webhook_message(IncomingMessage(msg_id="b3", user_id="u_burst", content="帮我看看这事"))

            await asyncio.sleep(0.25)
            assert len(bridge.recent_deliveries) == 1
            rec = bridge.recent_deliveries[0]
            assert rec.msg_ids == ["b1", "b2", "b3"]
            assert "在吗\n刚加班回来\n帮我看看这事" == rec.merged_input
        finally:
            memory.close()

    asyncio.run(_run())


def test_llm_retry_on_transient_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        settings = _make_settings(tmp_path, mock_llm=False, llm_api_key="sk-test", llm_max_retries=3)
        logger = setup_logger("test.retry", "INFO")
        persona = PersonaLoader(settings.persona_file)
        memory = MemoryStore(settings.db_path)
        brain = LLMBrain(settings, persona, memory, logger)

        call_count = 0

        class FakeResponse:
            def __init__(self, status_code: int, payload: dict):
                self.status_code = status_code
                self._payload = payload
                self.text = json.dumps(payload)
                self.request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")

            def raise_for_status(self) -> None:
                if self.status_code >= 400:
                    raise httpx.HTTPStatusError("err", request=self.request, response=self)

            def json(self) -> dict:
                return self._payload

        class FakeClient:
            def __init__(self, *args, **kwargs) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                nonlocal call_count
                call_count += 1
                if call_count < 3:
                    return FakeResponse(503, {"error": "temporarily unavailable"})
                return FakeResponse(
                    200,
                    {
                        "choices": [
                            {"message": {"role": "assistant", "content": "重试成功，我来啦！"}}
                        ]
                    },
                )

        monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

        try:
            res = await brain.generate_reply("u_retry", "测试一下重试")
            assert res.used_mock is False
            assert res.attempts == 3
            assert res.reply == "重试成功，我来啦！"
        finally:
            memory.close()

    asyncio.run(_run())


def test_outbound_bridge_retry_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        settings = _make_settings(
            tmp_path,
            mock_llm=True,
            debounce_seconds=0.0,
            wechat_bridge_send_url="https://mock-gateway.local/send",
            wechat_bridge_token="gw-token",
            wechat_send_max_retries=3,
        )
        logger = setup_logger("test.outbound_retry", "INFO")
        persona = PersonaLoader(settings.persona_file)
        memory = MemoryStore(settings.db_path)
        brain = LLMBrain(settings, persona, memory, logger)
        bridge = WeChatBridge(settings, memory, brain, logger)

        send_attempts = 0
        captured_payloads: list[dict] = []

        class FakeResponse:
            def __init__(self, status_code: int):
                self.status_code = status_code
                self.text = '{"ok":true,"message_id":"gw_ok_1"}' if status_code == 200 else '{"ok":false,"error":"bad gateway"}'
                self.request = httpx.Request("POST", settings.wechat_bridge_send_url)

            def raise_for_status(self) -> None:
                if self.status_code >= 400:
                    raise httpx.HTTPStatusError("gateway error", request=self.request, response=self)

            def json(self) -> dict:
                return json.loads(self.text)

        class FakeClient:
            def __init__(self, *args, **kwargs) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                nonlocal send_attempts
                send_attempts += 1
                captured_payloads.append({"url": url, "headers": headers, "json": json})
                if send_attempts < 2:
                    return FakeResponse(502)
                return FakeResponse(200)

        monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

        try:
            rec = await bridge.process_immediate(
                IncomingMessage(msg_id="out_1", user_id="wx_u1", chat_id="chat_u1", content="你好")
            )
            assert rec.status == "delivered_remote"
            assert send_attempts == 2
            assert captured_payloads[-1]["headers"]["Authorization"] == "Bearer gw-token"
            assert captured_payloads[-1]["json"]["to_chat_id"] == "chat_u1"
            assert captured_payloads[-1]["json"]["reply_to_message_id"] == "out_1"
            # Idempotent request_id reused across 5xx retries
            assert captured_payloads[0]["json"]["request_id"] == captured_payloads[1]["json"]["request_id"]
        finally:
            memory.close()

    asyncio.run(_run())


def test_outbound_bridge_no_retry_on_4xx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        settings = _make_settings(
            tmp_path,
            mock_llm=True,
            debounce_seconds=0.0,
            wechat_bridge_send_url="https://mock-gateway.local/send",
            wechat_send_max_retries=3,
        )
        logger = setup_logger("test.outbound_4xx", "INFO")
        persona = PersonaLoader(settings.persona_file)
        memory = MemoryStore(settings.db_path)
        brain = LLMBrain(settings, persona, memory, logger)
        bridge = WeChatBridge(settings, memory, brain, logger)

        send_attempts = 0

        class Fake400Response:
            status_code = 400
            text = '{"ok":false,"error":"invalid chat_id"}'
            request = httpx.Request("POST", settings.wechat_bridge_send_url)

        class FakeClient:
            def __init__(self, *args, **kwargs) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                nonlocal send_attempts
                send_attempts += 1
                return Fake400Response()

        monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

        try:
            rec = await bridge.process_immediate(
                IncomingMessage(msg_id="out_4xx", user_id="wx_u1", chat_id="bad_chat", content="你好")
            )
            assert rec.status == "send_failed"
            assert send_attempts == 1
        finally:
            memory.close()

    asyncio.run(_run())


def test_standardized_gateway_adapter_contract(tmp_path: Path) -> None:
    settings = _make_settings(
        tmp_path,
        gateway_shared_token="gw-shared-secret",
        debounce_seconds=0.0,
    )
    app = create_app(settings)

    with TestClient(app) as client:
        # 1. Health returns ok: true
        assert client.get("/health").json()["ok"] is True

        # 2. Wrong X-Gateway-Token -> 401
        r_bad = client.post(
            "/webhook/wechat",
            json={"message_id": "m_g1", "chat_id": "c1", "sender_id": "u1", "content": "hi"},
            headers={"X-Gateway-Token": "bad"},
        )
        assert r_bad.status_code == 401

        # 3. is_self=true -> returns 200 {"ok": true} and ignored
        r_self = client.post(
            "/webhook/wechat",
            json={
                "message_id": "m_self",
                "chat_id": "c1",
                "sender_id": "bot",
                "is_group": False,
                "is_self": True,
                "type": "text",
                "content": "自言自语",
                "media_url": None,
                "timestamp": 1730000000,
            },
            headers={"X-Gateway-Token": "gw-shared-secret"},
        )
        assert r_self.status_code == 200
        assert r_self.json() == {"ok": True}
        assert app.state.memory.is_message_processed("m_self") is False

        # 4. Valid inbound + duplicate replay
        payload = {
            "message_id": "m_std_1",
            "chat_id": "c_alice",
            "sender_id": "wx_alice",
            "sender_name": "Alice",
            "is_group": False,
            "is_self": False,
            "type": "text",
            "content": "你好",
            "media_url": None,
            "timestamp": 1730000001,
        }
        r1 = client.post("/webhook/wechat", json=payload, headers={"X-Gateway-Token": "gw-shared-secret"})
        r2 = client.post("/webhook/wechat", json=payload, headers={"X-Gateway-Token": "gw-shared-secret"})
        assert r1.status_code == 200 and r1.json() == {"ok": True}
        assert r2.status_code == 200 and r2.json() == {"ok": True}
        assert len(app.state.bridge.recent_deliveries) == 1


def test_inbound_crash_recovery_and_outbox_idempotency(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        settings = _make_settings(
            tmp_path,
            mock_llm=True,
            debounce_seconds=0.0,
            wechat_bridge_send_url="https://mock-gateway.local/send",
        )
        logger = setup_logger("test.recovery", "INFO")
        persona = PersonaLoader(settings.persona_file)
        memory = MemoryStore(settings.db_path)
        brain = LLMBrain(settings, persona, memory, logger)
        bridge = WeChatBridge(settings, memory, brain, logger)

        # Simulate crash right after claiming inbound msg_id (never reached _execute_turn)
        crashed_msg = IncomingMessage(
            msg_id="crash_m1",
            user_id="wx_u_crash",
            chat_id="chat_crash_1",
            content="重启后记得回我",
        )
        assert memory.try_claim_message("crash_m1", "wx_u_crash") is True
        bridge.outbox.save_inbound_pending("wx_u_crash", crashed_msg)
        bridge.close()
        memory.close()

        # Re-open on restart and verify recovery sends once and marks done
        send_calls: list[dict] = []

        class FakeOkResponse:
            status_code = 200
            text = '{"ok":true,"message_id":"gw_rec_1"}'
            request = httpx.Request("POST", settings.wechat_bridge_send_url)

            def raise_for_status(self) -> None:
                return

            def json(self) -> dict:
                return json.loads(self.text)

        class FakeClient:
            def __init__(self, *args, **kwargs) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                send_calls.append(json)
                return FakeOkResponse()

        monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

        memory2 = MemoryStore(settings.db_path)
        brain2 = LLMBrain(settings, persona, memory2, logger)
        bridge2 = WeChatBridge(settings, memory2, brain2, logger)
        try:
            recovered_count = await bridge2.recover_pending_inbound()
            assert recovered_count == 1
            assert len(send_calls) == 1
            assert send_calls[0]["to_chat_id"] == "chat_crash_1"
            assert bridge2.outbox.list_recoverable_inbound() == []

            # Simulate crash right AFTER outbound succeeded (inbound still pending, outbox already sent)
            crashed_msg2 = IncomingMessage(
                msg_id="crash_m2",
                user_id="wx_u_crash",
                chat_id="chat_crash_1",
                content="这条已发出但进程崩了",
            )
            bridge2.outbox.save_inbound_pending("wx_u_crash", crashed_msg2)
            bridge2.outbox.get_or_create_outbound_request(
                dedup_key="wx_u_crash::crash_m2",
                request_id="req_already_sent",
                conv_key="wx_u_crash",
                to_chat_id="chat_crash_1",
                payload_json="{}",
            )
            bridge2.outbox.mark_outbound_sent("req_already_sent", "gw_prev_id", 1)

            recovered_again = await bridge2.recover_pending_inbound()
            assert recovered_again == 1
            # Must NOT double-send!
            assert len(send_calls) == 1
        finally:
            bridge2.close()
            memory2.close()

    asyncio.run(_run())


def test_outbound_reply_to_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        settings = _make_settings(
            tmp_path,
            mock_llm=True,
            debounce_seconds=0.0,
            wechat_bridge_send_url="https://mock-gateway.local/send",
        )
        logger = setup_logger("test.reply_to_fallback", "INFO")
        persona = PersonaLoader(settings.persona_file)
        memory = MemoryStore(settings.db_path)
        brain = LLMBrain(settings, persona, memory, logger)
        bridge = WeChatBridge(settings, memory, brain, logger)

        sent_payloads: list[dict] = []

        class FakeResp:
            def __init__(self, code: int, text: str):
                self.status_code = code
                self.text = text
                self.request = httpx.Request("POST", settings.wechat_bridge_send_url)

            def raise_for_status(self) -> None:
                return

            def json(self) -> dict:
                return json.loads(self.text)

        class FakeClient:
            def __init__(self, *args, **kwargs) -> None:
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, headers=None, json=None):
                sent_payloads.append(dict(json))
                if json.get("reply_to_message_id") is not None:
                    return FakeResp(400, '{"ok":false,"error":"reply_to_message_id unsupported"}')
                return FakeResp(200, '{"ok":true,"message_id":"gw_noquote_1"}')

        monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
        try:
            rec = await bridge.process_immediate(
                IncomingMessage(msg_id="m_quote_1", user_id="u1", chat_id="c1", content="你好")
            )
            assert rec.status == "delivered_remote"
            assert len(sent_payloads) == 2
            assert sent_payloads[0]["reply_to_message_id"] == "m_quote_1"
            assert sent_payloads[1]["reply_to_message_id"] is None
            assert sent_payloads[0]["request_id"] == sent_payloads[1]["request_id"]
        finally:
            bridge.close()
            memory.close()

    asyncio.run(_run())


def test_wxauto_bridge_payload_and_http_dry_run(tmp_path: Path) -> None:
    from http.server import ThreadingHTTPServer
    from threading import Thread
    from wxauto_bridge import (
        BridgeSendDedupStore,
        WxAutoBridgeConfig,
        WxAutoClientManager,
        build_inbound_payload,
        make_http_handler,
    )

    payload = build_inbound_payload(
        raw_msg_id="12345",
        chat_id="测试群",
        sender_id="大号",
        sender_name="大号",
        is_group=True,
        is_self=False,
        msg_type="text",
        content="@小满\u2005帮我看下",
        bot_aliases=["@小满", "小满"],
        timestamp=1730000000,
    )
    assert payload["message_id"] == "wx4_12345"
    assert payload["mentioned"] is True
    assert payload["content"] == "@小满 帮我看下"

    cfg = WxAutoBridgeConfig(
        bot_webhook_url="http://127.0.0.1:8000/webhook/wechat",
        gateway_shared_token="gw-sec",
        bridge_host="127.0.0.1",
        bridge_port=0,
        bridge_token="bridge-tok",
        private_whitelist=["我的大号"],
        group_whitelist=["测试群"],
        bot_aliases=["@小满", "小满"],
        db_path=tmp_path / "bridge_dedup.db",
        log_file=tmp_path / "bridge.log",
    )
    logger = setup_logger("test.wxauto_bridge", "INFO")
    dedup = BridgeSendDedupStore(cfg.db_path)
    mgr = WxAutoClientManager(cfg, logger)
    mgr.start(dry_run=True)
    handler = make_http_handler(cfg, mgr, dedup, logger, dry_run=True)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    t = Thread(target=httpd.serve_forever, daemon=True)
    t.start()

    try:
        base = f"http://127.0.0.1:{port}"
        assert httpx.get(f"{base}/health").json()["ok"] is True

        # Non-whitelisted target -> 403
        r_403 = httpx.post(
            f"{base}/send",
            headers={"Authorization": "Bearer bridge-tok"},
            json={"request_id": "r1", "to_chat_id": "陌生人", "type": "text", "content": "hi"},
        )
        assert r_403.status_code == 403

        # Whitelisted target with reply_to_message_id (ignored gracefully) + idempotent retry
        r_ok1 = httpx.post(
            f"{base}/send",
            headers={"Authorization": "Bearer bridge-tok"},
            json={
                "request_id": "req_100",
                "to_chat_id": "我的大号",
                "type": "text",
                "content": "收到",
                "reply_to_message_id": "wx4_123",
            },
        )
        r_ok2 = httpx.post(
            f"{base}/send",
            headers={"Authorization": "Bearer bridge-tok"},
            json={
                "request_id": "req_100",
                "to_chat_id": "我的大号",
                "type": "text",
                "content": "收到",
            },
        )
        assert r_ok1.status_code == 200 and r_ok1.json()["ok"] is True
        assert r_ok2.status_code == 200 and r_ok2.json()["dedup"] is True
    finally:
        httpd.shutdown()
        dedup.close()


def test_admin_api_token_auth(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, admin_api_token="secret-admin-999")
    app = create_app(settings)

    with TestClient(app) as client:
        # Public /health works and advertises auth requirement
        r_health = client.get("/health")
        assert r_health.status_code == 200
        assert r_health.json()["admin_auth_required"] is True

        # Protected /api/* rejects missing or bad token
        assert client.get("/api/users").status_code == 401
        assert client.get("/api/persona", headers={"X-Admin-Token": "wrong"}).status_code == 401
        assert client.get("/api/logs", headers={"Authorization": "Bearer wrong"}).status_code == 401

        # Valid X-Admin-Token and Bearer token succeed
        r_ok1 = client.get("/api/users", headers={"X-Admin-Token": "secret-admin-999"})
        assert r_ok1.status_code == 200
        r_ok2 = client.get("/api/persona", headers={"Authorization": "Bearer secret-admin-999"})
        assert r_ok2.status_code == 200
        r_ok3 = client.post(
            "/api/chat",
            json={"user_id": "u_auth", "content": "你好"},
            headers={"Authorization": "Bearer secret-admin-999"},
        )
        assert r_ok3.status_code == 200
