"""从事件日志投影出送给模型的消息（ADR-01：模型可见的内容都能从事件重建）。"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from app.store.base import Event

SUMMARY_MESSAGE_PREFIX = "此前上下文摘要（已压缩）："


def summary_message(summary: str) -> dict[str, str]:
    return {"role": "system", "content": f"{SUMMARY_MESSAGE_PREFIX}\n{summary}"}


def _last_summary(events: Sequence[Event]) -> tuple[int, str] | None:
    for event in reversed(events):
        if event.type != "context/summarized":
            continue
        payload = event.payload
        summary = payload.get("summary")
        if (
            isinstance(summary, str)
            and summary.strip()
            and bool(payload.get("self_check_passed", True))
        ):
            return int(payload.get("up_to_seq", 0) or 0), summary
    return None


def build_messages(
    system: str, events: Sequence[Event], tool_outputs: Mapping[str, str]
) -> list[dict[str, Any]]:
    """事件 → OpenAI 兼容消息；工具结果用 `tool_outputs` 里的全文，没有才退回事件摘要。"""
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    last_summary = _last_summary(events)
    if last_summary is not None:
        up_to_seq, summary = last_summary
        messages.append(summary_message(summary))
        events = [event for event in events if event.seq > up_to_seq]
    # 每个 assistant/message 只认它之后、下一个 assistant/message 之前的结果事件：
    # 中断会让同一步里的工具调用有的有结果、有的没有，没结果的不能进消息（否则模型
    # 接口会因 tool_calls 缺对应 tool 消息报错）；按批判定也避免 id 重复时串到别的批次
    batch_results: dict[int, set[str]] = {}
    current: set[str] | None = None
    for index, event in enumerate(events):
        if event.type == "assistant/message":
            current = batch_results[index] = set()
        elif current is not None and event.type in (
            "tool/call_finished",
            "tool/call_blocked",
        ):
            current.add(event.payload.get("tool_call_id"))

    for index, event in enumerate(events):
        payload = event.payload
        if event.type == "user/message":
            messages.append({"role": "user", "content": payload["content"]})
        elif event.type == "assistant/message":
            message: dict[str, Any] = {
                "role": "assistant",
                "content": payload.get("content", ""),
            }
            calls = [
                call
                for call in payload.get("tool_calls") or []
                if call["id"] in batch_results[index]
            ]
            if calls:
                message["tool_calls"] = [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(call["args"], ensure_ascii=False),
                        },
                    }
                    for call in calls
                ]
            messages.append(message)
        elif event.type in ("tool/call_finished", "tool/call_blocked"):
            tool_call_id = payload["tool_call_id"]
            content = tool_outputs.get(tool_call_id)
            if content is None:
                content = payload.get("output_summary") or payload.get("reason") or ""
            messages.append(
                {"role": "tool", "tool_call_id": tool_call_id, "content": content}
            )
    return messages


def todos_from_events(events: Sequence[Event]) -> tuple[dict[str, str], ...]:
    """取最新一次 `todo/updated` 的完整清单（全量覆盖语义，F-31）。"""
    for event in reversed(events):
        if event.type == "todo/updated":
            items = event.payload.get("items")
            if not isinstance(items, list):
                return ()
            return tuple(
                {
                    "id": str(item.get("id", "")),
                    "content": str(item.get("content", "")),
                    "status": str(item.get("status", "pending")),
                }
                for item in items
                if isinstance(item, dict)
            )
    return ()


def reminders_from_events(events: Sequence[Event], *, max_steps: int) -> tuple[str, ...]:
    """上一轮非正常结束时提醒模型，避免它以为任务已经完成（04-engine-context.md 1.5 / 3.5）。"""
    last = next(
        (
            event
            for event in reversed(events)
            if event.type in ("turn/finished", "turn/failed", "turn/interrupted")
        ),
        None,
    )
    if last is None:
        return ()
    if last.type == "turn/failed":
        code = last.payload.get("error_code", "")
        return (f"上一轮因错误中止（{code}），任务未完成",)
    if last.type == "turn/interrupted":
        return ("上一轮被用户中断，任务未完成",)
    reason = last.payload.get("stop_reason")
    steps = last.payload.get("steps", 0)
    if reason == "max_steps":
        return (
            f"上一轮已达步数上限（{steps}/{max_steps}），任务未完成；请先收敛并给出当前结论",
        )
    if reason == "budget":
        return ("上一轮因预算用尽而停止，任务未完成",)
    return ()
