from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from app.bridge import IncomingMessage, WeChatBridge, generate_msg_id
from app.config import load_settings
from app.llm import LLMBrain
from app.logger import setup_logger
from app.memory import MemoryStore
from app.persona import PersonaLoader


def print_help() -> None:
    print(
        "\n可用命令：\n"
        "  /user <id>       切换模拟微信号（用于测试多用户隔离记忆）\n"
        "  /memory          查看当前用户的 SQLite 摘要、最近对话和长期记忆\n"
        "  /remember <内容> 手动写入一条长期记忆\n"
        "  /burst           进入连发模式（输入多行，空行结束，模拟用户连发合并回复）\n"
        "  /persona         查看当前 personal.md 人格设定\n"
        "  /reset           清空当前用户的 SQLite 记忆\n"
        "  /help            显示帮助\n"
        "  /quit            退出\n"
    )


async def run_cli() -> None:
    settings = load_settings()
    logger = setup_logger("wechat_bot.cli", settings.log_level, settings.log_file, console_level="WARNING")
    persona = PersonaLoader(settings.persona_file)
    memory = MemoryStore(settings.db_path)
    brain = LLMBrain(settings, persona, memory, logger)
    bridge = WeChatBridge(settings, memory, brain, logger)

    current_user = "cli_user_001"
    mode_label = "本地 Mock 模式" if (settings.mock_llm or not settings.llm_api_key) else f"真实大模型 ({settings.llm_model})"

    print("=" * 56)
    print(f" 微信 AI 机器人 MVP - 命令行对话测试 ({settings.bot_name})")
    print(f" 当前模式: {mode_label}")
    print(f" 人格文件: {settings.persona_file.name} | 记忆库: {settings.db_path}")
    print(" 输入 /help 查看内置命令，直接打字即可开始聊天。")
    print("=" * 56)

    try:
        while True:
            try:
                user_input = input(f"\n[{current_user}] 你: ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n再见！")
                break

            if not user_input:
                continue

            if user_input in {"/quit", "/exit", "quit", "exit"}:
                print("再见！")
                break

            if user_input == "/help":
                print_help()
                continue

            if user_input.startswith("/user "):
                new_user = user_input[len("/user ") :].strip()
                if new_user:
                    current_user = new_user
                    print(f"已切换到用户：{current_user}")
                continue

            if user_input == "/persona":
                print("\n--- personal.md ---\n" + persona.load() + "\n-------------------")
                continue

            if user_input == "/memory":
                profile = memory.get_user_profile(current_user)
                ltm = memory.list_long_term_memories(current_user, limit=10)
                recent = memory.get_recent_messages(current_user, turns_limit=settings.recent_turns_limit)
                print(f"\n--- 用户 {current_user} 记忆状态 ---")
                print(f"总轮数: {profile['turn_count']}")
                print(f"对话摘要: {profile['summary'] or '(暂无)'}")
                print("长期记忆:")
                if ltm:
                    for item in ltm:
                        print(f"  - [{item['importance']}] {item['fact']}")
                else:
                    print("  (暂无)")
                print(f"最近保留消息数: {len(recent)} 条")
                continue

            if user_input.startswith("/remember "):
                fact = user_input[len("/remember ") :].strip()
                if fact:
                    added = memory.add_long_term_memory(current_user, fact, importance=3)
                    print("已写入 SQLite 长期记忆。" if added else "该记忆已存在。")
                continue

            if user_input == "/reset":
                memory.clear_user_data(current_user)
                print(f"已清空 {current_user} 的全部记忆与对话记录。")
                continue

            if user_input == "/burst":
                print("进入连发模式，逐行输入消息，输入空行立即合并发送：")
                lines: list[str] = []
                while True:
                    line = input("  > ").strip()
                    if not line:
                        break
                    lines.append(line)
                if not lines:
                    continue
                user_input = "\n".join(lines)

            msg = IncomingMessage(
                msg_id=generate_msg_id("cli"),
                user_id=current_user,
                content=user_input,
                chat_type="private",
                sender_name=current_user,
            )
            result = await bridge.process_immediate(msg)
            meta_tags: list[str] = []
            if result.used_tools:
                meta_tags.append(f"工具: {', '.join(result.used_tools)}")
            if result.saved_memories:
                meta_tags.append(f"新记忆: {', '.join(result.saved_memories)}")
            if result.recalled_memories:
                meta_tags.append(f"命中记忆: {len(result.recalled_memories)}条")
            meta_suffix = f"  [{' | '.join(meta_tags)}]" if meta_tags else ""
            print(f"{settings.bot_name}: {result.reply}{meta_suffix}")
    finally:
        memory.close()


if __name__ == "__main__":
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stdin.reconfigure(encoding="utf-8")
        except Exception:
            pass
    asyncio.run(run_cli())
