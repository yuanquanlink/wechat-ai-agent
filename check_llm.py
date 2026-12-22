from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

from app.config import load_settings
from app.llm import LLMBrain
from app.logger import setup_logger
from app.memory import MemoryStore
from app.persona import PersonaLoader


async def main() -> int:
    settings = load_settings()
    print(f"Base URL : {settings.llm_base_url}")
    print(f"Model    : {settings.llm_model}")
    print(f"MOCK_LLM : {settings.mock_llm}")

    if settings.mock_llm:
        print("\n[提示] 当前 .env 中 MOCK_LLM=true，请先改为 MOCK_LLM=false。")
        return 1
    if not settings.llm_api_key or settings.llm_api_key == "your-api-key-here":
        print("\n[提示] 尚未在 .env 中填写有效的 LLM_API_KEY，请填入后再运行本脚本。")
        return 1

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_db = Path(tmp_dir) / "check_llm.db"
        logger = setup_logger("wechat_bot.check", "INFO")
        persona = PersonaLoader(settings.persona_file)
        memory = MemoryStore(tmp_db)
        brain = LLMBrain(settings, persona, memory, logger)
        try:
            print("\n正在发送测试消息（含时间工具与算术工具调用测试）...")
            res = await brain.generate_reply(
                "check_user",
                "你好呀，帮我看看现在几点了，再算一下 128 * 15 等于多少？",
            )
            print(f"\n连接成功! (attempts={res.attempts}, used_mock={res.used_mock})")
            print(f"触发工具: {res.used_tools or '无'}")
            print(f"机器人回复:\n{res.reply}")
            return 0
        except Exception as exc:
            print(f"\n[失败] 调用大模型接口出错: {exc}")
            return 2
        finally:
            memory.close()


if __name__ == "__main__":
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    raise SystemExit(asyncio.run(main()))
