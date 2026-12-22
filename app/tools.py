from __future__ import annotations

import ast
import operator
import re
from datetime import datetime
from html.parser import HTMLParser
from typing import Any

import httpx

from app.memory import MemoryStore

_BINARY_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def _safe_eval_ast(node: ast.AST) -> float | int:
    if isinstance(node, ast.Expression):
        return _safe_eval_ast(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY_OPS:
        left = _safe_eval_ast(node.left)
        right = _safe_eval_ast(node.right)
        if isinstance(node.op, ast.Pow) and abs(right) > 100:
            raise ValueError("Exponent too large")
        return _BINARY_OPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_safe_eval_ast(node.operand))
    raise ValueError("Unsupported expression")


class _SimpleTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = False
        self.in_title = False
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self._skip = True
        elif tag == "title":
            self.in_title = True

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"}:
            self._skip = False
        elif tag == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        cleaned = " ".join(data.split())
        if not cleaned:
            return
        if self.in_title:
            self.title_parts.append(cleaned)
        else:
            self.text_parts.append(cleaned)


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_current_datetime",
            "description": "获取当前本地日期、星期和时间。当用户询问现在几点、今天几号、星期几时调用。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calculate_math",
            "description": "计算数学表达式，如加减乘除、百分比、幂运算等。",
            "parameters": {
                "type": "object",
                "properties": {
                    "expression": {
                        "type": "string",
                        "description": "要计算的算术表达式，例如 '(3580 / 12)' 或 '199 * 0.85'",
                    }
                },
                "required": ["expression"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "recall_memory",
            "description": "检索当前用户的长期记忆（例如偏好、忌口、约定、个人信息）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "检索关键词",
                    }
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_memory",
            "description": "将用户明确希望记住的偏好、个人信息或重要约定存入长期记忆。",
            "parameters": {
                "type": "object",
                "properties": {
                    "fact": {
                        "type": "string",
                        "description": "要记住的事实内容",
                    }
                },
                "required": ["fact"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_url_summary",
            "description": "读取用户发来的 http/https 网页链接标题和正文摘要。",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "完整的 http 或 https URL",
                    }
                },
                "required": ["url"],
            },
        },
    },
]


class ToolRunner:
    """Layer 4 tool executor shared by both real LLM tool-calling and mock mode."""

    def __init__(self, memory: MemoryStore, logger: Any) -> None:
        self.memory = memory
        self.logger = logger

    async def execute(self, name: str, arguments: dict[str, Any], user_id: str) -> str:
        self.logger.info("Tool call -> %s | user=%s | args=%s", name, user_id, arguments)
        if name == "get_current_datetime":
            now = datetime.now()
            weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
            return f"{now.strftime('%Y-%m-%d %H:%M:%S')} ({weekdays[now.weekday()]})"

        if name == "calculate_math":
            expr = str(arguments.get("expression", "")).strip()
            expr = expr.replace("×", "*").replace("÷", "/").replace("，", "")
            try:
                tree = ast.parse(expr, mode="eval")
                result = _safe_eval_ast(tree)
                if isinstance(result, float):
                    result_str = f"{result:.4f}".rstrip("0").rstrip(".")
                else:
                    result_str = str(result)
                return f"{expr} = {result_str}"
            except Exception as exc:
                return f"计算失败：无法解析表达式 '{expr}' ({exc})"

        if name == "recall_memory":
            query = str(arguments.get("query", "")).strip()
            items = self.memory.search_memories(user_id, query, top_k=5)
            if not items:
                return "未找到相关的长期记忆。"
            return "检索到的长期记忆：\n" + "\n".join(f"- {m['fact']}" for m in items)

        if name == "save_memory":
            fact = str(arguments.get("fact", "")).strip()
            if not fact:
                return "没有提供有效记忆内容。"
            added = self.memory.add_long_term_memory(user_id, fact, importance=3)
            return f"已记住：{fact}" if added else f"这条信息之前已经记过啦：{fact}"

        if name == "fetch_url_summary":
            url = str(arguments.get("url", "")).strip()
            if not (url.startswith("http://") or url.startswith("https://")):
                return "只支持读取 http 或 https 开头的链接。"
            try:
                async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
                    resp = await client.get(url, headers={"User-Agent": "WeChatBotMVP/1.0"})
                    resp.raise_for_status()
                parser = _SimpleTextExtractor()
                parser.feed(resp.text[:80000])
                title = " ".join(parser.title_parts).strip()
                snippet = " ".join(parser.text_parts)[:400].strip()
                return f"标题：{title or '无标题'}\n摘要：{snippet or '页面正文较少或需要登录渲染'}"
            except Exception as exc:
                return f"读取链接失败：{exc}"

        return f"未知工具：{name}"


def detect_math_expression(text: str) -> str | None:
    """Detect simple arithmetic queries in text for mock mode."""
    cleaned = text.replace("除以", "/").replace("乘以", "*").replace("加上", "+").replace("减去", "-")
    cleaned = cleaned.replace("×", "*").replace("÷", "/")
    match = re.search(r"(-?\d+(?:\.\d+)?(?:\s*[+\-*/%]\s*-?\d+(?:\.\d+)?)+)", cleaned)
    return match.group(1).strip() if match else None
