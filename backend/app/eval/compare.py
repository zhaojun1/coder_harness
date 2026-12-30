"""单变量对照实验（F-53）。规则见 docs/09-eval.md 第 4 节。

一次只改一个变量，固定模型/温度/任务集/commit；差异小于 2 个任务不下结论。
本模块只做判定与记录，不负责跑（跑由 runner + run_agent 完成）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.eval.metrics import RunMetrics, aggregate

MIN_DIFF_TASKS = 2  # 差异小于 2 个任务不下结论（样本量噪声）


@dataclass(frozen=True)
class Comparison:
    variable: str
    baseline: dict[str, Any]
    treatment: dict[str, Any]
    delta_success_rate: float
    decisive: bool
    conclusion: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "variable": self.variable,
            "baseline": self.baseline,
            "treatment": self.treatment,
            "delta_success_rate": self.delta_success_rate,
            "decisive": self.decisive,
            "conclusion": self.conclusion,
        }


def compare(
    variable: str,
    baseline_runs: list[RunMetrics],
    treatment_runs: list[RunMetrics],
) -> Comparison:
    """对同一任务集的两组运行做对照；只比较成功率并给出是否可下结论。"""
    base = aggregate(baseline_runs)
    treat = aggregate(treatment_runs)
    base_success = int(round(base.get("success_rate", 0) * base.get("tasks", 0)))
    treat_success = int(round(treat.get("success_rate", 0) * treat.get("tasks", 0)))
    task_delta = abs(treat_success - base_success)
    delta_rate = round(treat.get("success_rate", 0) - base.get("success_rate", 0), 4)
    decisive = task_delta >= MIN_DIFF_TASKS
    if not decisive:
        conclusion = (
            f"差异 {task_delta} 个任务 < {MIN_DIFF_TASKS}，样本量不足，不下结论"
        )
    elif delta_rate > 0:
        conclusion = f"{variable} 提升成功率 {delta_rate:+.0%}（{task_delta} 个任务），倾向保留改动"
    else:
        conclusion = f"{variable} 降低成功率 {delta_rate:+.0%}（{task_delta} 个任务），倾向回退改动"
    return Comparison(
        variable=variable,
        baseline=base,
        treatment=treat,
        delta_success_rate=delta_rate,
        decisive=decisive,
        conclusion=conclusion,
    )
