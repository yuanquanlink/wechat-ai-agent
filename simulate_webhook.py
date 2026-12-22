from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import httpx

from app.config import load_settings


class _MockGatewayHandler(BaseHTTPRequestHandler):
    received_callbacks: list[dict] = []

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8", errors="replace")
        data = json.loads(body)
        _MockGatewayHandler.received_callbacks.append(
            {
                "path": self.path,
                "auth": self.headers.get("Authorization", ""),
                "body": data,
            }
        )
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return


def _sign_hmac(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


async def run_simulation(base_url: str, secret: str) -> int:
    print(f"目标服务: {base_url}")
    async with httpx.AsyncClient(timeout=15.0) as client:
        # 1. Health check
        r_health = await client.get(f"{base_url}/health")
        r_health.raise_for_status()
        health = r_health.json()
        print(f"[1/6] /health -> mode={health['mode']}, model={health['model']}, debounce={health['debounce_seconds']}s")

        # 2. Classic WeChat SHA1 URL verification
        ts, nonce, echostr = "1734180000", "nonce123", "wx_verify_ok"
        wx_sig = hashlib.sha1("".join(sorted([secret, ts, nonce])).encode("utf-8")).hexdigest()
        r_get = await client.get(
            f"{base_url}/webhook/wechat",
            params={"signature": wx_sig, "timestamp": ts, "nonce": nonce, "echostr": echostr},
        )
        assert r_get.status_code == 200 and r_get.text == echostr, f"GET 校验失败: {r_get.status_code} {r_get.text}"
        print("[2/6] GET /webhook/wechat SHA1 校验通过")

        # 3. Invalid HMAC signature should be rejected with 401
        bad_body = json.dumps({"msg_id": "sim_bad", "user_id": "sim_u1", "content": "hi"}).encode("utf-8")
        r_bad = await client.post(
            f"{base_url}/webhook/wechat",
            content=bad_body,
            headers={"X-Webhook-Signature": "sha256=deadbeef", "Content-Type": "application/json"},
        )
        assert r_bad.status_code == 401, f"错误签名未拦截: {r_bad.status_code}"
        print("[3/6] 错误签名拦截 (401) 通过")

        # 4. Duplicate msg_id test
        dup_payload = {"msg_id": "sim_dup_001", "user_id": "sim_u1", "content": "帮我算下 25 * 4"}
        dup_body = json.dumps(dup_payload, ensure_ascii=False).encode("utf-8")
        dup_headers = {"X-Webhook-Signature": _sign_hmac(secret, dup_body), "Content-Type": "application/json"}
        r_d1 = await client.post(f"{base_url}/webhook/wechat", content=dup_body, headers=dup_headers)
        r_d2 = await client.post(f"{base_url}/webhook/wechat", content=dup_body, headers=dup_headers)
        assert r_d1.status_code == 200 and r_d1.json()["duplicate"] is False
        assert r_d2.status_code == 200 and r_d2.json()["duplicate"] is True
        print("[4/6] 重复 msg_id 去重通过")

        # 5. Group chat without @mention vs with @mention
        grp_ignore = json.dumps(
            {"msg_id": "sim_grp_1", "user_id": "sim_u1", "chat_type": "group", "group_id": "g_sim", "content": "今天吃啥"},
            ensure_ascii=False,
        ).encode("utf-8")
        r_gi = await client.post(
            f"{base_url}/webhook/wechat",
            content=grp_ignore,
            headers={"X-Webhook-Signature": _sign_hmac(secret, grp_ignore), "Content-Type": "application/json"},
        )
        assert r_gi.json().get("reason") == "group_not_mentioned"
        print("[5/6] 群聊未 @ 不抢话过滤通过")

        # 6. Burst consecutive messages -> merged into 1 turn after debounce
        burst_msgs = [
            {"msg_id": "sim_b1", "user_id": "sim_burst_u", "content": "在吗"},
            {"msg_id": "sim_b2", "user_id": "sim_burst_u", "content": "今天上线搞定了"},
            {"msg_id": "sim_b3", "user_id": "sim_burst_u", "content": "顺便看下现在几点"},
        ]
        for item in burst_msgs:
            b = json.dumps(item, ensure_ascii=False).encode("utf-8")
            rb = await client.post(
                f"{base_url}/webhook/wechat",
                content=b,
                headers={"X-Webhook-Signature": _sign_hmac(secret, b), "Content-Type": "application/json"},
            )
            assert rb.status_code == 200
            await asyncio.sleep(0.15)

        wait_sec = float(health["debounce_seconds"]) + 1.5
        print(f"[6/6] 已连发 3 条消息，等待 {wait_sec:.1f}s 观察防抖合并与出站记录...")
        await asyncio.sleep(wait_sec)

        deliveries = (await client.get(f"{base_url}/api/deliveries")).json()["items"]
        burst_rec = next((d for d in deliveries if d["user_id"] == "sim_burst_u"), None)
        assert burst_rec is not None, "未找到连发合并后的出站记录"
        print(f"      合并消息 ID: {burst_rec['msg_ids']}")
        print(f"      合并后输入:\n      {burst_rec['merged_input'].replace(chr(10), ' | ')}")
        print(f"      机器人回复: {burst_rec['reply']}")
        print(f"      投递状态: {burst_rec['status']} | 工具: {burst_rec['used_tools']}")

    print("\nWebhook 全链路联调通过!")
    return 0


def start_mock_gateway_server(port: int = 9099) -> HTTPServer:
    server = HTTPServer(("127.0.0.1", port), _MockGatewayHandler)
    t = Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server


if __name__ == "__main__":
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    settings = load_settings()
    target = sys.argv[1] if len(sys.argv) > 1 else f"http://{settings.host}:{settings.port}"
    secret = settings.webhook_secret or "dev-secret-token"
    raise SystemExit(asyncio.run(run_simulation(target.rstrip("/"), secret)))
