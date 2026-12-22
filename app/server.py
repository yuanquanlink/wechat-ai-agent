from __future__ import annotations

import hmac
import json
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.adapter import StandardGatewayAdapter
from app.bridge import IncomingMessage, WeChatBridge, generate_msg_id
from app.config import Settings, load_settings
from app.llm import LLMBrain
from app.logger import setup_logger
from app.memory import MemoryStore
from app.persona import PersonaLoader


STATIC_DIR = Path(__file__).resolve().parent / "static"


class ChatRequest(BaseModel):
    user_id: str = Field(default="wx_user_001", min_length=1)
    content: str = Field(default="")
    burst_messages: list[str] | None = None
    msg_id: str | None = None
    chat_type: str = Field(default="private")
    group_id: str = Field(default="")
    sender_name: str = Field(default="")
    is_mentioned: bool = Field(default=False)


class PersonaUpdate(BaseModel):
    content: str = Field(min_length=1)


class MemoryCreate(BaseModel):
    fact: str = Field(min_length=1)
    importance: int = Field(default=3, ge=1, le=5)


def create_app(custom_settings: Settings | None = None) -> FastAPI:
    settings = custom_settings or load_settings()
    logger = setup_logger("wechat_bot.server", settings.log_level, settings.log_file)
    persona = PersonaLoader(settings.persona_file)
    memory = MemoryStore(settings.db_path)
    brain = LLMBrain(settings, persona, memory, logger)
    bridge = WeChatBridge(settings, memory, brain, logger)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        logger.info(
            "WeChat AI Bot server starting | mode=%s | model=%s | db=%s",
            "mock" if (settings.mock_llm or not settings.llm_api_key) else "real",
            settings.llm_model,
            settings.db_path,
        )
        try:
            recovered = await bridge.recover_pending_inbound()
            if recovered:
                logger.info("Recovered %d unfinished inbound message(s) from SQLite inbox.", recovered)
        except Exception as exc:
            logger.exception("Error during startup inbound recovery: %s", exc)
        yield
        await bridge.flush_all_queues()
        bridge.close()
        memory.close()
        logger.info("WeChat AI Bot server stopped cleanly.")

    app = FastAPI(title="微信 AI 机器人 MVP 控制台", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.logger = logger
    app.state.persona = persona
    app.state.memory = memory
    app.state.brain = brain
    app.state.bridge = bridge

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        index_file = STATIC_DIR / "index.html"
        if not index_file.exists():
            return HTMLResponse("<h1>WeChat AI Bot MVP</h1><p>Static UI missing.</p>")
        return HTMLResponse(index_file.read_text(encoding="utf-8"))

    @app.get("/health")
    async def health() -> dict[str, Any]:
        is_mock = settings.mock_llm or not settings.llm_api_key
        return {
            "ok": True,
            "status": "ok",
            "bot_name": settings.bot_name,
            "mode": "mock" if is_mock else "real",
            "model": settings.llm_model,
            "base_url": settings.llm_base_url,
            "verify_signature": settings.verify_signature,
            "admin_auth_required": bool(settings.admin_api_token),
            "debounce_seconds": settings.debounce_seconds,
        }

    # ---------- Webhook Endpoint (Layer 3) ----------

    @app.get("/webhook/wechat")
    async def wechat_webhook_verify(
        signature: str | None = Query(default=None),
        timestamp: str | None = Query(default=None),
        nonce: str | None = Query(default=None),
        echostr: str = Query(default="ok"),
    ) -> PlainTextResponse:
        if not bridge.verify_wechat_query_signature(signature, timestamp, nonce):
            raise HTTPException(status_code=401, detail="Invalid webhook query signature")
        return PlainTextResponse(echostr)

    @app.post("/webhook/wechat")
    async def wechat_webhook_receive(
        request: Request,
        x_gateway_token: str | None = Header(default=None),
        x_webhook_signature: str | None = Header(default=None),
        signature: str | None = Query(default=None),
        timestamp: str | None = Query(default=None),
        nonce: str | None = Query(default=None),
    ) -> dict[str, Any]:
        raw_body = await request.body()
        expected_gw_token = settings.gateway_shared_token or settings.webhook_secret

        sig_ok = False
        if not settings.verify_signature or (not expected_gw_token and not settings.webhook_secret):
            sig_ok = True
        elif x_gateway_token is not None:
            sig_ok = StandardGatewayAdapter.verify_gateway_token(x_gateway_token, expected_gw_token)
        elif x_webhook_signature is not None:
            sig_ok = bridge.verify_hmac_signature(raw_body, x_webhook_signature)
        elif signature and timestamp and nonce:
            sig_ok = bridge.verify_wechat_query_signature(signature, timestamp, nonce)

        if not sig_ok:
            logger.warning("Webhook authentication failed from %s", request.client)
            raise HTTPException(status_code=401, detail="Invalid webhook signature or gateway token")

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}") from exc

        if StandardGatewayAdapter.is_gateway_payload(payload) or x_gateway_token is not None:
            parsed = StandardGatewayAdapter.parse_inbound(payload)
            if parsed.message is None:
                logger.info(
                    "Gateway inbound ignored (%s): message_id=%s",
                    parsed.ignored_reason,
                    payload.get("message_id", ""),
                )
                return {"ok": True}
            await bridge.enqueue_webhook_message(parsed.message, force_async=True)
            return {"ok": True}

        msg_id = str(payload.get("msg_id") or payload.get("MsgId") or generate_msg_id("wh"))
        user_id = str(payload.get("user_id") or payload.get("from_user") or payload.get("FromUserName") or "wx_unknown")
        content = str(payload.get("content") or payload.get("text") or payload.get("Content") or "").strip()
        if not content:
            return {"accepted": True, "ignored": True, "reason": "empty_content"}

        msg = IncomingMessage(
            msg_id=msg_id,
            user_id=user_id,
            content=content,
            chat_type=str(payload.get("chat_type", "private")),
            group_id=str(payload.get("group_id", "")),
            sender_name=str(payload.get("sender_name", "")),
            is_mentioned=bool(payload.get("is_mentioned", False)),
            raw=payload,
        )
        return await bridge.enqueue_webhook_message(msg)

    # ---------- Web Console APIs (Protected by ADMIN_API_TOKEN) ----------

    async def require_admin_token(
        authorization: str | None = Header(default=None),
        x_admin_token: str | None = Header(default=None),
    ) -> None:
        expected = settings.admin_api_token
        if not expected:
            return
        provided = (x_admin_token or "").strip()
        if not provided and authorization:
            parts = authorization.strip().split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                provided = parts[1].strip()
        if not provided or not hmac.compare_digest(provided, expected):
            logger.warning("Unauthorized /api access attempt blocked")
            raise HTTPException(status_code=401, detail="Invalid or missing admin API token")

    api_router = APIRouter(prefix="/api", dependencies=[Depends(require_admin_token)])

    @api_router.post("/chat")
    async def api_chat(req: ChatRequest) -> dict[str, Any]:
        if req.burst_messages:
            lines = [item.strip() for item in req.burst_messages if item.strip()]
            if not lines:
                raise HTTPException(status_code=400, detail="burst_messages cannot be empty")
            merged = "\n".join(lines)
            msg = IncomingMessage(
                msg_id=req.msg_id or generate_msg_id("burst"),
                user_id=req.user_id,
                content=merged,
                chat_type=req.chat_type,
                group_id=req.group_id,
                sender_name=req.sender_name or req.user_id,
                is_mentioned=req.is_mentioned,
            )
        else:
            if not req.content.strip():
                raise HTTPException(status_code=400, detail="content cannot be empty")
            msg = IncomingMessage(
                msg_id=req.msg_id or generate_msg_id("web"),
                user_id=req.user_id,
                content=req.content.strip(),
                chat_type=req.chat_type,
                group_id=req.group_id,
                sender_name=req.sender_name or req.user_id,
                is_mentioned=req.is_mentioned,
            )

        record = await bridge.process_immediate(msg)
        return asdict(record)

    @api_router.get("/deliveries")
    async def api_deliveries() -> dict[str, Any]:
        return {"items": [asdict(d) for d in reversed(bridge.recent_deliveries[-30:])]}

    @api_router.get("/users")
    async def api_users() -> dict[str, Any]:
        return {"users": memory.list_users()}

    @api_router.get("/users/{user_id}")
    async def api_user_detail(user_id: str) -> dict[str, Any]:
        profile = memory.get_user_profile(user_id)
        recent = memory.get_recent_messages(user_id, turns_limit=settings.recent_turns_limit)
        memories = memory.list_long_term_memories(user_id, limit=50)
        return {
            "profile": profile,
            "recent_messages": recent,
            "long_term_memories": memories,
        }

    @api_router.post("/users/{user_id}/memories")
    async def api_add_memory(user_id: str, body: MemoryCreate) -> dict[str, Any]:
        added = memory.add_long_term_memory(user_id, body.fact, importance=body.importance)
        return {"added": added, "fact": body.fact}

    @api_router.delete("/users/{user_id}")
    async def api_clear_user(user_id: str) -> dict[str, Any]:
        memory.clear_user_data(user_id)
        return {"cleared": True, "user_id": user_id}

    @api_router.get("/persona")
    async def api_get_persona() -> dict[str, Any]:
        return {"path": str(settings.persona_file), "content": persona.load()}

    @api_router.put("/persona")
    async def api_update_persona(body: PersonaUpdate) -> dict[str, Any]:
        saved = persona.save(body.content)
        logger.info("Persona updated via Web UI (%d chars)", len(saved))
        return {"saved": True, "content": saved}

    @api_router.get("/gateway/health")
    async def api_gateway_health() -> dict[str, Any]:
        health_url = StandardGatewayAdapter.derive_health_url(
            settings.wechat_bridge_send_url,
            settings.wechat_gateway_health_url,
        )
        return await StandardGatewayAdapter.probe_gateway_health(
            health_url,
            token=settings.wechat_bridge_token,
        )

    @api_router.get("/logs")
    async def api_logs(lines: int = Query(default=60, ge=1, le=300)) -> dict[str, Any]:
        if not settings.log_file.exists():
            return {"lines": []}
        text = settings.log_file.read_text(encoding="utf-8", errors="replace")
        all_lines = text.splitlines()
        return {"lines": all_lines[-lines:]}

    app.include_router(api_router)

    return app


app = create_app()
