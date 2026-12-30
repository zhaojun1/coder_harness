"""系统提示词组装（F-61，ADR-10）。

稳定前缀与动态后缀严格分离：前缀在一次会话内不得因无关原因变化（否则 prompt cache 失效），
改动前缀必须升 PROMPT_VERSION —— 单测用黄金哈希把这条约束变成会失败的检查，
否则指标变化无法归因到具体版本。
"""

from __future__ import annotations

import hashlib
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from app.tools.base import ToolDefinition

PROMPT_VERSION = "5"

_RISK_LABEL = {
    "readonly": "只读",
    "workspace_write": "写工作区",
    "high_risk": "高危",
}

_ROLE = """
你是一个在受控工作区里工作的编码 Agent。你通过工具读代码、查代码、改代码、跑命令，
每一步都基于工具返回的真实结果，不凭空猜测文件内容或命令输出。
"""

_WORKSPACE = """
所有工具的 path 参数都相对工作区根目录，不写绝对路径，也不用 .. 越出工作区。
越界或命中只读保护名单的访问会被拒绝；收到拒绝请换方案，不要绕过去。
"""

_SAFETY = """
- 只能通过工具访问工作区，不直接读宿主环境。
- 工具被拦截或失败时先读懂原因再决定下一步，不用等价命令绕过限制。
- 不把密钥、令牌写进文件或回复。
"""

_OUTPUT = """
- 先定位再动手：glob 找文件 → grep 找行 → read_file 读范围，然后才改。
- 改文件前必须先 read_file；edit_file 的 old_string 必须与文件内容完全一致。
- 用中文回答，结论先行，给出依据（文件路径 + 行号）。
- 工具失败不等于任务失败：读懂失败原因后换方案，或说明卡在哪里。
"""


@dataclass(frozen=True)
class SkillIndex:
    """skills 索引项：只放名称 + 一句话（≤ 100 字符），正文由 F-30 按需加载。"""

    name: str
    description: str


@dataclass(frozen=True)
class DynamicState:
    """每轮都会变的状态；只进动态后缀，不污染稳定前缀。"""

    steps_used: int = 0
    max_steps: int = 50
    budget_remaining_ratio: float | None = None
    reminders: tuple[str, ...] = ()
    todos: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True)
class SystemPrompt:
    version: str
    stable: str
    dynamic: str

    @property
    def stable_sha256(self) -> str:
        return hashlib.sha256(self.stable.encode("utf-8")).hexdigest()

    def render(self) -> str:
        return f"{self.stable}\n\n{self.dynamic}" if self.dynamic else self.stable


def _section(title: str, body: str) -> str:
    return f"## {title}\n{body.strip()}"


def _render_tools(tools: Sequence[ToolDefinition]) -> str:
    lines = [
        f"- {tool.name}（{_RISK_LABEL.get(tool.risk, tool.risk)}）：{tool.description}"
        for tool in sorted(tools, key=lambda item: item.name)
    ]
    return "参数见各工具的 schema。\n" + "\n".join(lines)


def _render_skills(skills: Sequence[SkillIndex]) -> str:
    lines = [
        f"- {skill.name}：{skill.description[:100]}"
        for skill in sorted(skills, key=lambda item: item.name)
    ]
    return "只有名称与一句话说明，正文按需加载（用 read_skill），不在这里展开。\n" + "\n".join(lines)


def build_stable_prefix(
    tools: Sequence[ToolDefinition], skills: Sequence[SkillIndex] = ()
) -> str:
    """角色 / 工作区 / 工具 / skills 索引 / 安全边界 / 输出规范；顺序与排序固定。"""
    sections = [
        _section("角色", _ROLE),
        _section("工作区", _WORKSPACE),
        _section("工具", _render_tools(tools)),
    ]
    if skills:
        sections.append(_section("可用技能", _render_skills(skills)))
    sections += [_section("安全边界", _SAFETY), _section("输出规范", _OUTPUT)]
    return "\n\n".join(sections)


def build_dynamic_suffix(state: DynamicState) -> str:
    lines = [f"- 本轮已用 {state.steps_used}/{state.max_steps} 步"]
    if state.budget_remaining_ratio is not None:
        remaining = max(0.0, min(1.0, state.budget_remaining_ratio))
        lines.append(f"- 预算剩余 {remaining * 100:.0f}%")
    lines += [f"- 提醒：{reminder}" for reminder in state.reminders]
    if state.todos:
        lines.append("- 任务清单：")
        for item in state.todos:
            lines.append(
                f"  - [{item.get('status', 'pending')}] "
                f"{item.get('id', '')}：{item.get('content', '')}"
            )
    return _section("当前状态", "\n".join(lines))


def assemble_system_prompt(
    tools: Sequence[ToolDefinition],
    state: DynamicState | None = None,
    skills: Sequence[SkillIndex] = (),
) -> SystemPrompt:
    return SystemPrompt(
        version=PROMPT_VERSION,
        stable=build_stable_prefix(tools, skills),
        dynamic=build_dynamic_suffix(state or DynamicState()),
    )


def main() -> None:
    """导出当前版本、哈希与全文；改前缀前后各导出一份即可 diff。"""
    from app.tools import build_default_registry

    prompt = assemble_system_prompt(build_default_registry().list_definitions())
    sys.stdout.write(
        f"PROMPT_VERSION={prompt.version}\n"
        f"stable_sha256={prompt.stable_sha256}\n\n"
        f"{prompt.render()}\n"
    )


if __name__ == "__main__":
    main()
