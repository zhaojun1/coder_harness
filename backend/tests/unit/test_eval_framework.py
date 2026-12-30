"""评测框架单测（F-50~F-53）：任务加载、指标、执行器、对照判定。

不跑真实模型：run_agent 用假实现，verify 用真实 sh 命令（退出码 0/非 0）。
"""

from __future__ import annotations

import json

import pytest

from app.eval import aggregate, compare, compute_metrics, load_tasks, run_task, validate_task
from app.eval.tasks import TaskError
from app.store.base import CostEntry, Event

pytestmark = pytest.mark.unit


def _event(etype: str, seq: int, payload: dict | None = None) -> Event:
    return Event(
        event_id=f"e{seq}",
        session_id="s1",
        seq=seq,
        ts="2026-01-01T00:00:00.000+00:00",
        type=etype,
        schema_version=1,
        payload=payload or {},
    )


def _cost(turn: str, tokens: int, usd: float) -> CostEntry:
    return CostEntry(
        session_id="s1",
        turn_id=turn,
        step=1,
        model="fake",
        input_tokens=tokens,
        cached_tokens=0,
        output_tokens=tokens // 2,
        cost_usd=usd,
        ts="2026-01-01T00:00:00.000+00:00",
    )


def test_validate_task_required_fields():
    valid = {
        "id": "001",
        "category": "bugfix",
        "difficulty": "easy",
        "prompt": "修个 bug",
        "repo": "local",
        "verify": "true",
    }
    task = validate_task(valid, directory_name="001")
    assert task.id == "001" and task.timeout_s == 900
    with pytest.raises(TaskError):
        validate_task({k: v for k, v in valid.items() if k != "prompt"})
    with pytest.raises(TaskError):
        validate_task({**valid, "difficulty": "impossible"})


def test_load_tasks_reads_directory(tmp_path):
    tasks_root = tmp_path / "tasks"
    for name in ("001", "002"):
        d = tasks_root / name
        d.mkdir(parents=True)
        (d / "task.json").write_text(
            json.dumps(
                {
                    "id": name,
                    "category": "test",
                    "difficulty": "medium",
                    "prompt": f"任务 {name}",
                    "repo": "local",
                    "verify": "true",
                }
            ),
            encoding="utf-8",
        )
    tasks = load_tasks(tasks_root)
    assert [t.id for t in tasks] == ["001", "002"]
    assert tasks[0].path is not None


def test_metrics_success_first_try_and_repeat(tmp_path):
    events = [
        _event("turn/started", 1),
        _event("tool/call_requested", 2, {"name": "read_file", "args": {"path": "a"}}),
        _event("tool/call_requested", 3, {"name": "read_file", "args": {"path": "a"}}),
        _event("tool/call_requested", 4, {"name": "bash", "args": {"command": "ls"}}),
        _event("turn/finished", 5, {"steps": 3}),
    ]
    m = compute_metrics(
        "t1",
        success=True,
        events=events,
        costs=[_cost("turn1", 100, 0.001)],
        turns=1,
    )
    assert m.success and m.first_try and not m.rework
    assert m.tool_calls == 3 and m.repeat_tool_calls == 1
    assert m.steps == 3
    assert m.input_tokens == 100 and m.cost_usd == 0.001
    summary = aggregate([m])
    assert summary["success_rate"] == 1.0
    assert summary["repeat_tool_call_rate"] == pytest.approx(1 / 3, 0.01)


def test_metrics_rework_on_approval_reject():
    events = [
        _event("approval/requested", 1),
        _event("approval/decided", 2, {"decision": "reject"}),
        _event("turn/finished", 3, {"steps": 1}),
    ]
    m = compute_metrics("t2", success=True, events=events, costs=[], turns=1)
    assert m.rework and not m.first_try
    assert m.approval_rejects == 1 and m.human_interventions == 1


def test_runner_verify_pass_and_fail(tmp_path):
    d = tmp_path / "001"
    d.mkdir()
    (d / "task.json").write_text(
        json.dumps(
            {
                "id": "001",
                "category": "test",
                "difficulty": "easy",
                "prompt": "写文件",
                "repo": "local",
                "verify": "test -f done.txt",
            }
        ),
        encoding="utf-8",
    )
    task = validate_task(json.loads((d / "task.json").read_text()), directory_name="001", path=d)

    def agent_ok(workdir, prompt, timeout):
        from pathlib import Path

        (Path(workdir) / "done.txt").write_text("ok")
        return [], []

    def agent_fail(workdir, prompt, timeout):
        return [], []

    assert run_task(task, agent_ok).success is True
    assert run_task(task, agent_fail).success is False


def test_compare_needs_two_task_diff():
    def run(task_id, success):
        return compute_metrics(
            task_id,
            success=success,
            events=[_event("turn/finished", 1, {"steps": 1})],
            costs=[],
        )

    # 5 题里差 1 题：不下结论
    base = [run(f"t{i}", True) for i in range(5)]
    treat = [run(f"t{i}", i < 4) for i in range(5)]
    c = compare("裁剪开关", base, treat)
    assert not c.decisive and "不下结论" in c.conclusion

    # 差 2 题：可下结论
    treat2 = [run(f"t{i}", i < 3) for i in range(5)]
    c2 = compare("裁剪开关", base, treat2)
    assert c2.decisive and c2.delta_success_rate < 0
