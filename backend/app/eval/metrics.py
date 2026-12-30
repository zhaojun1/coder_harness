"""评测指标计算（F-51）。口径见 docs/09-eval.md 第 3 节。

输入是会话事件与成本账本（都能从事件库还原），纯函数，不跑模型。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from app.store.base import CostEntry, Event


@dataclass(frozen=True)
class RunMetrics:
    """单个任务一次运行的指标。"""

    task_id: str
    success: bool
    first_try: bool
    rework: bool
    steps: int
    input_tokens: int
    output_tokens: int
    cost_usd: float
    human_interventions: int
    approval_rejects: int
    approval_total: int
    tool_calls: int
    repeat_tool_calls: int
    blocks: int
    trimmed: int
    turns: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "success": self.success,
            "first_try": self.first_try,
            "rework": self.rework,
            "steps": self.steps,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": self.cost_usd,
            "human_interventions": self.human_interventions,
            "approval_rejects": self.approval_rejects,
            "approval_total": self.approval_total,
            "tool_calls": self.tool_calls,
            "repeat_tool_calls": self.repeat_tool_calls,
            "blocks": self.blocks,
            "trimmed": self.trimmed,
            "turns": self.turns,
        }


def compute_metrics(
    task_id: str,
    *,
    success: bool,
    events: Sequence[Event],
    costs: Sequence[CostEntry],
    turns: int = 1,
) -> RunMetrics:
    """从事件 + 账本算出单任务指标。

    - 首次成功：一次通过（turns==1）且无返工信号。
    - 返工：出现用户追加消息（turns>1）或审批拒绝。
    - 人工干预：审批请求 + 用户中断次数。
    - 重复工具调用：同 (name, args JSON) 的调用超过 1 次的部分。
    """
    types = Counter(event.type for event in events)
    approval_rejects = sum(
        1
        for event in events
        if event.type == "approval/decided"
        and str(event.payload.get("decision", "")).lower() in ("reject", "rejected", "deny")
    )
    approval_total = sum(1 for event in events if event.type == "approval/requested")
    rework = turns > 1 or approval_rejects > 0
    first_try = success and not rework

    human_interventions = approval_total + types.get("turn/interrupted", 0)

    tool_keys: list[tuple[str, str]] = []
    for event in events:
        if event.type == "tool/call_requested":
            name = str(event.payload.get("name", ""))
            args = event.payload.get("args", {})
            # args 可能是 dict；用排序后的字符串做稳定键，避免 dict 不可哈希
            if isinstance(args, dict):
                key = ",".join(f"{k}={v}" for k, v in sorted(args.items(), key=lambda x: str(x[0])))
            else:
                key = str(args)
            tool_keys.append((name, key))
    tool_calls = len(tool_keys)
    repeat_tool_calls = tool_calls - len(set(tool_keys))

    return RunMetrics(
        task_id=task_id,
        success=success,
        first_try=first_try,
        rework=rework,
        steps=_count_steps(events),
        input_tokens=sum(item.input_tokens for item in costs),
        output_tokens=sum(item.output_tokens for item in costs),
        cost_usd=round(sum(item.cost_usd for item in costs), 6),
        human_interventions=human_interventions,
        approval_rejects=approval_rejects,
        approval_total=approval_total,
        tool_calls=tool_calls,
        repeat_tool_calls=repeat_tool_calls,
        blocks=types.get("tool/call_blocked", 0),
        trimmed=types.get("context/trimmed", 0),
        turns=turns,
    )


def _count_steps(events: Iterable[Event]) -> int:
    """退回口径：turn/finished 的 steps 之和。"""
    total = 0
    for event in events:
        if event.type == "turn/finished":
            total += int(event.payload.get("steps", 0) or 0)
    return total


def aggregate(runs: Sequence[RunMetrics]) -> dict[str, Any]:
    """汇总多次运行成基线/对照表（docs/09-eval.md 第 3 节十项指标）。"""
    if not runs:
        return {"tasks": 0}
    n = len(runs)
    successes = sum(1 for run in runs if run.success)
    first_tries = sum(1 for run in runs if run.first_try)
    reworks = sum(1 for run in runs if run.rework)
    approval_total = sum(run.approval_total for run in runs)
    approval_rejects = sum(run.approval_rejects for run in runs)
    tool_calls = sum(run.tool_calls for run in runs)
    return {
        "tasks": n,
        "success_rate": round(successes / n, 4),
        "first_try_rate": round(first_tries / n, 4),
        "rework_rate": round(reworks / n, 4),
        "avg_steps": round(sum(run.steps for run in runs) / n, 2),
        "avg_input_tokens": round(sum(run.input_tokens for run in runs) / n, 2),
        "avg_output_tokens": round(sum(run.output_tokens for run in runs) / n, 2),
        "avg_cost_usd": round(sum(run.cost_usd for run in runs) / n, 6),
        "avg_human_interventions": round(sum(run.human_interventions for run in runs) / n, 2),
        "approval_reject_rate": (
            round(approval_rejects / approval_total, 4) if approval_total else 0.0
        ),
        "repeat_tool_call_rate": (
            round(sum(run.repeat_tool_calls for run in runs) / tool_calls, 4)
            if tool_calls
            else 0.0
        ),
        "avg_blocks": round(sum(run.blocks for run in runs) / n, 2),
        # 压缩遗漏率 / 抽检类指标需要人工判定，不从此函数自动出，留空由对照实验记录
        "compression_omission_rate": None,
    }
