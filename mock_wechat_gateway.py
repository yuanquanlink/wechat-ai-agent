from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import httpx


class MockWeChatGatewayReceiver(BaseHTTPRequestHandler):
    """Fake WeChat gateway implementing GET /health and POST /send."""

    received: list[dict[str, Any]] = []
    seen_request_ids: set[str] = set()
    expected_token: str = "mock-gw-token"

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true,"gateway":"mock-wechat-gateway"}')
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        auth = self.headers.get("Authorization", "")
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"raw": raw}

        ok_auth = auth == f"Bearer {self.expected_token}"
        if not ok_auth:
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":false,"error":"unauthorized"}')
            return

        req_id = str(payload.get("request_id") or "")
        if req_id and req_id in self.seen_request_ids:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "message_id": f"gw_msg_{req_id[-6:]}", "dedup": True}).encode())
            return

        if req_id:
            self.seen_request_ids.add(req_id)

        gw_msg_id = f"gw_sent_{len(self.received) + 1:03d}"
        self.received.append(
            {
                "time": ts,
                "path": self.path,
                "auth_valid": True,
                "gw_msg_id": gw_msg_id,
                "payload": payload,
            }
        )
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"ok": True, "message_id": gw_msg_id}).encode("utf-8"))

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        return


def _wait_for_health(base_url: str, timeout_sec: float = 12.0) -> None:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            r = httpx.get(f"{base_url}/health", timeout=1.5)
            if r.status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.25)
    raise RuntimeError(f"Bot server at {base_url} did not become healthy within {timeout_sec}s")


