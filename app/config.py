from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent.parent


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: str | None, default: int) -> int:
    try:
        return int(value) if value is not None and value.strip() != "" else default
    except ValueError:
        return default


def _as_float(value: str | None, default: float) -> float:
    try:
        return float(value) if value is not None and value.strip() != "" else default
    except ValueError:
        return default


@dataclass
class Settings:
    mock_llm: bool
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_timeout_seconds: float
    llm_max_retries: int
    llm_temperature: float

    bot_name: str
    bot_aliases: list[str]
    persona_file: Path
    db_path: Path

    log_level: str
    log_file: Path

    webhook_secret: str
    verify_signature: bool

    debounce_seconds: float
    recent_turns_limit: int
    memory_top_k: int

    natural_delay_enabled: bool
    natural_delay_max_seconds: float

    wechat_bridge_send_url: str
    wechat_bridge_token: str
    wechat_send_max_retries: int

    gateway_shared_token: str = ""
    wechat_gateway_health_url: str = ""
    admin_api_token: str = ""

    host: str = "127.0.0.1"
    port: int = 8000


def load_settings(env_path: Path | None = None) -> Settings:
    """Load settings from .env and environment variables."""
    target_env = env_path or (BASE_DIR / ".env")
    if target_env.exists():
        load_dotenv(target_env, override=False)

    persona_raw = os.getenv("PERSONA_FILE", "personal.md")
    persona_path = Path(persona_raw)
    if not persona_path.is_absolute():
        persona_path = BASE_DIR / persona_path

    db_raw = os.getenv("DB_PATH", "data/bot_memory.db")
    db_path = Path(db_raw)
    if not db_path.is_absolute():
        db_path = BASE_DIR / db_path

    log_raw = os.getenv("LOG_FILE", "logs/bot.log")
    log_path = Path(log_raw)
    if not log_path.is_absolute():
        log_path = BASE_DIR / log_path

    bot_name = os.getenv("BOT_NAME", "小满").strip() or "小满"
    aliases_raw = os.getenv("BOT_ALIASES", f"@{bot_name},{bot_name}")
    bot_aliases = [a.strip() for a in aliases_raw.split(",") if a.strip()]

    return Settings(
        mock_llm=_as_bool(os.getenv("MOCK_LLM"), default=True),
        llm_base_url=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/"),
        llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
        llm_model=os.getenv("LLM_MODEL", "gpt-4o-mini").strip(),
        llm_timeout_seconds=_as_float(os.getenv("LLM_TIMEOUT_SECONDS"), 30.0),
        llm_max_retries=max(1, _as_int(os.getenv("LLM_MAX_RETRIES"), 3)),
        llm_temperature=_as_float(os.getenv("LLM_TEMPERATURE"), 0.7),
        bot_name=bot_name,
        bot_aliases=bot_aliases,
        persona_file=persona_path,
        db_path=db_path,
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        log_file=log_path,
        webhook_secret=os.getenv("WEBHOOK_SECRET", "").strip(),
        verify_signature=_as_bool(os.getenv("VERIFY_SIGNATURE"), default=True),
        debounce_seconds=max(0.0, _as_float(os.getenv("DEBOUNCE_SECONDS"), 2.0)),
        recent_turns_limit=max(1, _as_int(os.getenv("RECENT_TURNS_LIMIT"), 6)),
        memory_top_k=max(1, _as_int(os.getenv("MEMORY_TOP_K"), 4)),
        natural_delay_enabled=_as_bool(os.getenv("NATURAL_DELAY_ENABLED"), default=False),
        natural_delay_max_seconds=max(0.0, _as_float(os.getenv("NATURAL_DELAY_MAX_SECONDS"), 2.5)),
        wechat_bridge_send_url=os.getenv("WECHAT_BRIDGE_SEND_URL", "").strip(),
        wechat_bridge_token=os.getenv("WECHAT_BRIDGE_TOKEN", "").strip(),
        wechat_send_max_retries=max(1, _as_int(os.getenv("WECHAT_SEND_MAX_RETRIES"), 3)),
        gateway_shared_token=os.getenv("GATEWAY_SHARED_TOKEN", "").strip(),
        wechat_gateway_health_url=os.getenv("WECHAT_GATEWAY_HEALTH_URL", "").strip(),
        admin_api_token=os.getenv("ADMIN_API_TOKEN", "").strip(),
        host=os.getenv("HOST", "127.0.0.1").strip(),
        port=_as_int(os.getenv("PORT"), 8000),
    )
