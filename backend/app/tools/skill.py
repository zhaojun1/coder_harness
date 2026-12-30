"""read_skill 工具（F-30）：按名称读取技能正文；提示词里只有技能索引。"""

from __future__ import annotations

from typing import Any

from app.context.skills import SkillLibrary, skill_tokens
from app.tools.base import ToolContext, ToolDefinition, ToolOutput


class ReadSkillTool:
    name = "read_skill"
    risk = "readonly"

    def __init__(
        self,
        library: SkillLibrary | None = None,
        *,
        max_loaded: int = 5,
        max_tokens: int = 4000,
    ) -> None:
        self._library = library or SkillLibrary.empty()
        self._max_loaded = max_loaded
        self._max_tokens = max_tokens

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=(
                "按名称读取一个技能（skill）的完整说明。系统提示词的“可用技能”里只有名称与一句话，"
                "需要按某项技能的流程做事时再调用它加载正文；未知名称会列出可用技能。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "可用技能索引里的技能名称",
                    }
                },
                "required": ["name"],
            },
            risk=self.risk,
        )

    async def execute(self, ctx: ToolContext, args: dict[str, Any]) -> ToolOutput:
        name = str(args.get("name") or "").strip()
        if not name:
            return ToolOutput(ok=False, text="技能名称不能为空")
        skill = self._library.get(name)
        if skill is None:
            available = "、".join(self._library.names()) or "（无）"
            return ToolOutput(ok=False, text=f"未知技能 {name}，可用：{available}")
        tokens = skill_tokens(skill.content)
        already_loaded = name in ctx.loaded_skills
        if not already_loaded:
            if self._max_loaded > 0 and len(ctx.loaded_skills) >= self._max_loaded:
                return ToolOutput(
                    ok=False,
                    text=(
                        f"已加载技能数量达到上限（{self._max_loaded}），"
                        f"无法继续加载 {name}"
                    ),
                )
            if (
                self._max_tokens > 0
                and ctx.loaded_skill_tokens + tokens > self._max_tokens
            ):
                return ToolOutput(
                    ok=False,
                    text=(
                        f"技能正文将超出上下文预算（已用 {ctx.loaded_skill_tokens} / "
                        f"{self._max_tokens} token），无法加载 {name}"
                    ),
                )
        return ToolOutput(
            ok=True,
            text=skill.content,
            meta={
                "skill": name,
                "tokens": tokens,
                "newly_loaded": not already_loaded,
            },
        )