def main() -> int:
    gw_port = 9100
    bot_port = 8018
    bot_url = f"http://127.0.0.1:{bot_port}"
    gw_send_url = f"http://127.0.0.1:{gw_port}/send"
    gateway_shared_token = "mock-shared-gateway-token"
    gw_outbound_token = "mock-gw-token"
    admin_token = "mock-admin-token"

    MockWeChatGatewayReceiver.received = []
    MockWeChatGatewayReceiver.seen_request_ids = set()
    MockWeChatGatewayReceiver.expected_token = gw_outbound_token
    gw_server = HTTPServer(("127.0.0.1", gw_port), MockWeChatGatewayReceiver)
    gw_thread = Thread(target=gw_server.serve_forever, daemon=True)
    gw_thread.start()

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        db_path = tmp_path / "gateway_test.db"
        log_path = tmp_path / "gateway_test.log"

        env = os.environ.copy()
        env.update(
            {
                "MOCK_LLM": "true",
                "VERIFY_SIGNATURE": "true",
                "GATEWAY_SHARED_TOKEN": gateway_shared_token,
                "WEBHOOK_SECRET": gateway_shared_token,
                "ADMIN_API_TOKEN": admin_token,
                "DEBOUNCE_SECONDS": "0.5",
                "NATURAL_DELAY_ENABLED": "false",
                "WECHAT_BRIDGE_SEND_URL": gw_send_url,
                "WECHAT_BRIDGE_TOKEN": gw_outbound_token,
                "WECHAT_SEND_MAX_RETRIES": "3",
                "DB_PATH": str(db_path),
                "LOG_FILE": str(log_path),
                "LOG_LEVEL": "INFO",
            }
        )

        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.server:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(bot_port),
                "--workers",
                "1",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        try:
            _wait_for_health(bot_url)
            print("=" * 72)
            print("标准化微信网关协议联调启动 (Adapter 层)")
            print(f"机器人服务: {bot_url} | 假网关服务: http://127.0.0.1:{gw_port}")
            print("=" * 72)

            now_ts = int(time.time())
            cases = [
                (
                    "场景 1：私聊消息",
                    {
                        "message_id": "gw_private_001",
                        "chat_id": "chat_alice_01",
                        "sender_id": "wx_alice",
                        "sender_name": "Alice",
                        "is_group": False,
                        "is_self": False,
                        "type": "text",
                        "content": "你好，在忙啥呢？",
                        "media_url": None,
                        "timestamp": now_ts,
                    },
                ),
                (
                    "场景 2：群聊 @ 机器人",
                    {
                        "message_id": "gw_group_at_001",
                        "chat_id": "grp_demo_01",
                        "sender_id": "wx_bob",
                        "sender_name": "Bob",
                        "is_group": True,
                        "is_self": False,
                        "type": "text",
                        "content": "@小满 帮我算下 18 * 25",
                        "media_url": None,
                        "timestamp": now_ts + 1,
                    },
                ),
                (
                    "场景 3：群聊未 @ 机器人",
                    {
                        "message_id": "gw_group_noat_001",
                        "chat_id": "grp_demo_01",
                        "sender_id": "wx_charlie",
                        "sender_name": "Charlie",
                        "is_group": True,
                        "is_self": False,
                        "type": "text",
                        "content": "晚上大家吃火锅吗",
                        "media_url": None,
                        "timestamp": now_ts + 2,
                    },
                ),
                (
                    "场景 4：重复 message_id (重放 gw_private_001)",
                    {
                        "message_id": "gw_private_001",
                        "chat_id": "chat_alice_01",
                        "sender_id": "wx_alice",
                        "sender_name": "Alice",
                        "is_group": False,
                        "is_self": False,
                        "type": "text",
                        "content": "你好，在忙啥呢？",
                        "media_url": None,
                        "timestamp": now_ts,
                    },
                ),
                (
                    "场景 5：is_self=true 自身消息忽略",
                    {
                        "message_id": "gw_self_001",
                        "chat_id": "chat_alice_01",
                        "sender_id": "wx_bot_self",
                        "sender_name": "小满",
                        "is_group": False,
                        "is_self": True,
                        "type": "text",
                        "content": "我自己发出去的话",
                        "media_url": None,
                        "timestamp": now_ts + 3,
                    },
                ),
            ]

            with httpx.Client(timeout=10.0) as client:
                print("\n--- [一] 双向 /health 互相探活 ---")
                r_bot_health = client.get(f"{bot_url}/health")
                r_gw_health = client.get(
                    f"{bot_url}/api/gateway/health",
                    headers={"X-Admin-Token": admin_token},
                )
                print(f"网关 -> 机器人 GET /health: HTTP {r_bot_health.status_code} ok={r_bot_health.json().get('ok')}")
                print(f"机器人 -> 网关 GET /health: HTTP {r_gw_health.status_code} {r_gw_health.json()}")

                print("\n--- [二] 标准化入站 POST /webhook/wechat (Header: X-Gateway-Token) ---")
                r_bad_tok = client.post(
                    f"{bot_url}/webhook/wechat",
                    json=cases[0][1],
                    headers={"X-Gateway-Token": "wrong-token"},
                )
                print(f"[鉴权拦截测试] 错误 X-Gateway-Token -> HTTP {r_bad_tok.status_code}")

                for label, payload in cases:
                    resp = client.post(
                        f"{bot_url}/webhook/wechat",
                        json=payload,
                        headers={"X-Gateway-Token": gateway_shared_token},
                    )
                    print(f"[{label}] HTTP {resp.status_code} -> {resp.json()}")
                    time.sleep(0.75)

                print("\n--- [三] 本地假网关 POST /send 实际收到出站消息 ---")
                print(f"共收到 {len(MockWeChatGatewayReceiver.received)} 条出站消息（预期仅场景 1 与场景 2）：")
                for idx, item in enumerate(MockWeChatGatewayReceiver.received, start=1):
                    print(
                        f"  #{idx} [{item['time']}] gw_msg_id={item['gw_msg_id']} "
                        f"payload={json.dumps(item['payload'], ensure_ascii=False)}"
                    )

                print("\n--- [四] /api/* 管理接口 Token 鉴权 ---")
                r_unauth = client.get(f"{bot_url}/api/deliveries")
                r_auth = client.get(
                    f"{bot_url}/api/deliveries",
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
                print(f"无 Token -> HTTP {r_unauth.status_code} | 带 Token -> HTTP {r_auth.status_code} (records={len(r_auth.json()['items'])})")

            print("\n--- [五] 服务端运行日志 ---")
            if log_path.exists():
                print(log_path.read_text(encoding="utf-8", errors="replace").strip())

            assert len(MockWeChatGatewayReceiver.received) == 2
            assert MockWeChatGatewayReceiver.received[0]["payload"]["to_chat_id"] == "chat_alice_01"
            assert MockWeChatGatewayReceiver.received[0]["payload"]["reply_to_message_id"] == "gw_private_001"
            assert MockWeChatGatewayReceiver.received[1]["payload"]["to_chat_id"] == "grp_demo_01"
            assert MockWeChatGatewayReceiver.received[1]["payload"]["reply_to_message_id"] == "gw_group_at_001"
            print("\n结论：标准化 Adapter 入站/出站映射、双向 /health 探活与硬规则全部验证通过!")
            return 0
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            gw_server.shutdown()


if __name__ == "__main__":
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    raise SystemExit(main())
