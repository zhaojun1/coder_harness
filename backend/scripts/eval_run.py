"""评测回归入口（F-52）：跑任务集，出成功率/成本基线。

用法（在 backend/ 下，依赖已装）：
  uv run --frozen python scripts/eval_run.py --limit 8 --out /data/eval-baseline.json
  uv run --frozen python scripts/eval_run.py --provider fake --limit 2   # 冒烟，不调模型

真实模型跑分需在满足依赖的 Linux 环境执行。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from app.eval import aggregate, compute_metrics, load_tasks, run_task
from app.eval.agent_runner import default_eval_config, make_real_run_agent
from app.provider.factory import build_provider


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="跑评测任务集并汇总基线")
    parser.add_argument("--tasks", default="../eval/tasks", help="任务集目录")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 个任务（0=全部）")
    parser.add_argument(
        "--provider", choices=("openai", "fake"), default="openai", help="provider 类型"
    )
    parser.add_argument("--model", default="qwen4:35b-a3b", help="主模型")
    parser.add_argument("--out", default="", help="结果 JSON 路径；空=只打印")
    args = parser.parse_args(argv)

    tasks = load_tasks(args.tasks)
    if not tasks:
        print(f"任务集为空或不存在：{args.tasks}", file=sys.stderr)
        return 2
    if args.limit:
        tasks = tasks[: args.limit]

    config = default_eval_config(model=args.model)
    if args.provider == "fake":
        provider = build_provider(config.model_copy(update={"provider": config.provider.model_copy(update={"kind": "fake"})}))
    else:
        provider = build_provider(config)
    run_agent = make_real_run_agent(config, provider=provider)

    runs = []
    details = []
    for task in tasks:
        result = run_task(task, run_agent)
        metrics = compute_metrics(
            task.id,
            success=result.success,
            events=list(result.events),
            costs=list(result.costs),
            turns=sum(1 for e in result.events if e.type == "turn/started"),
        )
        runs.append(metrics)
        details.append({**result.to_dict(), **metrics.to_dict()})
        status = "PASS" if result.success else "FAIL"
        print(f"[{status}] {task.id} rc={result.verify_returncode} steps={metrics.steps} cost=${metrics.cost_usd:.6f}")
        if result.verify_output.strip():
            print("  verify:", result.verify_output.strip()[:300])

    summary = aggregate(runs)
    payload = {"provider": args.provider, "model": args.model, "summary": summary, "tasks": details}
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"结果已写入 {args.out}")
    print("=== 基线汇总 ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
