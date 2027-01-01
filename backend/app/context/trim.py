"""规则裁剪（F-26）：零模型成本、可预测的上下文裁剪（04-engine-context.md 3.2）。

只改发给模型的消息副本，不改事件日志与 `tool_outputs`；按固定顺序执行：
单条截断 → 重复读取去重 → 旧工具结果占位 → 失败输出收敛 → 死循环提醒。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from app.store.base import Event

DEDUP_TOOLS = frozenset({"read_file", "grep", "glob"})


@dataclass
class TrimResult:
    messages: list[dict[str, Any]]
    strategies: list[str] = field(default_factory=list)
    before_tokens: int = 0
    after_tokens: int = 0
    dropped_items: int = 0
    changed: bool = False


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    # 中文等非 ASCII 字符在常见 tokenizer 里通常接近 1 字 1 token，按 len/4 会明显低估
    non_ascii = sum(1 for char in text if ord(char) > 127)
    ascii_chars = len(text) - non_ascii
    return max(1, non_ascii + ascii_chars // 4)


def estimate_messages_tokens(messages: Sequence[dict[str, Any]]) -> int:
    total = 0
    for message in messages:
        total += estimate_tokens(str(message.get("content") or ""))
        for call in message.get("tool_calls") or []:
            total += estimate_tokens(json.dumps(call, ensure_ascii=False))
    return total


_estimate_messages = estimate_messages_tokens


def _truncate_lines(text: str, head_lines: int, tail_lines: int) -> tuple[str, bool]:
    lines = text.splitlines()
    limit = head_lines + tail_lines
    if limit <= 0 or len(lines) <= limit:
        return text, False
    omitted = len(lines) - limit
    kept = (
        lines[:head_lines]
        + [f"… [{omitted} lines omitted] …"]
        + (lines[-tail_lines:] if tail_lines > 0 else [])
    )
    return "\n".join(kept), True


def _call_meta(events: Sequence[Event]) -> dict[str, dict[str, Any]]:
    """从事件里建立 tool_call_id → {name, args, step, ok, blocked} 的索引。"""
    meta: dict[str, dict[str, Any]] = {}
    for event in events:
        payload = event.payload
        if event.type == "assistant/message":
            step = int(payload.get("step", 0) or 0)
            for call in payload.get("tool_calls") or []:
                meta[str(call.get("id"))] = {
                    "name": call.get("name", ""),
                    "args": call.get("args", {}),
                    "step": step,
                }
        elif event.type == "tool/call_requested":
            item = meta.setdefault(str(payload.get("tool_call_id")), {})
            item.setdefault("name", payload.get("name", ""))
            item.setdefault("args", payload.get("args", {}))
            item.setdefault("step", int(payload.get("step", 0) or 0))
        elif event.type in ("tool/call_finished", "tool/call_blocked"):
            item = meta.setdefault(str(payload.get("tool_call_id")), {})
            if event.type == "tool/call_blocked":
                item["ok"] = False
                item["blocked"] = True
            else:
                item["ok"] = bool(payload.get("ok"))
                item["blocked"] = False
                item["error_code"] = payload.get("error_code")
    return meta


def apply_rule_trim(
    messages: Sequence[dict[str, Any]],
    events: Sequence[Event],
    *,
    head_lines: int,
    tail_lines: int,
    keep_recent_steps: int,
    dedup_enabled: bool,
    loop_threshold: int,
    current_step: int,
) -> TrimResult:
    """按契约顺序裁剪消息列表；无改动时不伪造 strategies / dropped_items。"""
    original = [dict(message) for message in messages]
    result = TrimResult(messages=original, before_tokens=_estimate_messages(original))
    meta = _call_meta(events)
    tool_indices = [
        index for index, message in enumerate(original) if message.get("role") == "tool"
    ]

    # 1. 单条截断：工具输出保留 head + tail 行，中间替换为省略标记
    for index in tool_indices:
        message = result.messages[index]
        text = str(message.get("content") or "")
        trimmed, did_truncate = _truncate_lines(text, head_lines, tail_lines)
        if did_truncate:
            message["content"] = trimmed
            result.dropped_items += 1
            if "truncate" not in result.strategies:
                result.strategies.append("truncate")

    # 2. 重复读取去重：同工具、同参数、同内容重复出现 → 回指首次读取的步骤
    if dedup_enabled:
        seen: dict[str, tuple[int, int]] = {}
        for index in tool_indices:
            message = result.messages[index]
            tool_call_id = str(message.get("tool_call_id") or "")
            info = meta.get(tool_call_id, {})
            name = str(info.get("name") or "")
            if name not in DEDUP_TOOLS:
                continue
            step = int(info.get("step") or 0)
            content = str(message.get("content") or "")
            digest = hashlib.sha256(content.encode("utf-8", "surrogatepass")).hexdigest()
            key = json.dumps(
                {"name": name, "args": info.get("args", {}), "sha": digest},
                ensure_ascii=False,
                sort_keys=True,
            )
            first = seen.get(key)
            if first is None:
                seen[key] = (index, step)
                continue
            _, first_step = first
            message["content"] = f"已读取，未变化（见步骤 {first_step}）"
            result.dropped_items += 1
            if "dedup" not in result.strategies:
                result.strategies.append("dedup")

    # 3. 旧工具结果占位：超过 keep_recent_steps 步之前的结果只留摘要占位
    cutoff = current_step - keep_recent_steps
    if keep_recent_steps >= 0:
        for index in tool_indices:
            message = result.messages[index]
            info = meta.get(str(message.get("tool_call_id") or ""), {})
            step = int(info.get("step") or 0)
            if step <= 0 or step >= cutoff:
                continue
            name = str(info.get("name") or "工具")
            excerpt = " ".join(str(message.get("content") or "").split())
            if len(excerpt) > 160:
                excerpt = excerpt[:160] + "…"
            suffix = f"；结果摘录：{excerpt}" if excerpt else ""
            message["content"] = f"工具 {name} 已执行（步骤 {step}）{suffix}"
            result.dropped_items += 1
            if "placeholder" not in result.strategies:
                result.strategies.append("placeholder")

    # 4. 失败输出收敛：同工具连续失败 ≥3 次，只保留最后一次完整错误
    runs: list[list[int]] = []
    current_run: list[int] = []
    current_name: str | None = None
    for index in tool_indices:
        message = result.messages[index]
        info = meta.get(str(message.get("tool_call_id") or ""), {})
        name = str(info.get("name") or "")
        failed = bool(info) and not bool(info.get("ok", True))
        if failed and name == current_name:
            current_run.append(index)
            continue
        if len(current_run) >= 3:
            runs.append(current_run)
        current_run = [index] if failed else []
        current_name = name if failed else None
    if len(current_run) >= 3:
        runs.append(current_run)
    for run in runs:
        last_index = run[-1]
        name = str(
            meta.get(str(result.messages[last_index].get("tool_call_id") or ""), {}).get(
                "name"
            )
            or "工具"
        )
        for order, index in enumerate(run[:-1], start=1):
            result.messages[index]["content"] = (
                f"工具 {name} 第 {order} 次同类失败，已折叠（最后一次完整错误见后）"
            )
            result.dropped_items += 1
        if "collapse_failures" not in result.strategies:
            result.strategies.append("collapse_failures")

    # 5. 死循环抑制：同一工具 + 同一参数在最近窗口内重复 ≥ threshold → 追加提醒
    # 不能只看连续尾部：模型可能在两个文件/两种参数之间来回切换，连续尾部永远凑不够
    if loop_threshold > 0:
        signatures: list[tuple[str, str]] = []
        for index in tool_indices:
            info = meta.get(
                str(result.messages[index].get("tool_call_id") or ""), {}
            )
            signatures.append(
                (
                    str(info.get("name") or ""),
                    json.dumps(info.get("args", {}), ensure_ascii=False, sort_keys=True),
                )
            )
        window = max(loop_threshold * 2, 2)
        counts: dict[tuple[str, str], int] = {}
        for signature in signatures[-window:]:
            counts[signature] = counts.get(signature, 0) + 1
        if counts:
            signature, count = max(counts.items(), key=lambda item: item[1])
            if count >= loop_threshold:
                name = signature[0] or "工具"
                result.messages.append(
                    {
                        "role": "system",
                        "content": (
                            f"提醒：你最近 {count} 次重复调用同一工具且参数相同（{name}），"
                            "请先确认前提或换一种做法"
                        ),
                    }
                )
                result.strategies.append("loop")
                result.dropped_items += 1

    result.after_tokens = _estimate_messages(result.messages)
    result.changed = bool(result.strategies)
    return result
