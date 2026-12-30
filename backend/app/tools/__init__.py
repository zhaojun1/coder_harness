from typing import TYPE_CHECKING

from app.tools.base import (
    ReadTracker,
    Risk,
    Tool,
    ToolContext,
    ToolDefinition,
    ToolOutput,
    truncate_text,
)
from app.tools.compact import CompactTool
from app.tools.files import EditFileTool, ReadFileTool, WriteFileTool
from app.tools.registry import ToolRegistry
from app.tools.search import GlobTool, GrepTool
from app.tools.shell import BashTool
from app.tools.subagent import SubagentTool
from app.tools.todo import TodoWriteTool

if TYPE_CHECKING:
    from app.context.skills import SkillLibrary

__all__ = [
    "BashTool",
    "CompactTool",
    "EditFileTool",
    "GlobTool",
    "GrepTool",
    "ReadFileTool",
    "ReadTracker",
    "Risk",
    "SubagentTool",
    "TodoWriteTool",
    "Tool",
    "ToolContext",
    "ToolDefinition",
    "ToolOutput",
    "ToolRegistry",
    "WriteFileTool",
    "build_default_registry",
    "truncate_text",
]


def build_default_registry(
    skills: "SkillLibrary | None" = None,
    *,
    max_loaded: int = 5,
    max_tokens: int = 4000,
) -> ToolRegistry:
    # 延迟导入：skills 依赖 prompt，而 prompt 依赖 tools.base，顶层互引会成环
    from app.tools.skill import ReadSkillTool

    registry = ToolRegistry()
    for tool in (
        ReadFileTool(),
        WriteFileTool(),
        EditFileTool(),
        GlobTool(),
        GrepTool(),
        BashTool(),
        TodoWriteTool(),
        CompactTool(),
        ReadSkillTool(skills, max_loaded=max_loaded, max_tokens=max_tokens),
        SubagentTool(),
    ):
        registry.register(tool)
    return registry
