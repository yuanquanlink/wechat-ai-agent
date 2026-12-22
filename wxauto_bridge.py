from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import queue
import sqlite3
import sys
import threading
import time
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent


def _setup_bridge_logger(log_file: Path) -> logging.Logger:
    logger = logging.getLogger("wxauto_bridge")
    logger.setLevel(logging.INFO)
    if logger.handlers:
        return logger
    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(name)s | %(message)s", "%Y-%m-%d %H:%M:%S")
    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    logger.addHandler(ch)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    logger.propagate = False
    return logger


class BridgeSendDedupStore:
    """Persist sent request_ids locally so gateway HTTP retries never double-send on WeChat."""

    def __init__(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bridge_sent_requests (
                request_id TEXT PRIMARY KEY,
                to_chat_id TEXT NOT NULL,
                gw_message_id TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            """
        )
        self._conn.commit()

    def get_sent(self, request_id: str) -> str | None:
        if not request_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT gw_message_id FROM bridge_sent_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            return row[0] if row else None

    def mark_sent(self, request_id: str, to_chat_id: str, gw_message_id: str) -> None:
        if not request_id:
            return
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO bridge_sent_requests (request_id, to_chat_id, gw_message_id, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (request_id, to_chat_id, gw_message_id, int(time.time())),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class WxAutoBridgeConfig:
    def __init__(
        self,
        bot_webhook_url: str,
        gateway_shared_token: str,
        bridge_host: str,
        bridge_port: int,
        bridge_token: str,
        private_whitelist: list[str],
        group_whitelist: list[str],
        bot_aliases: list[str],
        db_path: Path,
        log_file: Path,
    ) -> None:
        self.bot_webhook_url = bot_webhook_url
        self.gateway_shared_token = gateway_shared_token
        self.bridge_host = bridge_host
        self.bridge_port = bridge_port
        self.bridge_token = bridge_token
        self.private_whitelist = private_whitelist
        self.group_whitelist = group_whitelist
        self.bot_aliases = bot_aliases
        self.db_path = db_path
        self.log_file = log_file

    @property
    def all_allowed_chats(self) -> set[str]:
        return set(self.private_whitelist) | set(self.group_whitelist)

    @classmethod
    def from_env(cls) -> "WxAutoBridgeConfig":
        env_path = BASE_DIR / ".env"
        if env_path.exists():
            load_dotenv(env_path, override=False)

        host = os.getenv("HOST", "127.0.0.1").strip() or "127.0.0.1"
        port = int(os.getenv("PORT", "8000") or "8000")
        bot_webhook_url = os.getenv(
            "BOT_WEBHOOK_URL", f"http://{host}:{port}/webhook/wechat"
        ).strip()

        gateway_shared_token = (
            os.getenv("GATEWAY_SHARED_TOKEN", "").strip()
            or os.getenv("WEBHOOK_SECRET", "").strip()
        )
        bridge_host = os.getenv("WXAUTO_HOST", "127.0.0.1").strip()
        bridge_port = int(os.getenv("WXAUTO_PORT", "9100") or "9100")
        bridge_token = os.getenv("WECHAT_BRIDGE_TOKEN", "").strip()

        priv_raw = os.getenv("WXAUTO_PRIVATE_WHITELIST", "")
        grp_raw = os.getenv("WXAUTO_GROUP_WHITELIST", "")
        private_whitelist = [x.strip() for x in priv_raw.split(",") if x.strip()]
        group_whitelist = [x.strip() for x in grp_raw.split(",") if x.strip()]

        bot_name = os.getenv("BOT_NAME", "小满").strip() or "小满"
        aliases_raw = os.getenv("BOT_ALIASES", f"@{bot_name},{bot_name}")
        bot_aliases = [x.strip() for x in aliases_raw.split(",") if x.strip()]

        return cls(
            bot_webhook_url=bot_webhook_url,
            gateway_shared_token=gateway_shared_token,
            bridge_host=bridge_host,
            bridge_port=bridge_port,
            bridge_token=bridge_token,
            private_whitelist=private_whitelist,
            group_whitelist=group_whitelist,
            bot_aliases=bot_aliases,
            db_path=BASE_DIR / "data" / "wxauto_bridge.db",
            log_file=BASE_DIR / "logs" / "wxauto_bridge.log",
        )


def build_inbound_payload(
    *,
    raw_msg_id: Any,
    chat_id: str,
    sender_id: str,
    sender_name: str,
    is_group: bool,
    is_self: bool,
    msg_type: str,
    content: str,
    bot_aliases: list[str],
    timestamp: int | None = None,
) -> dict[str, Any]:
    """Build standardized gateway inbound JSON matching StandardGatewayAdapter."""
    ts = timestamp if timestamp is not None else int(time.time())
    if raw_msg_id:
        message_id = f"wx4_{raw_msg_id}"
    else:
        digest = hashlib.sha1(f"{chat_id}|{sender_id}|{content}|{ts}".encode("utf-8")).hexdigest()[:16]
        message_id = f"wx4_{digest}"

    # WeChat inserts \u2005 (four-per-em space) after @Name
    normalized_content = content.replace("\u2005", " ").strip()
    mentioned = False
    if is_group and normalized_content:
        lowered = normalized_content.lower()
        mentioned = any(alias.lower() in lowered for alias in bot_aliases)

    return {
        "message_id": message_id,
        "chat_id": chat_id,
        "sender_id": sender_id,
        "sender_name": sender_name,
        "is_group": is_group,
        "is_self": is_self,
        "type": msg_type,
        "content": normalized_content,
        "media_url": None,
        "mentioned": mentioned,
        "timestamp": ts,
    }


class WxAutoClientManager:
    """Dedicated COM-safe thread hosting wxauto4 WeChat instance, listeners, and serialized outbound sends."""

    def __init__(self, cfg: WxAutoBridgeConfig, logger: logging.Logger) -> None:
        self.cfg = cfg
        self.logger = logger
        self._wx: Any = None
        self._chat_windows: dict[str, Any] = {}
        self._send_queue: queue.Queue[tuple[str, str, Future[str]]] = queue.Queue()
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._init_error: Exception | None = None
        self._thread: threading.Thread | None = None
        self._seen_local_ids: set[str] = set()
        self._seen_lock = threading.Lock()

    def start(self, dry_run: bool = False) -> None:
        if dry_run:
            self.logger.info("Running wxauto_bridge in --dry-run mode (without attaching WeChat PC window).")
            self._ready_event.set()
            return
        self._thread = threading.Thread(target=self._run_worker, daemon=True, name="WxAutoWorker")
        self._thread.start()
        self._ready_event.wait(timeout=20.0)
        if self._init_error is not None:
            raise self._init_error

    def stop(self) -> None:
        self._stop_event.set()
        if self._wx is not None:
            try:
                self._wx.StopListening()
            except Exception:
                pass

    def is_online(self) -> bool:
        if self._wx is None:
            return False
        try:
            return bool(self._wx.IsOnline())
        except Exception:
            return True

    def send_text(self, to_chat_id: str, content: str, timeout: float = 15.0) -> str:
        if self._wx is None:
            raise RuntimeError("WeChat client is not attached (dry-run or offline)")
        fut: Future[str] = Future()
        self._send_queue.put((to_chat_id, content, fut))
        return fut.result(timeout=timeout)

    def _run_worker(self) -> None:
        try:
            import pythoncom
            pythoncom.CoInitialize()
        except Exception:
            pass

        try:
            from wxauto4 import WeChat
            from wxauto4.param import WxParam

            WxParam.TELEMETRY_ENABLED = False
            self._wx = WeChat()
            my_info = {}
            try:
                my_info = self._wx.GetMyInfo() or {}
            except Exception:
                pass
            self.logger.info("Connected to WeChat 4.x client | account=%s", my_info.get("nickname", "unknown"))

            for target in self.cfg.private_whitelist:
                resp = self._wx.AddListenChat(target, lambda m, c, t=target: self._on_message(m, c, t, is_group=False))
                self.logger.info("Listening private whitelist [%s] -> %s", target, resp)

            for grp in self.cfg.group_whitelist:
                resp = self._wx.AddListenChat(grp, lambda m, c, g=grp: self._on_message(m, c, g, is_group=True))
                self.logger.info("Listening group whitelist [%s] -> %s", grp, resp)

            self._wx.StartListening()
            self.logger.info("wxauto4 listener started.")
        except Exception as exc:
            self._init_error = exc
            self.logger.exception("Failed initializing wxauto4 WeChat listener: %s", exc)
            self._ready_event.set()
            return

        self._ready_event.set()

        while not self._stop_event.is_set():
            try:
                to_chat_id, content, fut = self._send_queue.get(timeout=0.3)
            except queue.Empty:
                continue

            try:
                chat_win = self._chat_windows.get(to_chat_id)
                if chat_win is None:
                    try:
                        chat_win = self._wx.GetSubWindow(to_chat_id)
                    except Exception:
                        chat_win = None
                if chat_win is not None:
                    resp = chat_win.SendMsg(msg=content, clear=True)
                else:
                    resp = self._wx.SendMsg(msg=content, who=to_chat_id, clear=True, exact=True)

                ok = True
                if hasattr(resp, "is_success"):
                    ok = bool(resp.is_success)
                elif isinstance(resp, dict) and "ok" in resp:
                    ok = bool(resp["ok"])

                if not ok:
                    err = getattr(resp, "error", None) or str(resp)
                    fut.set_exception(RuntimeError(f"wxauto4 SendMsg failed: {err}"))
                else:
                    msg_id = f"wx4_sent_{int(time.time() * 1000)}"
                    self.logger.info("WeChat sent -> to=%s | chars=%d | id=%s", to_chat_id, len(content), msg_id)
                    fut.set_result(msg_id)
            except Exception as exc:
                self.logger.exception("Error executing wxauto4 SendMsg to %s: %s", to_chat_id, exc)
                fut.set_exception(exc)

    def _on_message(self, msg: Any, chat: Any, chat_name: str, is_group: bool) -> None:
        try:
            if chat is not None and chat_name not in self._chat_windows:
                self._chat_windows[chat_name] = chat

            msg_attr = str(getattr(msg, "attr", "")).lower()
            msg_type = str(getattr(msg, "type", "")).lower()
            content = str(getattr(msg, "content", "") or "")
            sender = str(getattr(msg, "sender", "") or chat_name)
            sender_remark = str(getattr(msg, "sender_remark", "") or sender)
            raw_id = getattr(msg, "id", None) or getattr(msg, "hash", None)

            # First version: ignore system/time/note and non-text messages
            if msg_attr not in {"friend", "self"}:
                return
            if msg_type != "text":
                self.logger.info("Skipped non-text message (%s) in [%s]", msg_type, chat_name)
                return

            is_self = msg_attr == "self"
            if is_self:
                return

            # Extra whitelist guard: chat_name must be whitelisted
            if chat_name not in self.cfg.all_allowed_chats:
                return

            payload = build_inbound_payload(
                raw_msg_id=raw_id,
                chat_id=chat_name,
                sender_id=sender,
                sender_name=sender_remark,
                is_group=is_group,
                is_self=False,
                msg_type="text",
                content=content,
                bot_aliases=self.cfg.bot_aliases,
            )

            with self._seen_lock:
                if payload["message_id"] in self._seen_local_ids:
                    return
                self._seen_local_ids.add(payload["message_id"])
                if len(self._seen_local_ids) > 5000:
                    self._seen_local_ids.clear()

            self.logger.info(
                "Inbound WeChat -> chat=%s | group=%s | sender=%s | mentioned=%s | msg_id=%s | text=%s",
                chat_name,
                is_group,
                sender,
                payload["mentioned"],
                payload["message_id"],
                payload["content"][:60],
            )
            self._post_to_bot_webhook(payload)
        except Exception as exc:
            self.logger.exception("Error handling incoming wxauto4 message in [%s]: %s", chat_name, exc)

    def _post_to_bot_webhook(self, payload: dict[str, Any]) -> None:
        headers = {"Content-Type": "application/json"}
        if self.cfg.gateway_shared_token:
            headers["X-Gateway-Token"] = self.cfg.gateway_shared_token
        try:
            with httpx.Client(timeout=5.0) as client:
                resp = client.post(self.cfg.bot_webhook_url, headers=headers, json=payload)
                if resp.status_code != 200:
                    self.logger.error(
                        "Bot webhook returned HTTP %d: %s", resp.status_code, resp.text[:200]
                    )
        except Exception as exc:
            self.logger.error("Failed forwarding message to bot webhook %s: %s", self.cfg.bot_webhook_url, exc)


def make_http_handler(
    cfg: WxAutoBridgeConfig,
    wx_manager: WxAutoClientManager,
    dedup_store: BridgeSendDedupStore,
    logger: logging.Logger,
    dry_run: bool,
) -> type[BaseHTTPRequestHandler]:
    class BridgeHTTPHandler(BaseHTTPRequestHandler):
        def _write_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.split("?", 1)[0].rstrip("/") == "/health":
                self._write_json(
                    200,
                    {
                        "ok": True,
                        "gateway": "wxauto4-bridge",
                        "dry_run": dry_run,
                        "wechat_online": True if dry_run else wx_manager.is_online(),
                        "private_whitelist": cfg.private_whitelist,
                        "group_whitelist": cfg.group_whitelist,
                    },
                )
                return
            self._write_json(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path.split("?", 1)[0].rstrip("/") != "/send":
                self._write_json(404, {"ok": False, "error": "not found"})
                return

            if cfg.bridge_token:
                auth = self.headers.get("Authorization", "").strip()
                parts = auth.split(None, 1)
                provided = parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else ""
                if not provided or not hmac.compare_digest(provided, cfg.bridge_token):
                    self._write_json(401, {"ok": False, "error": "unauthorized"})
                    return

            try:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception as exc:
                self._write_json(400, {"ok": False, "error": f"invalid json: {exc}"})
                return

            request_id = str(payload.get("request_id") or "").strip()
            to_chat_id = str(payload.get("to_chat_id") or "").strip()
            msg_type = str(payload.get("type") or "text").strip().lower()
            content = str(payload.get("content") or "").strip()
            reply_to = payload.get("reply_to_message_id")

            if not to_chat_id or not content:
                self._write_json(400, {"ok": False, "error": "to_chat_id and content are required"})
                return

            if msg_type != "text":
                self._write_json(400, {"ok": False, "error": f"v1 bridge only supports text, got {msg_type}"})
                return

            if cfg.all_allowed_chats and to_chat_id not in cfg.all_allowed_chats:
                logger.warning("Blocked outbound send to non-whitelisted target: %s", to_chat_id)
                self._write_json(403, {"ok": False, "error": f"target '{to_chat_id}' is not in whitelist"})
                return

            # Idempotency check by request_id
            if request_id:
                existing_id = dedup_store.get_sent(request_id)
                if existing_id:
                    logger.info("Idempotent /send hit for request_id=%s -> %s", request_id, existing_id)
                    self._write_json(200, {"ok": True, "message_id": existing_id, "dedup": True})
                    return

            if reply_to:
                logger.info("Ignoring reply_to_message_id=%s (PC bridge sends direct text)", reply_to)

            try:
                if dry_run:
                    gw_msg_id = f"dryrun_{request_id or int(time.time() * 1000)}"
                    logger.info("[DRY-RUN] Outbound -> to=%s | content=%s", to_chat_id, content)
                else:
                    gw_msg_id = wx_manager.send_text(to_chat_id, content)
                if request_id:
                    dedup_store.mark_sent(request_id, to_chat_id, gw_msg_id)
                self._write_json(200, {"ok": True, "message_id": gw_msg_id})
            except Exception as exc:
                logger.exception("Failed sending message to %s: %s", to_chat_id, exc)
                self._write_json(500, {"ok": False, "error": str(exc)})

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
            return

    return BridgeHTTPHandler


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Standalone Windows wxauto4 WeChat bridge")
    parser.add_argument("--allow", action="append", default=[], help="Whitelist private chat nickname/remark")
    parser.add_argument("--group", action="append", default=[], help="Whitelist group chat name")
    parser.add_argument("--dry-run", action="store_true", help="Start HTTP /health and /send without attaching WeChat UI")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    cfg = WxAutoBridgeConfig.from_env()
    if args.allow:
        cfg.private_whitelist = sorted(set(cfg.private_whitelist + [x.strip() for x in args.allow if x.strip()]))
    if args.group:
        cfg.group_whitelist = sorted(set(cfg.group_whitelist + [x.strip() for x in args.group if x.strip()]))

    logger = _setup_bridge_logger(cfg.log_file)

    if not cfg.all_allowed_chats and not args.dry_run:
        print(
            "[安全拦截] 请先配置白名单，避免把机器人开放给所有好友/群聊！\n"
            "方式 1：在 .env 中填写 WXAUTO_PRIVATE_WHITELIST=你的大号昵称或备注 和 WXAUTO_GROUP_WHITELIST=测试群名\n"
            "方式 2：命令行传参，例如：.venv\\Scripts\\python.exe wxauto_bridge.py --allow 你的大号 --group 测试群"
        )
        return 1

    dedup_store = BridgeSendDedupStore(cfg.db_path)
    wx_manager = WxAutoClientManager(cfg, logger)
    handler_cls = make_http_handler(cfg, wx_manager, dedup_store, logger, dry_run=args.dry_run)
    httpd = ThreadingHTTPServer((cfg.bridge_host, cfg.bridge_port), handler_cls)

    logger.info(
        "wxauto4 bridge starting on http://%s:%d | bot_webhook=%s | private=%s | group=%s",
        cfg.bridge_host,
        cfg.bridge_port,
        cfg.bot_webhook_url,
        cfg.private_whitelist,
        cfg.group_whitelist,
    )

    try:
        wx_manager.start(dry_run=args.dry_run)
        httpd.serve_forever()
    except KeyboardInterrupt:
        logger.info("Stopping wxauto4 bridge...")
    finally:
        wx_manager.stop()
        httpd.shutdown()
        dedup_store.close()
    return 0


if __name__ == "__main__":
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stderr.reconfigure(encoding="utf-8")
        except Exception:
            pass
    raise SystemExit(main())
