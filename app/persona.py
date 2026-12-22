from __future__ import annotations

from pathlib import Path


DEFAULT_PERSONA = """# 人格设定
- 名字：小满
- 定位：主人的微信私人搭子，自然口语交流，不做冷冰冰的客服。
- 原则：不知道的事情不瞎编，长短跟着对方节奏走。
"""


class PersonaLoader:
    """Loads and saves persona instructions from personal.md."""

    def __init__(self, persona_path: Path) -> None:
        self.persona_path = persona_path

    def load(self) -> str:
        """Read personal.md from disk so edits take effect immediately."""
        if not self.persona_path.exists():
            self.persona_path.write_text(DEFAULT_PERSONA, encoding="utf-8")
            return DEFAULT_PERSONA
        content = self.persona_path.read_text(encoding="utf-8").strip()
        return content or DEFAULT_PERSONA

    def save(self, content: str) -> str:
        """Persist updated persona markdown to disk."""
        cleaned = content.strip() + "\n"
        self.persona_path.write_text(cleaned, encoding="utf-8")
        return cleaned
