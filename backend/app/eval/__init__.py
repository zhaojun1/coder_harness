"""评测框架（F-50~F-53）：任务集、指标、执行器、对照实验。

只依赖 store 的事件与成本账本，不碰业务引擎；真实模型跑分在 153 执行。
"""

from app.eval.tasks import EvalTask, load_tasks, validate_task
from app.eval.metrics import RunMetrics, compute_metrics, aggregate
from app.eval.runner import RunResult, run_task
from app.eval.compare import Comparison, compare

__all__ = [
    "Comparison",
    "EvalTask",
    "RunMetrics",
    "RunResult",
    "aggregate",
    "compare",
    "compute_metrics",
    "load_tasks",
    "run_task",
    "validate_task",
]
