"""单变量对照实验（F-53）：固定任务集/模型，只改一个变量跑两组。

用法（在 backend/ 下）：
  uv run --frozen python scripts/eval_compare.py \
    --var WCA_CONTEXT_DEDUP_ENABLED --base false --treat true \
    --limit 8 --out ./eval-compare.json

支持的变量通过 WCA_* 环境变量覆盖（见 docs/08-config-deploy.md）。
样本量 < 2 个任务差异时不下结论（docs/09-eval.md 4 节）。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from app.eval import compare, compute_metrics, load_tasks, run_task
from app.eval.agent_runner import default_eval_config, make_real_run_agent
from app.provider.factory import build_provider


def _run_group(tasks, config, model: str) -> list:
    run_agent = make_real_run_agent(config, provider=build_provider(config))
    runs = []
    for task in tasks:
        result = run_task(task, run_agent)
        runs.append(
            compute_metrics(
                task.id,
                success=result.success,
                events=list(result.events),
                costs=list(result.costs),
                turns=sum(1 for e in result.events if e.type == "turn/started"),
            )
        )
    return runs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="单变量对照实验")
    parser.add_argument("--tasks", default="../eval/tasks")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--var", required=True, help="WCA_* 环境变量名")
    parser.add_argument("--base", required=True, help="基线取值")
    parser.add_argument("--treat", required=True, help="实验取值")
    parser.add_argument("--model", default="qwen4:35b-a3b")
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)

    tasks = load_tasks(args.tasks)
    if not tasks:
        print("任务集为空")
        return 2
    if args.limit:
        tasks = tasks[: args.limit]

    def config_for(value: str):
        return default_eval_config(model=args.model, **{args.var: value})

    print(f"[基线] {args.var}={args.base}")
    baseline = _run_group(tasks, config_for(args.base), args.model)
    print(f"[实验] {args.var}={args.treat}")
    treatment = _run_group(tasks, config_for(args.treat), args.model)

    result = compare(f"{args.var}: {args.base}→{args.treat}", baseline, treatment)
    text = json.dumps(result.to_dict(), ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"结果已写入 {args.out}")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
