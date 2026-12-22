from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import Settings
from app.memory import MemoryStore
from app.persona import PersonaLoader
from app.tools import TOOL_SCHEMAS, ToolRunner, detect_math_expression


@dataclass
class BrainResult:
    reply: str
    used_mock: bool
    used_tools: list[str]
    recalled_memories: list[str]
    saved_memories: list[str]
    attempts: int


class LLMBrain:
    """Layer 2 Brain: builds persona + recent turns + keyword memory context and calls OpenAI-compatible API with retries."""

    def __init__(
        self,
        settings: Settings,
        persona_loader: PersonaLoader,
        memory: MemoryStore,
        logger: Any,
    ) -> None:
        self.settings = settings
        self.persona_loader = persona_loader
        self.memory = memory
        self.logger = logger
        self.tools = ToolRunner(memory, logger)

    def _build_system_prompt(self, user_id: str, query: str) -> tuple[str, list[str]]:
        persona_text = self.persona_loader.load()
        profile = self.memory.get_user_profile(user_id)
        memories = self.memory.search_memories(user_id, query, top_k=self.settings.memory_top_k)
        recalled = [m["fact"] for m in memories]

        parts = [
            persona_text,
            "\n---\n## 运行时对话要求（Layer 5 活人感）",
            "- 现在是在微信里和对方聊天，回复自然、口语化、有分寸，不要使用 Markdown 标题或冗长列表。",
            "- 回复篇幅尽量跟对方输入长度匹配，不要每句话都用反问句结尾。",
            "- 遇到实时事实、算术、链接读取或记忆保存需求，优先调用工具核实，不要编造。",
        ]
        if profile.get("display_name"):
            parts.append(f"- 对方微信昵称/备注：{profile['display_name']}")
        if profile.get("summary"):
            parts.append(f"\n## 历史对话摘要\n{profile['summary']}")
        if recalled:
            parts.append("\n## 与当前话题相关的长期记忆\n" + "\n".join(f"- {f}" for f in recalled))

        return "\n".join(parts), recalled

    async def generate_reply(self, user_id: str, user_text: str, msg_id: str | None = None) -> BrainResult:
        # 1. Extract lightweight long-term facts from user input
        saved_memories = self.memory.extract_memories_from_turn(user_id, user_text)

        # 2. Fetch recent turns BEFORE appending the current turn so messages array stays clean
        recent_rows = self.memory.get_recent_messages(user_id, turns_limit=self.settings.recent_turns_limit)
        system_prompt, recalled = self._build_system_prompt(user_id, user_text)

        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for row in recent_rows:
            if row["role"] in {"user", "assistant"}:
                messages.append({"role": row["role"], "content": row["content"]})
        messages.append({"role": "user", "content": user_text})

        # 3. Record user turn in SQLite
        self.memory.add_message(user_id, "user", user_text, msg_id=msg_id)

        used_tools: list[str] = []
        attempts = 1
        use_mock = self.settings.mock_llm or not self.settings.llm_api_key

        if use_mock:
            if not self.settings.mock_llm and not self.settings.llm_api_key:
                self.logger.warning("MOCK_LLM=false 但未配置 LLM_API_KEY，自动降级为本地 Mock 模式。")
            reply, used_tools = await self._mock_reply(user_id, user_text, recalled, saved_memories)
        else:
            reply, used_tools, attempts = await self._call_openai_compatible_with_retry(messages, user_id)

        # 4. Save assistant reply & refresh rolling summary if needed
        self.memory.add_message(user_id, "assistant", reply)
        self.memory.refresh_compact_summary(user_id, keep_recent_turns=self.settings.recent_turns_limit)

        return BrainResult(
            reply=reply,
            used_mock=use_mock,
            used_tools=used_tools,
            recalled_memories=recalled,
            saved_memories=saved_memories,
            attempts=attempts,
        )

    async def _call_openai_compatible_with_retry(
        self, messages: list[dict[str, Any]], user_id: str
    ) -> tuple[str, list[str], int]:
        url = f"{self.settings.llm_base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.llm_api_key}",
            "Content-Type": "application/json",
        }
        used_tools: list[str] = []
        working_messages = list(messages)
        attempts_total = 0

        for _round in range(4):
            payload: dict[str, Any] = {
                "model": self.settings.llm_model,
                "messages": working_messages,
                "temperature": self.settings.llm_temperature,
                "tools": TOOL_SCHEMAS,
                "tool_choice": "auto",
            }
            data = await self._post_with_retry(url, headers, payload)
            attempts_total += data.pop("_attempts", 1)

            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            tool_calls = msg.get("tool_calls") or []

            if not tool_calls:
                content = (msg.get("content") or "").strip()
                return content or "刚刚信号晃了一下，你再说一遍？", used_tools, attempts_total

            working_messages.append(
                {
                    "role": "assistant",
                    "content": msg.get("content") or "",
                    "tool_calls": tool_calls,
                }
            )
            for tc in tool_calls:
                fn = tc.get("function") or {}
                name = fn.get("name", "")
                raw_args = fn.get("arguments", "{}")
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except json.JSONDecodeError:
                    parsed_args = {}
                used_tools.append(name)
                tool_output = await self.tools.execute(name, parsed_args, user_id)
                working_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.get("id", name),
                        "content": tool_output,
                    }
                )

        return "刚才查资料绕了点弯，你再提示我一句想要哪部分结果？", used_tools, max(1, attempts_total)

    async def _post_with_retry(
        self, url: str, headers: dict[str, str], payload: dict[str, Any]
    ) -> dict[str, Any]:
        last_error: Exception | None = None
        max_retries = self.settings.llm_max_retries
        async with httpx.AsyncClient(timeout=self.settings.llm_timeout_seconds) as client:
            for attempt in range(1, max_retries + 1):
                try:
                    resp = await client.post(url, headers=headers, json=payload)
                    if resp.status_code in {429, 500, 502, 503, 504}:
                        raise httpx.HTTPStatusError(
                            f"Transient HTTP {resp.status_code}: {resp.text[:200]}",
                            request=resp.request,
                            response=resp,
                        )
                    resp.raise_for_status()
                    data = resp.json()
                    data["_attempts"] = attempt
                    return data
                except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
                    last_error = exc
                    self.logger.warning(
                        "LLM API attempt %d/%d failed: %s", attempt, max_retries, exc
                    )
                    if attempt < max_retries:
                        await asyncio.sleep(min(4.0, 0.6 * (2 ** (attempt - 1))))

        raise RuntimeError(f"LLM API failed after {max_retries} attempts: {last_error}")

    async def _mock_reply(
        self,
        user_id: str,
        user_text: str,
        recalled: list[str],
        saved_memories: list[str],
    ) -> tuple[str, list[str]]:
        """Local mock responder aligned with personal.md for offline CLI/Web testing."""
        text = user_text.strip()
        lower = text.lower()
        used_tools: list[str] = []

        # Tool checks first (Layer 4)
        url_match = re.search(r"https?://[^\s]+", text)
        if url_match:
            used_tools.append("fetch_url_summary")
            summary = await self.tools.execute("fetch_url_summary", {"url": url_match.group(0)}, user_id)
            return f"帮你瞄了一眼这个链接：\n{summary}", used_tools

        if any(k in text for k in ["几点", "几号", "星期几", "今天日期", "现在时间"]):
            used_tools.append("get_current_datetime")
            now_str = await self.tools.execute("get_current_datetime", {}, user_id)
            return f"现在是 {now_str}。", used_tools

        math_expr = detect_math_expression(text)
        if math_expr:
            used_tools.append("calculate_math")
            calc_res = await self.tools.execute("calculate_math", {"expression": math_expr}, user_id)
            return f"算出来了，{calc_res}。", used_tools

        if saved_memories:
            return f"收到，这个我记下了：{saved_memories[0]}。", used_tools

        if any(k in text for k in ["记得", "我喜欢", "我不吃", "我叫啥", "我是谁", "我在哪"]):
            used_tools.append("recall_memory")
            if recalled:
                return f"记得呀，之前聊过：{ '；'.join(recalled[:2]) }。", used_tools
            return "这块你还没跟我细说过呢，现在告诉我，我就记进小本本里。", used_tools

        # Layer 1 & 5 persona examples
        if any(k in text for k in ["傻", "笨", "人工智障", "真菜"]):
            return "喂，刚热身呢，给你个机会重新组织语言哈哈。说吧啥事儿？", used_tools

        if any(k in text for k in ["上线", "搞定", "成了", "开心", "中奖", "升职"]):
            return "牛啊！辛苦半天总算熬出头了，今晚赶紧整点好吃的犒劳下自己。", used_tools

        if any(k in text for k in ["余票", "天气", "股价", "多少钱", "最新消息"]):
            return "这种实时变动的数据我现在手头没有联网接口，得你自己刷一下官方页面才准，可不敢瞎给你拍胸脯。", used_tools

        if any(k in text for k in ["不对", "记错了", "不是这样", "搞错了"]):
            return "收到收到，我的锅，马上把这块印象改过来，你说准的那个版本我记着。", used_tools

        if text in {"在吗", "你好", "hi", "hello", "哈喽", "早", "晚上好"} or lower in {"hi", "hello"}:
            return f"在的，刚把消息顺手理了一遍。找我闲聊还是有啥正事要办？", used_tools

        if "\n" in text:
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            mem_hint = f"（顺带一提，我记得你提过「{recalled[0]}」）" if recalled else ""
            return f"刚看你连发了 {len(lines)} 条，我合在一起接啦：主要就是「{lines[-1]}」这块对吧？{mem_hint}目前还是 Mock 本地模式，配置好 Key 就能直接接真大模型深聊。", used_tools

        if len(text) <= 8:
            return f"听着呢，「{text}」后面还有下文不？", used_tools

        mem_note = f" 对了，结合你之前提过的「{recalled[0]}」，" if recalled else ""
        return f"明白你的意思了。{mem_note}「{text[:28]}{'...' if len(text) > 28 else ''}」这事咱可以一步步捋，不过我现在跑在本地 Mock 模式里，主要帮你验证记忆、去重和对话链路；等你在 .env 填好 API Key 并把 MOCK_LLM 改成 false，就能切到真大模型啦。", used_tools
