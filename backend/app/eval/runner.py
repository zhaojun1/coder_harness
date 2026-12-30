"""单次任务执行器（F-51）。

流程：准备隔离工作区 → setup → 调 run_agent（可插拔：真实引擎或假 provider）
→ 执行 task.verify（退出码 0=成功）→ 返回 verify 结果与收集到的事件/成本。

runner 不解释 verify 输出、不判断模型对错，只跑命令看退出码（docs/09-eval.md 8 节）。
真实模型跑分在 153 执行；本模块本身可单测（用假的 run_agent）。
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.eval.tasks import EvalTask
from app.store.base import CostEntry, Event

# run_agent(workdir, prompt, timeout_s) -> (events, costs)
RunAgent = Callable[[str, str, int], tuple[list[Event], list[CostEntry]]]


@dataclass(frozen=True)
class RunResult:
    task_id: str
    success: bool
    verify_returncode: int
    verify_output: str
    events: tuple[Event, ...]
    costs: tuple[CostEntry, ...]
    workdir: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "success": self.success,
            "verify_returncode": self.verify_returncode,
            "verify_output": self.verify_output[:2000],
            "event_count": len(self.events),
            "cost_count": len(self.costs),
        }


def _run_shell(command: str, cwd: str, timeout_s: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", "-c", command],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )


def run_task(
    task: EvalTask,
    run_agent: RunAgent,
    *,
    keep_workdir: bool = False,
) -> RunResult:
    """在临时工作区跑一个任务；run_agent 负责驱动模型/Agent 写文件。"""
    work_root = Path(tempfile.mkdtemp(prefix=f"wca-eval-{task.id}-"))
    try:
        workdir = work_root / "repo"
        workdir.mkdir()
        # repo 快照：任务目录里的 repo/ 复制到工作区；没有快照就用空目录
        if task.path is not None:
            snapshot = task.path / "repo"
            if snapshot.is_dir():
                shutil.copytree(snapshot, workdir, dirs_exist_ok=True)
            # verify.sh 放在任务目录，复制到工作区根，供 task.verify（bash verify.sh）执行
            verify_src = task.path / "verify.sh"
            if verify_src.is_file():
                shutil.copy2(verify_src, workdir / "verify.sh")

        if task.setup:
            _run_shell(task.setup, str(workdir), task.timeout_s)

        events, costs = run_agent(str(workdir), task.prompt, task.timeout_s)
        try:
            verify = _run_shell(task.verify, str(workdir), task.timeout_s)
            returncode, output = verify.returncode, verify.stdout + verify.stderr
        except subprocess.TimeoutExpired as exc:
            returncode, output = -1, f"verify 超时：{exc}"

        return RunResult(
            task_id=task.id,
            success=returncode == 0,
            verify_returncode=returncode,
            verify_output=output,
            events=tuple(events),
            costs=tuple(costs),
            workdir=str(work_root) if keep_workdir else "",
        )
    finally:
        if not keep_workdir:
            shutil.rmtree(work_root, ignore_errors=True)
