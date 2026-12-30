"""任务集加载与校验（F-50）。格式见 docs/09-eval.md 2.2。

任务目录：eval/tasks/<id>/task.json（+ verify.sh + repo 快照或 repo_url+commit）。
task.json 的 verify 是退出码 0=成功的命令；runner 只执行它，不解释输出。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CATEGORIES = frozenset({"bugfix", "test", "refactor", "investigate"})
DIFFICULTIES = frozenset({"easy", "medium", "hard"})


class TaskError(ValueError):
    """任务定义不合法，拒绝加载，避免静默跑错任务。"""


@dataclass(frozen=True)
class EvalTask:
    id: str
    category: str
    difficulty: str
    prompt: str
    repo: str
    verify: str
    timeout_s: int = 900
    setup: str = ""
    expect_files_changed: tuple[str, ...] = ()
    forbidden: tuple[str, ...] = ()
    path: Path | None = None  # 任务目录，供 runner 找 verify.sh / repo

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "category": self.category,
            "difficulty": self.difficulty,
            "prompt": self.prompt,
            "repo": self.repo,
            "verify": self.verify,
            "timeout_s": self.timeout_s,
            "setup": self.setup,
            "expect_files_changed": list(self.expect_files_changed),
            "forbidden": list(self.forbidden),
        }


def validate_task(
    raw: dict[str, Any], *, directory_name: str | None = None, path: Path | None = None
) -> EvalTask:
    """校验单条 task.json；必填字段缺失或枚举非法直接抛 TaskError。"""
    required = ("id", "category", "difficulty", "prompt", "repo", "verify")
    missing = [key for key in required if not raw.get(key)]
    if missing:
        raise TaskError(f"缺必填字段：{', '.join(missing)}")
    task_id = str(raw["id"])
    if directory_name is not None and task_id != directory_name:
        raise TaskError(f"id={task_id} 与目录名 {directory_name} 不一致")
    category = str(raw["category"])
    difficulty = str(raw["difficulty"])
    if category not in CATEGORIES:
        raise TaskError(f"category 非法：{category}")
    if difficulty not in DIFFICULTIES:
        raise TaskError(f"difficulty 非法：{difficulty}")
    timeout = raw.get("timeout_s", 900)
    if not isinstance(timeout, int) or timeout <= 0:
        raise TaskError(f"timeout_s 必须是正整数：{timeout}")
    return EvalTask(
        id=task_id,
        category=category,
        difficulty=difficulty,
        prompt=str(raw["prompt"]),
        repo=str(raw["repo"]),
        verify=str(raw["verify"]),
        timeout_s=timeout,
        setup=str(raw.get("setup", "")),
        expect_files_changed=tuple(raw.get("expect_files_changed", ())),
        forbidden=tuple(raw.get("forbidden", ())),
        path=path,
    )


def load_tasks(root: str | Path) -> list[EvalTask]:
    """从目录树加载所有任务；目录不存在返回空列表（便于新建任务集）。"""
    base = Path(root)
    if not base.is_dir():
        return []
    tasks: list[EvalTask] = []
    for task_dir in sorted(p for p in base.iterdir() if p.is_dir()):
        manifest = task_dir / "task.json"
        if not manifest.is_file():
            continue
        try:
            raw = json.loads(manifest.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            raise TaskError(f"{manifest} 解析失败：{exc}") from None
        tasks.append(validate_task(raw, directory_name=task_dir.name, path=task_dir))
    ids = [task.id for task in tasks]
    if len(ids) != len(set(ids)):
        raise TaskError("任务 id 重复")
    return tasks
