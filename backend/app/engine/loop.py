"""引擎主循环（F-55）：一次"步骤"= 一次模型请求 + 它触发的全部工具调用。

M0 范围（规划文档 13.10）：串行工具、无审批、不落库。
工具失败不终止轮次 —— 原因回给模型，由模型决定改方案还是放弃（ADR-03）。
M1：F-05 / F-32 流式输出、F-06 中断 / 取消。
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass
from collections.abc import Callable
from typing import Any

from app.checkpoint import CheckpointManager
from app.config import AppConfig
from app.context.messages import (
    build_messages,
    reminders_from_events,
    summary_message,
    todos_from_events,
)
from app.context.prompt import DynamicState, assemble_system_prompt
from app.context.skills import SkillLibrary
from app.context.summarize import (
    SUMMARY_MAX_TOKENS,
    build_summary_messages,
    check_summary,
)
from app.context.trim import apply_rule_trim, estimate_messages_tokens, estimate_tokens
from app.observability.cost import calculate_cost_usd, summarize_costs
from app.observability.logging import get_logger, log, log_context, new_trace_id
from app.provider.base import (
    Provider,
    ProviderError,
    ProviderResponse,
    ToolCall,
    stream_of,
    tool_specs,
)
from app.safety import (
    PATH_NOT_ALLOWED,
    PATH_OUTSIDE_WORKDIR,
    PATH_PROTECTED,
    ApprovalManager,
    classify_command,
    redact_messages,
    redact_text,
)
from app.sandbox import SandboxManager
from app.sandbox.container import CONTAINER_WORKDIR
from app.seam import ConfigQuota, QuotaPolicy
from app.store.audit import AuditStore, NullAuditStore
from app.store.base import CostEntry, EventStore, Session, Span, now_iso
from app.tools import ReadTracker, ToolContext, ToolDefinition, ToolOutput, ToolRegistry

logger = get_logger("engine")

# 事件里只放摘要，全文进 session.tool_outputs（02-data-model.md 3.3）
OUTPUT_SUMMARY_LIMIT = 500

# 增量事件按字符数合并：逐 token 落事件会把 append-only 日志撑大，也拖慢前端投影
DELTA_FLUSH_CHARS = 16

# 子代理只能用只读工具；这几个虽然标 readonly 但会改动主会话状态或递归，排除
_SUBAGENT_EXCLUDED_TOOLS = frozenset({"subagent", "compact", "todo_write"})
SUBAGENT_MAX_TOKENS = 4096

# 工具返回的拒绝码 → 事件里的 blocker（02-data-model.md 3.3）
_BLOCKERS = {
    PATH_OUTSIDE_WORKDIR: "path",
    PATH_NOT_ALLOWED: "path",
    PATH_PROTECTED: "protected",
    "SANDBOX_UNAVAILABLE": "sandbox",
}


class TurnInProgress(RuntimeError):
    """同一会话已有进行中的轮次（M0 单轮次）。"""


@dataclass
class _SpanFrame:
    """未结束的 span：开始时记录起点，结束时算耗时并落库（F-38）。"""

    span_id: str
    turn_id: str
    parent_id: str | None
    name: str
    start: str
    started: float


@dataclass
class _ActiveTurn:
    """进行中轮次的运行态：中断标记、当前步骤、span 与引擎任务（F-06 / F-38）。"""

    turn_id: str
    step: int = 0
    requested: bool = False
    task: asyncio.Task[None] | None = None
    root_span: _SpanFrame | None = None
    open_step: _SpanFrame | None = None


@dataclass
class _SummaryOutcome:
    """一次压缩尝试的结果（F-28）；`attempted=False` 表示没有可压缩的旧上下文。"""

    attempted: bool
    applied: bool
    before_tokens: int
    after_tokens: int
    self_check_passed: bool
    reason: str = ""
    used_tokens: int = 0


class Engine:
    def __init__(
        self,
        *,
        store: EventStore,
        registry: ToolRegistry,
        sandbox: SandboxManager,
        provider: Provider,
        config: AppConfig,
        approvals: ApprovalManager | None = None,
        audit: AuditStore | None = None,
        checkpoints: CheckpointManager | None = None,
        skills: SkillLibrary | None = None,
        on_terminal_output: Callable[[str, dict[str, Any]], None] | None = None,
        quota: QuotaPolicy | None = None,
    ) -> None:
        self._store = store
        self._registry = registry
        self._sandbox = sandbox
        self._provider = provider
        self._stream = stream_of(provider)
        self._config = config
        # F-54：配额经 seam 取；单人默认实现读配置，多用户实现可按会话改上限
        self._quota: QuotaPolicy = quota or ConfigQuota(config)
        self._approvals = approvals or ApprovalManager(store)
        self._audit_store = audit or NullAuditStore()
        self._checkpoints = checkpoints
        self._skills = skills or SkillLibrary.empty()
        self._on_terminal_output = on_terminal_output
        # "先读后改"要跨工具调用记住读过哪些文件；store 是最底层，不该依赖 tools
        self._read_trackers: dict[str, ReadTracker] = {}
        self._active: dict[str, _ActiveTurn] = {}

    def begin_turn(
        self, session_id: str, content: str, attachments: list[Any] | None = None
    ) -> tuple[str, int]:
        """同步落 `user/message` 与 `turn/started`，返回 `(turn_id, user_seq)`。"""
        session = self._store.get(session_id)
        if session is None:
            raise KeyError(session_id)
        if session.active_turn_id is not None:
            raise TurnInProgress(session.active_turn_id)

        turn_id = str(uuid.uuid4())
        session.active_turn_id = turn_id
        self._active[session_id] = _ActiveTurn(turn_id=turn_id)
        user_event = self._store.append(
            session,
            "user/message",
            {"turn_id": turn_id, "content": content, "attachments": attachments or []},
        )
        self._store.append(
            session, "turn/started", {"turn_id": turn_id, "user_seq": user_event.seq}
        )
        return turn_id, user_event.seq

    def interrupt(self, session_id: str) -> str | None:
        """中断进行中的轮次（F-06）；没有进行中的轮次返回 `None`。

        只取消一次：重复调用不二次 cancel，正在收尾的工具不会被再打断。
        已发射的事件不回滚，工作区改动也不自动回滚（04-engine-context.md 1.4）。
        """
        session = self._store.get(session_id)
        active = self._active.get(session_id)
        if session is None or active is None:
            return None
        if session.active_turn_id != active.turn_id:
            return None
        if active.requested:
            return active.turn_id
        active.requested = True
        # 轮次任务还没开始跑时只记标记：此时 cancel 会让协程根本不执行，轮次会悬空
        if active.task is not None and not active.task.done():
            active.task.cancel()
        return active.turn_id

    async def run_turn(self, session_id: str, turn_id: str) -> None:
        session = self._store.get(session_id)
        if session is None:
            return
        active = self._active.setdefault(session_id, _ActiveTurn(turn_id=turn_id))
        active.task = asyncio.current_task()
        active.root_span = self._begin_span(turn_id, None, "turn")
        with log_context(
            trace_id=new_trace_id(), session_id=session_id, turn_id=turn_id
        ):
            try:
                await self._run_steps(session, turn_id, active)
            except asyncio.CancelledError:
                # 中断是正常收尾路径：落事件后不再往上抛，轮次任务正常结束
                await self._finish_checkpoint(session, turn_id)
                self._emit_interrupted(session, turn_id, active)
            except ProviderError as exc:
                await self._finish_checkpoint(session, turn_id)
                self._emit_budget(session, turn_id)
                self._emit(
                    session,
                    "error/raised",
                    {
                        "code": exc.code,
                        "message": str(exc),
                        "where": "provider",
                        "recoverable": exc.recoverable,
                        "turn_id": turn_id,
                    },
                )
                self._emit(
                    session,
                    "turn/failed",
                    {
                        "turn_id": turn_id,
                        "error_code": exc.code,
                        "message": str(exc),
                        "recoverable": exc.recoverable,
                    },
                )
            except Exception as exc:
                # 只有引擎级致命错误才终止轮次
                logger.exception("轮次异常终止")
                await self._finish_checkpoint(session, turn_id)
                self._emit_budget(session, turn_id)
                self._emit(
                    session,
                    "turn/failed",
                    {
                        "turn_id": turn_id,
                        "error_code": "INTERNAL_ERROR",
                        "message": str(exc),
                        "recoverable": False,
                    },
                )
            finally:
                if active.open_step is not None:
                    self._end_span(
                        session, active.open_step, {"step": active.step}
                    )
                    active.open_step = None
                status, stop_reason = self._turn_outcome(session, turn_id)
                root_attrs: dict[str, Any] = {
                    "steps": active.step,
                    "status": status,
                }
                if stop_reason:
                    root_attrs["stop_reason"] = stop_reason
                self._end_span(session, active.root_span, root_attrs)
                session.active_turn_id = None
                self._active.pop(session_id, None)

    def _emit_interrupted(
        self, session: Session, turn_id: str, active: _ActiveTurn
    ) -> None:
        self._emit_budget(session, turn_id)
        self._emit(
            session,
            "turn/interrupted",
            {
                "turn_id": turn_id,
                "at_step": active.step,
                "reason": "user_interrupt",
            },
        )

    async def _run_steps(
        self, session: Session, turn_id: str, active: _ActiveTurn
    ) -> None:
        quota = self._quota.quota(session)
        max_steps = quota.max_steps_per_turn
        max_tokens = quota.max_tokens_per_turn
        definitions = self._registry.list_definitions()
        tokens = 0
        pending_redacted = 0
        # 上一次请求的真实 input_tokens；裁剪估算会低估中文/消息封装，用它做下限兜底
        last_input_tokens = 0
        loop_streak = 0

        # F-40：上一轮已超会话预算时不再发起新的模型请求
        if await self._cost_gate(session, turn_id, 0):
            return

        for step in range(1, max_steps + 1):
            # 中断可能在不可取消的代码段里到达（文件工具、任务尚未开始），靠标记收尾
            if active.requested:
                await self._finish_checkpoint(session, turn_id)
                self._emit_interrupted(session, turn_id, active)
                return
            active.step = step
            if active.open_step is not None:
                self._end_span(session, active.open_step, {"step": step - 1})
            active.open_step = self._begin_span(
                turn_id,
                active.root_span.span_id if active.root_span else None,
                f"step.{step}",
            )
            with log_context(step_id=str(step)):
                prompt = assemble_system_prompt(
                    definitions,
                    DynamicState(
                        steps_used=step - 1,
                        max_steps=max_steps,
                        budget_remaining_ratio=self._budget_remaining_ratio(session),
                        reminders=reminders_from_events(
                            session.events, max_steps=max_steps
                        ),
                        todos=todos_from_events(session.events),
                    ),
                    skills=self._skills.index(),
                )
                log(
                    logger,
                    "提示词已组装",
                    prompt_version=prompt.version,
                    prompt_sha256=prompt.stable_sha256,
                )
                raw_messages = build_messages(
                    prompt.render(), session.events, session.tool_outputs
                )
                trimmed = apply_rule_trim(
                    raw_messages,
                    session.events,
                    head_lines=self._config.context.trim.head_lines,
                    tail_lines=self._config.context.trim.tail_lines,
                    keep_recent_steps=self._config.context.trim.keep_recent_steps,
                    dedup_enabled=self._config.context.dedup.enabled,
                    loop_threshold=self._config.context.loop_detect.threshold,
                    current_step=step,
                )
                # F-28：阈值触发摘要；摘要事件落入日志后重建消息与裁剪结果
                summarize_cfg = self._config.context.summarize
                context_tokens = self._context_tokens(trimmed.messages, definitions)
                if last_input_tokens > context_tokens:
                    context_tokens = last_input_tokens
                if (
                    summarize_cfg.window_tokens > 0
                    and context_tokens
                    >= summarize_cfg.threshold_ratio * summarize_cfg.window_tokens
                ):
                    outcome = await self._summarize_context(
                        session,
                        turn_id,
                        step,
                        trigger="threshold",
                        system_text=prompt.render(),
                        messages=trimmed.messages,
                        definitions=definitions,
                    )
                    tokens += outcome.used_tokens
                    if outcome.applied:
                        raw_messages = build_messages(
                            prompt.render(), session.events, session.tool_outputs
                        )
                        trimmed = apply_rule_trim(
                            raw_messages,
                            session.events,
                            head_lines=self._config.context.trim.head_lines,
                            tail_lines=self._config.context.trim.tail_lines,
                            keep_recent_steps=self._config.context.trim.keep_recent_steps,
                            dedup_enabled=self._config.context.dedup.enabled,
                            loop_threshold=self._config.context.loop_detect.threshold,
                            current_step=step,
                        )
                if trimmed.changed:
                    # F-26：裁剪结果可观测，供评测统计遗漏率（04-engine-context.md 3.2）
                    self._emit(
                        session,
                        "context/trimmed",
                        {
                            "turn_id": turn_id,
                            "step": step,
                            "strategy": "+".join(trimmed.strategies),
                            "before_tokens": trimmed.before_tokens,
                            "after_tokens": trimmed.after_tokens,
                            "dropped_items": trimmed.dropped_items,
                        },
                    )
                # F-40：摘要调用的费用也记账本；请求模型前检查会话预算与单轮 token 闸门
                if await self._cost_gate(session, turn_id, step - 1):
                    return
                if "loop" in trimmed.strategies:
                    loop_streak += 1
                    stop_after = self._config.context.loop_detect.stop_after
                    if stop_after > 0 and loop_streak >= stop_after:
                        await self._finish_checkpoint(session, turn_id)
                        self._emit_budget(session, turn_id)
                        message = (
                            f"连续 {loop_streak} 步检测到重复工具调用且参数相同，本轮中止；"
                            "请调整思路或补充信息后重试"
                        )
                        self._emit(
                            session,
                            "error/raised",
                            {
                                "code": "LOOP_DETECTED",
                                "message": message,
                                "where": "engine",
                                "recoverable": True,
                                "turn_id": turn_id,
                            },
                        )
                        self._emit(
                            session,
                            "turn/failed",
                            {
                                "turn_id": turn_id,
                                "error_code": "LOOP_DETECTED",
                                "message": message,
                                "recoverable": True,
                            },
                        )
                        return
                else:
                    loop_streak = 0
                if tokens > max_tokens:
                    await self._stop_for_budget(
                        session,
                        turn_id,
                        steps=step - 1,
                        limit=max_tokens,
                        actual=tokens,
                        unit="tokens",
                    )
                    return
                response, request_redacted = await self._request_model(
                    session,
                    turn_id,
                    step,
                    messages=trimmed.messages,
                    definitions=definitions,
                    max_tokens=min(
                        self._config.provider.max_output_tokens,
                        max(1, max_tokens - tokens),
                    ),
                )
                redacted_count = request_redacted + pending_redacted
                pending_redacted = 0
                # F-37：按配置单价计价并落成本账本；单价默认 0 时 cost_usd 为 0
                cost_usd = calculate_cost_usd(
                    input_tokens=response.usage.input_tokens,
                    cached_tokens=response.usage.cached_tokens,
                    output_tokens=response.usage.output_tokens,
                    input_usd_per_1m=self._config.provider.price_input_usd_per_1m,
                    output_usd_per_1m=self._config.provider.price_output_usd_per_1m,
                    cached_input_usd_per_1m=(
                        self._config.provider.price_cached_input_usd_per_1m
                    ),
                )
                self._store.record_cost(
                    CostEntry(
                        session_id=session.id,
                        turn_id=turn_id,
                        step=step,
                        model=response.model or self._config.provider.model,
                        input_tokens=response.usage.input_tokens,
                        cached_tokens=response.usage.cached_tokens,
                        output_tokens=response.usage.output_tokens,
                        cost_usd=cost_usd,
                        ts=now_iso(),
                    )
                )
                self._emit(
                    session,
                    "assistant/message",
                    {
                        "turn_id": turn_id,
                        "step": step,
                        "content": response.content,
                        "tool_calls": [
                            {"id": call.id, "name": call.name, "args": call.args}
                            for call in response.tool_calls
                        ],
                        "usage": {
                            "input_tokens": response.usage.input_tokens,
                            "cached_tokens": response.usage.cached_tokens,
                            "output_tokens": response.usage.output_tokens,
                            "model": response.model,
                            "cost_usd": cost_usd,
                        },
                    },
                )
                # F-20：每次模型外发记审计（不记请求体全文）；F-27：记前缀哈希与缓存命中
                input_tokens = response.usage.input_tokens
                cached_tokens = response.usage.cached_tokens
                self._audit(
                    session,
                    category="outbound",
                    action="request",
                    actor="system",
                    target=response.model or self._config.provider.model,
                    decision="redacted" if redacted_count else "allow",
                    detail={
                        "model": response.model or self._config.provider.model,
                        "input_tokens": input_tokens,
                        "cached_tokens": cached_tokens,
                        "cache_hit_ratio": (
                            round(cached_tokens / input_tokens, 3)
                            if input_tokens > 0
                            else 0.0
                        ),
                        "redacted_count": redacted_count,
                        "prompt_version": prompt.version,
                        "prompt_sha256": prompt.stable_sha256,
                        "session_id": session.id,
                        "turn_id": turn_id,
                        "ts": now_iso(),
                    },
                )
                tokens += response.usage.input_tokens + response.usage.output_tokens
                if response.usage.input_tokens > 0:
                    last_input_tokens = response.usage.input_tokens
                # F-40：本次响应记账后若越过会话预算，不再执行本轮后续工具调用
                if await self._cost_gate(session, turn_id, step):
                    return

                # 输出被截断或空响应不是正常收尾，否则会把"没说完"伪装成已完成
                if response.finish_reason == "max_tokens":
                    raise ProviderError(
                        "PROVIDER_OUTPUT_TRUNCATED",
                        "模型输出达到上限（max_tokens），本轮未完成；请检查上下文长度或提高输出上限后重试",
                        recoverable=True,
                    )
                if not response.tool_calls:
                    if not response.content.strip():
                        raise ProviderError(
                            "PROVIDER_EMPTY_RESPONSE",
                            "模型返回空响应且没有工具调用，本轮未完成",
                            recoverable=True,
                        )
                    await self._finish_checkpoint(session, turn_id)
                    self._emit_budget(session, turn_id)
                    self._emit(
                        session,
                        "turn/finished",
                        {"turn_id": turn_id, "steps": step, "stop_reason": "end_turn"},
                    )
                    return

                for call in response.tool_calls:
                    pending_redacted += await self._run_tool(
                        session, turn_id, step, call
                    )
                    if active.requested:
                        # 剩下的工具调用不再执行；它们没有结果事件，由 build_messages 丢弃
                        await self._finish_checkpoint(session, turn_id)
                        self._emit_interrupted(session, turn_id, active)
                        return

                if tokens > max_tokens:
                    await self._stop_for_budget(
                        session,
                        turn_id,
                        steps=step,
                        limit=max_tokens,
                        actual=tokens,
                        unit="tokens",
                    )
                    return

        await self._finish_checkpoint(session, turn_id)
        self._emit_budget(session, turn_id)
        self._emit(
            session,
            "turn/finished",
            {"turn_id": turn_id, "steps": max_steps, "stop_reason": "max_steps"},
        )

    def _context_tokens(
        self, messages: list[dict[str, Any]], definitions: list[ToolDefinition]
    ) -> int:
        tools_tokens = estimate_tokens(
            json.dumps(tool_specs(definitions), ensure_ascii=False)
        )
        return estimate_messages_tokens(messages) + tools_tokens

    def _summary_boundary(self, session: Session) -> int | None:
        """保留最近 K 个助手步骤原样，返回其之前最后一条事件的 seq。"""
        keep = max(0, self._config.context.summarize.keep_recent_steps)
        assistant_seqs = [
            event.seq for event in session.events if event.type == "assistant/message"
        ]
        if keep <= 0:
            return session.events[-1].seq if session.events else None
        if len(assistant_seqs) <= keep:
            return None
        boundary = assistant_seqs[-keep] - 1
        return boundary if boundary > 0 else None

    async def _summarize_context(
        self,
        session: Session,
        turn_id: str,
        step: int,
        *,
        trigger: str,
        system_text: str,
        messages: list[dict[str, Any]],
        definitions: list[ToolDefinition],
    ) -> _SummaryOutcome:
        """调模型生成固定六段摘要并自检，成功则落 `context/summarized`（04-engine-context.md 3.3）。"""
        before_tokens = self._context_tokens(messages, definitions)
        up_to_seq = self._summary_boundary(session)
        if up_to_seq is None:
            return _SummaryOutcome(
                attempted=False,
                applied=False,
                before_tokens=before_tokens,
                after_tokens=before_tokens,
                self_check_passed=True,
                reason="没有早于最近若干步的可压缩上下文",
            )
        summary_prompt = build_summary_messages(messages)
        summary_text = ""
        failure = ""
        passed = False
        used_tokens = 0
        for _attempt in range(2):
            send_messages: list[dict[str, Any]] = list(summary_prompt)
            if failure:
                send_messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"上次摘要未通过自检：{failure}。"
                            "请修正后重新输出完整六段。"
                        ),
                    }
                )
            redacted_count = 0
            if self._config.safety.redact.enabled:
                send_messages, redacted_count = redact_messages(send_messages)
            summary_model = self._summary_model()
            frame = self._begin_span(
                turn_id, self._step_parent_id(session.id, turn_id), "model.summarize"
            )
            try:
                response = await self._provider.complete(
                    messages=send_messages,
                    tools=[],
                    model=summary_model,
                    temperature=self._config.provider.temperature,
                    max_tokens=SUMMARY_MAX_TOKENS,
                    timeout_s=self._config.provider.timeout_s,
                )
            except ProviderError as exc:
                self._end_span(
                    session,
                    frame,
                    {
                        "ok": False,
                        "step": step,
                        "model": summary_model,
                        "error_code": exc.code,
                    },
                )
                failure = str(exc)
                break
            self._end_span(
                session,
                frame,
                {
                    "ok": True,
                    "step": step,
                    "model": response.model or summary_model,
                    "input_tokens": response.usage.input_tokens,
                    "output_tokens": response.usage.output_tokens,
                },
            )
            used_tokens += response.usage.input_tokens + response.usage.output_tokens
            self._account_summary_response(
                session, turn_id, step, response, redacted_count
            )
            candidate = response.content.strip()
            if self._config.safety.redact.enabled:
                candidate = redact_text(candidate).text
            ok, reason = check_summary(candidate, workdir=session.workdir)
            if ok:
                summary_text = candidate
                passed = True
                break
            failure = reason
        if passed:
            retained_events = [
                event for event in session.events if event.seq > up_to_seq
            ]
            retained = build_messages(
                system_text, retained_events, session.tool_outputs
            )
            preview = [
                retained[0],
                summary_message(summary_text),
                *retained[1:],
            ]
            after_tokens = self._context_tokens(preview, definitions)
        else:
            after_tokens = before_tokens
        self._emit(
            session,
            "context/summarized",
            {
                "turn_id": turn_id,
                "step": step,
                "trigger": trigger,
                "before_tokens": before_tokens,
                "after_tokens": after_tokens,
                "self_check_passed": passed,
                "summary": summary_text if passed else "",
                "up_to_seq": up_to_seq,
            },
        )
        if not passed:
            self._emit(
                session,
                "error/raised",
                {
                    "code": "SUMMARY_FAILED",
                    "message": f"摘要未通过自检，已保留原上下文：{failure}",
                    "where": "context",
                    "recoverable": True,
                    "turn_id": turn_id,
                },
            )
        return _SummaryOutcome(
            attempted=True,
            applied=passed,
            before_tokens=before_tokens,
            after_tokens=after_tokens,
            self_check_passed=passed,
            reason="" if passed else failure,
            used_tokens=used_tokens,
        )

    async def _compact_context(
        self, session: Session, turn_id: str, step: int, reason: str
    ) -> ToolOutput:
        """`compact` 工具回调（F-29）：按当前上下文触发一次摘要（trigger=tool）。"""
        definitions = self._registry.list_definitions()
        max_steps = self._quota.quota(session).max_steps_per_turn
        prompt = assemble_system_prompt(
            definitions,
            DynamicState(
                steps_used=step - 1,
                max_steps=max_steps,
                budget_remaining_ratio=self._budget_remaining_ratio(session),
                reminders=reminders_from_events(
                    session.events, max_steps=max_steps
                ),
                todos=todos_from_events(session.events),
            ),
            skills=self._skills.index(),
        )
        raw_messages = build_messages(
            prompt.render(), session.events, session.tool_outputs
        )
        trimmed = apply_rule_trim(
            raw_messages,
            session.events,
            head_lines=self._config.context.trim.head_lines,
            tail_lines=self._config.context.trim.tail_lines,
            keep_recent_steps=self._config.context.trim.keep_recent_steps,
            dedup_enabled=self._config.context.dedup.enabled,
            loop_threshold=self._config.context.loop_detect.threshold,
            current_step=step,
        )
        outcome = await self._summarize_context(
            session,
            turn_id,
            step,
            trigger="tool",
            system_text=prompt.render(),
            messages=trimmed.messages,
            definitions=definitions,
        )
        if outcome.applied:
            return ToolOutput(
                ok=True,
                text=(
                    f"已压缩上下文（{outcome.before_tokens} → "
                    f"{outcome.after_tokens} tokens）。摘要已写入上下文开头，"
                    "请基于摘要继续任务。"
                ),
                meta={
                    "before_tokens": outcome.before_tokens,
                    "after_tokens": outcome.after_tokens,
                },
            )
        if not outcome.attempted:
            return ToolOutput(ok=False, text=f"未执行压缩：{outcome.reason}")
        return ToolOutput(
            ok=False,
            text=f"压缩未通过自检，原上下文已保留：{outcome.reason}",
        )

    def _summary_model(self) -> str:
        """摘要 / 压缩用便宜模型；未配置时沿用主模型（F-34）。"""
        return self._config.provider.summary_model.strip() or self._config.provider.model

    async def _run_subagent(
        self,
        session: Session,
        turn_id: str,
        step: int,
        task: str,
        max_steps: int,
    ) -> ToolOutput:
        """只读隔离子循环（F-62）：不落主会话事件，中间步骤只记 trace span。"""
        definitions = [
            definition
            for definition in self._registry.list_definitions()
            if definition.risk == "readonly"
            and definition.name not in _SUBAGENT_EXCLUDED_TOOLS
        ]
        allowed_names = {definition.name for definition in definitions}
        prompt = assemble_system_prompt(
            definitions,
            DynamicState(
                steps_used=0,
                max_steps=max_steps,
                reminders=(
                    "你是只读探路子代理：只回答交给你的探查问题，"
                    "结论先行并给出文件路径/行号等依据；不能修改文件或执行写入命令。",
                ),
            ),
            skills=self._skills.index(),
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": prompt.render()},
            {"role": "user", "content": task},
        ]
        world = self._sandbox.world(session.id, session.workdir)
        workdir = CONTAINER_WORKDIR if world.mode() == "container" else session.workdir
        sub_ctx = ToolContext(
            session_id=session.id,
            turn_id=turn_id,
            step=step,
            workdir=workdir,
            host_workdir=session.workdir,
            world=world,
            read_tracker=ReadTracker(),
            max_output_bytes=self._config.tools.max_output_bytes,
            read_default_lines=self._config.tools.read_default_lines,
            bash_timeout_s=self._config.tools.bash_timeout_s,
            max_file_bytes=self._config.safety.max_file_bytes,
            protect_globs=tuple(self._config.safety.protect_globs),
        )
        root = self._begin_span(
            turn_id, self._step_parent_id(session.id, turn_id), "subagent"
        )
        last_content = ""
        try:
            for sub_step in range(1, max_steps + 1):
                step_span = self._begin_span(
                    turn_id, root.span_id, f"subagent.step.{sub_step}"
                )
                send_messages = messages
                redacted_count = 0
                if self._config.safety.redact.enabled:
                    send_messages, redacted_count = redact_messages(messages)
                try:
                    response = await self._provider.complete(
                        messages=send_messages,
                        tools=tool_specs(definitions),
                        model=self._config.provider.model,
                        temperature=self._config.provider.temperature,
                        max_tokens=SUBAGENT_MAX_TOKENS,
                        timeout_s=self._config.provider.timeout_s,
                    )
                except ProviderError as exc:
                    self._end_span(
                        session,
                        step_span,
                        {"ok": False, "step": sub_step, "error_code": exc.code},
                    )
                    self._end_span(
                        session,
                        root,
                        {"ok": False, "steps": sub_step - 1, "error_code": exc.code},
                    )
                    return ToolOutput(ok=False, text=f"子代理模型请求失败：{exc}")
                except asyncio.CancelledError:
                    self._end_span(
                        session,
                        step_span,
                        {"ok": False, "step": sub_step, "error_code": "CANCELLED"},
                    )
                    self._end_span(
                        session,
                        root,
                        {"ok": False, "steps": sub_step, "error_code": "CANCELLED"},
                    )
                    raise
                self._account_subagent_response(
                    session, turn_id, step, response, redacted_count
                )
                last_content = (response.content or "").strip()
                model_name = response.model or self._config.provider.model
                usage_attrs = {
                    "model": model_name,
                    "input_tokens": response.usage.input_tokens,
                    "output_tokens": response.usage.output_tokens,
                }
                if not response.tool_calls:
                    self._end_span(
                        session,
                        step_span,
                        {"ok": True, "step": sub_step, **usage_attrs},
                    )
                    self._end_span(
                        session, root, {"ok": True, "steps": sub_step}
                    )
                    return ToolOutput(
                        ok=True,
                        text=last_content or "（子代理未给出结论）",
                        meta={"steps": sub_step},
                    )

                messages.append(
                    {
                        "role": "assistant",
                        "content": response.content or "",
                        "tool_calls": [
                            {
                                "id": call.id,
                                "type": "function",
                                "function": {
                                    "name": call.name,
                                    "arguments": json.dumps(
                                        call.args, ensure_ascii=False
                                    ),
                                },
                            }
                            for call in response.tool_calls
                        ],
                    }
                )
                for call in response.tool_calls:
                    tool_span = self._begin_span(
                        turn_id, step_span.span_id, f"subagent.tool.{call.name}"
                    )
                    if call.name not in allowed_names:
                        output = ToolOutput(
                            ok=False,
                            text=f"子代理不能使用工具 {call.name}：只允许只读工具",
                        )
                    else:
                        try:
                            output = await self._registry.dispatch(
                                call.name, sub_ctx, call.args
                            )
                        except asyncio.CancelledError:
                            self._end_span(
                                session,
                                tool_span,
                                {
                                    "ok": False,
                                    "step": sub_step,
                                    "tool_name": call.name,
                                    "tool_call_id": call.id,
                                    "error_code": "CANCELLED",
                                },
                            )
                            raise
                        except Exception as exc:
                            output = ToolOutput(
                                ok=False, text=f"子代理工具执行异常：{exc}"
                            )
                    text = output.text
                    if self._config.safety.redact.enabled:
                        text = redact_text(text).text
                    tool_attrs: dict[str, Any] = {
                        "ok": output.ok,
                        "step": sub_step,
                        "tool_name": call.name,
                        "tool_call_id": call.id,
                    }
                    code = str(output.meta.get("code") or "")
                    if code:
                        tool_attrs["error_code"] = code
                    self._end_span(session, tool_span, tool_attrs)
                    # 中间工具结果只进子代理自己的 messages，不进主会话事件/上下文
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "name": call.name,
                            "content": text,
                        }
                    )
                self._end_span(
                    session,
                    step_span,
                    {"ok": True, "step": sub_step, **usage_attrs},
                )
        except asyncio.CancelledError:
            self._end_span(
                session, root, {"ok": False, "stop_reason": "cancelled"}
            )
            raise
        self._end_span(
            session, root, {"ok": False, "steps": max_steps, "stop_reason": "max_steps"}
        )
        return ToolOutput(
            ok=False,
            text=(
                f"子代理达到最大步数 {max_steps} 仍未结束；"
                f"最后回复：{last_content or '（无）'}"
            ),
        )

    def _account_subagent_response(
        self,
        session: Session,
        turn_id: str,
        step: int,
        response: ProviderResponse,
        redacted_count: int,
    ) -> None:
        """子代理模型调用也记账与外发审计，但不往主事件日志落事件（F-62）。"""
        model = response.model or self._config.provider.model
        cost_usd = calculate_cost_usd(
            input_tokens=response.usage.input_tokens,
            cached_tokens=response.usage.cached_tokens,
            output_tokens=response.usage.output_tokens,
            input_usd_per_1m=self._config.provider.price_input_usd_per_1m,
            output_usd_per_1m=self._config.provider.price_output_usd_per_1m,
            cached_input_usd_per_1m=self._config.provider.price_cached_input_usd_per_1m,
        )
        self._store.record_cost(
            CostEntry(
                session_id=session.id,
                turn_id=turn_id,
                step=step,
                model=model,
                input_tokens=response.usage.input_tokens,
                cached_tokens=response.usage.cached_tokens,
                output_tokens=response.usage.output_tokens,
                cost_usd=cost_usd,
                ts=now_iso(),
            )
        )
        self._audit_store.record(
            session_id=session.id,
            category="outbound",
            action="subagent",
            actor="system",
            target=model,
            decision="redacted" if redacted_count else "allow",
            detail={
                "model": model,
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
                "redacted_count": redacted_count,
                "session_id": session.id,
                "turn_id": turn_id,
                "step": step,
                "ts": now_iso(),
            },
        )

    def _account_summary_response(
        self,
        session: Session,
        turn_id: str,
        step: int,
        response: ProviderResponse,
        redacted_count: int,
    ) -> None:
        """摘要调用也记账本与外发审计，成本与 token 不脱离 `summarize_costs` 口径。"""
        model = response.model or self._summary_model()
        cost_usd = calculate_cost_usd(
            input_tokens=response.usage.input_tokens,
            cached_tokens=response.usage.cached_tokens,
            output_tokens=response.usage.output_tokens,
            input_usd_per_1m=self._config.provider.price_input_usd_per_1m,
            output_usd_per_1m=self._config.provider.price_output_usd_per_1m,
            cached_input_usd_per_1m=self._config.provider.price_cached_input_usd_per_1m,
        )
        self._store.record_cost(
            CostEntry(
                session_id=session.id,
                turn_id=turn_id,
                step=step,
                model=model,
                input_tokens=response.usage.input_tokens,
                cached_tokens=response.usage.cached_tokens,
                output_tokens=response.usage.output_tokens,
                cost_usd=cost_usd,
                ts=now_iso(),
            )
        )
        self._audit(
            session,
            category="outbound",
            action="summarize",
            actor="system",
            target=model,
            decision="redacted" if redacted_count else "allow",
            detail={
                "model": model,
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
                "redacted_count": redacted_count,
                "session_id": session.id,
                "turn_id": turn_id,
                "step": step,
                "ts": now_iso(),
            },
        )

    async def _request_model(
        self,
        session: Session,
        turn_id: str,
        step: int,
        *,
        messages: list[dict[str, Any]],
        definitions: list[ToolDefinition],
        max_tokens: int,
    ) -> tuple[ProviderResponse, int]:
        """流式请求模型（F-05）：文本增量落 `assistant/text_delta`，定稿取 `done` 分片。

        流中途出错时已落的事件不回滚（append-only），但不落 `assistant/message`。
        F-20：发往模型前先脱敏，返回 (响应, 脱敏计数)。
        """
        pending = ""
        response: ProviderResponse | None = None
        send_messages = messages
        redacted_count = 0
        if self._config.safety.redact.enabled:
            send_messages, redacted_count = redact_messages(messages)

        def flush() -> None:
            nonlocal pending
            if pending:
                self._emit(
                    session,
                    "assistant/text_delta",
                    {"turn_id": turn_id, "step": step, "delta": pending},
                )
                pending = ""

        frame = self._begin_span(
            turn_id, self._step_parent_id(session.id, turn_id), "model.request"
        )
        stream = self._stream.stream(
            messages=send_messages,
            tools=tool_specs(definitions),
            model=self._config.provider.model,
            temperature=self._config.provider.temperature,
            max_tokens=max_tokens,
            timeout_s=self._config.provider.timeout_s,
        )
        try:
            async for chunk in stream:
                if chunk.type == "text_delta" and chunk.text:
                    pending += chunk.text
                    if len(pending) >= DELTA_FLUSH_CHARS:
                        flush()
                elif chunk.type == "done":
                    flush()
                    response = chunk.response
        except asyncio.CancelledError:
            self._end_span(
                session,
                frame,
                {"ok": False, "error_code": "CANCELLED", "step": step},
            )
            raise
        except ProviderError as exc:
            self._end_span(
                session,
                frame,
                {"ok": False, "error_code": exc.code, "step": step},
            )
            raise
        finally:
            # 被中断时显式收尾：否则生成器挂着，HTTP 连接要等 GC 才关
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                await aclose()

        if response is None:
            self._end_span(
                session,
                frame,
                {
                    "ok": False,
                    "error_code": "PROVIDER_BAD_RESPONSE",
                    "step": step,
                },
            )
            raise ProviderError(
                "PROVIDER_BAD_RESPONSE", "模型流没有给出结束分片", recoverable=False
            )
        self._end_span(
            session,
            frame,
            {
                "ok": True,
                "step": step,
                "model": response.model,
                "finish_reason": response.finish_reason,
                "input_tokens": response.usage.input_tokens,
                "cached_tokens": response.usage.cached_tokens,
                "output_tokens": response.usage.output_tokens,
            },
        )
        return response, redacted_count

    async def _run_tool(
        self, session: Session, turn_id: str, step: int, call: ToolCall
    ) -> int:
        tool = self._registry.get(call.name)
        self._emit(
            session,
            "tool/call_requested",
            {
                "turn_id": turn_id,
                "step": step,
                "tool_call_id": call.id,
                "name": call.name,
                "args": call.args,
                # 未知工具按最高风险记录，由注册表回错误给模型
                "risk": tool.risk if tool else "high_risk",
            },
        )
        tool_span = self._begin_span(
            turn_id,
            self._step_parent_id(session.id, turn_id),
            f"tool.{call.name}",
        )
        # 安全网关：高危命令必须人工审批（F-17）；工具内部不做权限判断
        if tool is not None and call.name == "bash":
            command = str(call.args.get("command", ""))
            verdict = classify_command(
                command, extra_patterns=self._config.safety.high_risk_patterns
            )
            if verdict.risk == "high_risk":
                allowed, deny_reason = await self._approval_gate(
                    session, turn_id, step, call, command, verdict.reason
                )
                if not allowed:
                    self._store.record_tool_output(session, call.id, deny_reason)
                    self._emit(
                        session,
                        "tool/call_blocked",
                        {
                            "tool_call_id": call.id,
                            "blocker": "approval",
                            "reason": deny_reason,
                        },
                    )
                    self._audit(
                        session,
                        category="block",
                        action="tool_blocked",
                        actor="system",
                        target=call.name,
                        decision="deny",
                        detail={
                            "blocker": "approval",
                            "reason": deny_reason,
                            "tool_call_id": call.id,
                        },
                    )
                    self._end_span(
                        session,
                        tool_span,
                        {
                            "ok": False,
                            "blocked": True,
                            "blocker": "approval",
                            "step": step,
                            "tool_name": call.name,
                            "tool_call_id": call.id,
                        },
                    )
                    return 0

        # 写操作前拍快照（F-24）：只读工具不动工作区，跳过以避免每次调用都跑 git
        if (
            self._checkpoints is not None
            and tool is not None
            and tool.risk != "readonly"
        ):
            try:
                await self._checkpoints.prepare_turn(session, turn_id)
            except Exception:
                logger.exception("准备检查点失败")

        self._emit(
            session,
            "tool/call_started",
            {"tool_call_id": call.id, "started_at": now_iso()},
        )

        started = time.monotonic()
        running = asyncio.create_task(
                self._registry.dispatch(
                    call.name,
                    self._tool_context(session, turn_id, step, call.id),
                    call.args,
                )
        )
        interruptible = tool is not None and getattr(tool, "interruptible", False)
        try:
            if interruptible:
                # 取消传到执行世界，由它杀进程组（04-engine-context.md 1.4）
                output = await running
            else:
                try:
                    output = await asyncio.shield(running)
                except asyncio.CancelledError:
                    # 文件工具不中断（原子性优先）：等它做完，轮次收尾靠中断标记
                    output = await running
        except asyncio.CancelledError:
            duration_ms = int((time.monotonic() - started) * 1000)
            self._emit(
                session,
                "tool/call_finished",
                {
                    "tool_call_id": call.id,
                    "ok": False,
                    "duration_ms": duration_ms,
                    "output_summary": "已取消",
                    "truncated": False,
                    "error_code": "CANCELLED",
                    "reason": "cancelled",
                },
            )
            log(
                logger,
                "工具被取消",
                tool_name=call.name,
                duration_ms=duration_ms,
                tool_call_id=call.id,
            )
            self._end_span(
                session,
                tool_span,
                {
                    "ok": False,
                    "error_code": "CANCELLED",
                    "step": step,
                    "tool_name": call.name,
                    "tool_call_id": call.id,
                },
            )
            raise
        except Exception as exc:
            # 工具层约定不抛异常；真抛了按失败记录，不终止轮次
            output = ToolOutput(ok=False, text=f"工具执行异常：{exc}")
        duration_ms = int((time.monotonic() - started) * 1000)

        redacted_count = 0
        if self._config.safety.redact.enabled:
            redacted = redact_text(output.text)
            if redacted.total:
                output = ToolOutput(
                    ok=output.ok,
                    text=redacted.text,
                    truncated=output.truncated,
                    artifacts=output.artifacts,
                    meta=output.meta,
                )
                redacted_count = redacted.total
        self._store.record_tool_output(session, call.id, output.text)
        code = str(output.meta.get("code", ""))
        self._emit_sandbox_error(session, output)
        if not output.ok and code in _BLOCKERS:
            self._emit(
                session,
                "tool/call_blocked",
                {
                    "tool_call_id": call.id,
                    "blocker": _BLOCKERS[code],
                    "reason": output.text,
                },
            )
            self._audit(
                session,
                category="block",
                action="tool_blocked",
                actor="system",
                target=call.name,
                decision="deny",
                detail={
                    "blocker": _BLOCKERS[code],
                    "reason": output.text,
                    "tool_call_id": call.id,
                },
            )
            log(
                logger,
                "工具被拦截",
                tool_name=call.name,
                blocker=_BLOCKERS[code],
                reason=output.text,
                tool_call_id=call.id,
            )
            self._end_span(
                session,
                tool_span,
                {
                    "ok": False,
                    "blocked": True,
                    "blocker": _BLOCKERS[code],
                    "error_code": code,
                    "step": step,
                    "tool_name": call.name,
                    "tool_call_id": call.id,
                },
            )
            return redacted_count

        self._emit(
            session,
            "tool/call_finished",
            {
                "tool_call_id": call.id,
                "ok": output.ok,
                "duration_ms": duration_ms,
                "output_summary": output.text[:OUTPUT_SUMMARY_LIMIT],
                "truncated": output.truncated,
                "error_code": code or None,
            },
        )
        # F-31：todo_write 成功后把完整清单落事件（前端面板与动态后缀都以事件为准）
        if output.ok and call.name == "todo_write":
            todo_items = output.meta.get("todo_items")
            if isinstance(todo_items, list):
                self._emit(
                    session,
                    "todo/updated",
                    {"turn_id": turn_id, "step": step, "items": todo_items},
                )
        # F-30：技能首次加载落事件（会话已加载集合与上限从事件还原）
        if output.ok and call.name == "read_skill" and output.meta.get("newly_loaded"):
            skill_name = str(output.meta.get("skill") or "")
            if skill_name:
                self._emit(
                    session,
                    "context/skill_loaded",
                    {
                        "turn_id": turn_id,
                        "step": step,
                        "skill": skill_name,
                        "tokens": int(output.meta.get("tokens") or 0),
                    },
                )
        log(
            logger,
            "工具执行结束",
            tool_name=call.name,
            ok=output.ok,
            duration_ms=duration_ms,
            tool_call_id=call.id,
        )
        span_attrs: dict[str, Any] = {
            "ok": output.ok,
            "step": step,
            "tool_name": call.name,
            "tool_call_id": call.id,
        }
        if code:
            span_attrs["error_code"] = code
        self._end_span(session, tool_span, span_attrs)
        return redacted_count

    async def _approval_gate(
        self,
        session: Session,
        turn_id: str,
        step: int,
        call: ToolCall,
        command: str,
        risk_reason: str,
    ) -> tuple[bool, str]:
        """高危命令审批：挂起等待决定、超时按拒绝；返回 (是否放行, 拒绝原因)。"""
        if self._approvals.is_granted(
            session_id=session.id,
            kind="command",
            tool_name=call.name,
            target=command,
            pattern=risk_reason,
        ):
            return True, ""
        approval = self._approvals.create(
            session_id=session.id,
            turn_id=turn_id,
            tool_call_id=call.id,
            kind="command",
            target=command,
            risk="high_risk",
            reason=f"命令被判定为高危：{risk_reason}",
            timeout_s=self._config.safety.approval_timeout_s,
        )
        self._emit(
            session,
            "approval/requested",
            {
                "approval_id": approval.id,
                "tool_call_id": call.id,
                "kind": approval.kind,
                "target": approval.target,
                "risk": approval.risk,
                "reason": approval.reason,
                "expires_at": approval.expires_at,
            },
        )
        self._audit(
            session,
            category="approval",
            action="requested",
            actor="system",
            target=command,
            decision="pending",
            detail={
                "approval_id": approval.id,
                "risk": approval.risk,
                "reason": approval.reason,
                "tool_call_id": call.id,
            },
        )
        try:
            decision = await self._approvals.wait(
                approval.id, timeout_s=self._config.safety.approval_timeout_s
            )
        except asyncio.CancelledError:
            expired = self._approvals.expire(approval.id)
            if expired is not None and expired.status == "expired":
                self._emit(
                    session,
                    "approval/expired",
                    {"approval_id": approval.id, "expired_at": now_iso()},
                )
                self._audit(
                    session,
                    category="approval",
                    action="expired",
                    actor="system",
                    target=command,
                    decision="deny",
                    detail={
                        "approval_id": approval.id,
                        "reason": "turn_interrupted",
                    },
                )
            raise
        if decision.status == "approved":
            self._emit(
                session,
                "approval/decided",
                {
                    "approval_id": decision.id,
                    "decision": "approve",
                    "scope": decision.scope,
                    "note": decision.decision_note,
                    "decided_at": decision.decided_at,
                },
            )
            self._audit(
                session,
                category="approval",
                action="decided",
                actor="user",
                target=command,
                decision="allow",
                detail={
                    "approval_id": decision.id,
                    "scope": decision.scope,
                    "note": decision.decision_note,
                },
            )
            if decision.scope in ("session", "pattern"):
                self._approvals.add_grant(
                    session_id=session.id,
                    kind=decision.kind,
                    tool_name=call.name,
                    target=command,
                    scope=decision.scope,
                    pattern=risk_reason,
                )
            return True, ""
        if decision.status == "rejected":
            self._emit(
                session,
                "approval/decided",
                {
                    "approval_id": decision.id,
                    "decision": "reject",
                    "scope": decision.scope,
                    "note": decision.decision_note,
                    "decided_at": decision.decided_at,
                },
            )
            self._audit(
                session,
                category="approval",
                action="decided",
                actor="user",
                target=command,
                decision="deny",
                detail={
                    "approval_id": decision.id,
                    "note": decision.decision_note,
                },
            )
            note = (decision.decision_note or "").strip()
            reason = note or "用户拒绝了该操作"
            return False, f"审批被拒绝：{reason}。该命令未执行，请改用其他方式或说明卡在哪里"
        self._emit(
            session,
            "approval/expired",
            {"approval_id": decision.id, "expired_at": now_iso()},
        )
        self._audit(
            session,
            category="approval",
            action="expired",
            actor="system",
            target=command,
            decision="deny",
            detail={"approval_id": decision.id},
        )
        return False, "审批超时未确认，按拒绝处理：该高危命令未执行"

    def _budget_remaining_ratio(self, session: Session) -> float | None:
        """传给动态后缀的预算余量比例；未设预算时返回 None。"""
        budget = self._quota.quota(session).session_usd
        if budget <= 0:
            return None
        summary = summarize_costs(
            self._store.list_costs(session.id), budget_usd=budget
        )
        return max(0.0, (budget - float(summary["session_usd"])) / budget)

    def _budget_warned(self, session: Session) -> bool:
        return any(
            event.type == "budget/exceeded"
            and event.payload.get("action") == "warn"
            for event in session.events
        )

    def _emit_budget_exceeded(
        self,
        session: Session,
        *,
        limit: float | int,
        actual: float | int,
        action: str,
        unit: str,
    ) -> None:
        self._emit(
            session,
            "budget/exceeded",
            {"limit": limit, "actual": actual, "action": action, "unit": unit},
        )

    async def _stop_for_budget(
        self,
        session: Session,
        turn_id: str,
        *,
        steps: int,
        limit: float | int,
        actual: float | int,
        unit: str,
    ) -> None:
        """预算闸门自动停（F-40）：先落告警事件，再落成本汇总并结束轮次。"""
        await self._finish_checkpoint(session, turn_id)
        self._emit_budget_exceeded(
            session, limit=limit, actual=actual, action="stop", unit=unit
        )
        self._emit_budget(session, turn_id)
        self._emit(
            session,
            "turn/finished",
            {"turn_id": turn_id, "steps": steps, "stop_reason": "budget"},
        )

    async def _cost_gate(self, session: Session, turn_id: str, steps: int) -> bool:
        """会话费用闸门（F-40）：达到上限自动停；首次达到 warn_ratio 落一次预警。"""
        quota = self._quota.quota(session)
        budget = quota.session_usd
        if budget <= 0:
            return False
        summary = summarize_costs(
            self._store.list_costs(session.id), budget_usd=budget
        )
        total = float(summary["session_usd"])
        if total >= budget:
            await self._stop_for_budget(
                session,
                turn_id,
                steps=steps,
                limit=round(float(budget), 6),
                actual=total,
                unit="usd",
            )
            return True
        warn_ratio = quota.warn_ratio
        if (
            warn_ratio > 0
            and total >= budget * warn_ratio
            and not self._budget_warned(session)
        ):
            self._emit_budget_exceeded(
                session,
                limit=round(float(budget), 6),
                actual=total,
                action="warn",
                unit="usd",
            )
        return False

    def _emit_sandbox_error(self, session: Session, output: ToolOutput) -> None:
        """执行世界异常落 `sandbox/error`（F-40）；tool 输出只留摘要。"""
        meta = output.meta
        killed = meta.get("killed_reason")
        kind: str | None = None
        if str(meta.get("code", "")) == "SANDBOX_UNAVAILABLE":
            kind = "container_start" if "容器启动失败" in output.text else "exec"
        elif killed == "pids_limit":
            kind = "exec"
        elif killed in ("timeout", "oom"):
            kind = killed
        if kind is None:
            return
        self._emit(
            session,
            "sandbox/error",
            {"kind": kind, "message": output.text[:OUTPUT_SUMMARY_LIMIT]},
        )

    def _emit_budget(self, session: Session, turn_id: str) -> None:
        """轮次收尾落成本汇总（F-37）；账本是权威，事件供前端与重放投影。"""
        summary = summarize_costs(
            self._store.list_costs(session.id),
            budget_usd=self._quota.quota(session).session_usd,
            turn_id=turn_id,
        )
        self._emit(
            session,
            "budget/updated",
            {
                "session_total_usd": summary["session_usd"],
                "turn_usd": summary["turn_usd"],
                "budget_usd": summary["budget_usd"],
                "remaining_usd": summary["remaining_usd"],
            },
        )

    async def _finish_checkpoint(self, session: Session, turn_id: str) -> None:
        """轮次有实际文件改动时建检查点；检查点失败不终止轮次（工作区改动保留）。"""
        if self._checkpoints is None:
            return
        try:
            await self._checkpoints.finish_turn(session, turn_id)
        except Exception:
            logger.exception("轮次结束创建检查点失败")

    def _audit(
        self,
        session: Session,
        *,
        category: str,
        action: str,
        actor: str,
        target: str | None,
        decision: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        event = self._audit_store.record(
            session_id=session.id,
            category=category,
            action=action,
            actor=actor,
            target=target,
            decision=decision,
            detail=detail or {},
        )
        self._emit(
            session,
            "audit/recorded",
            {
                "audit_id": event.id,
                "category": event.category,
                "action": event.action,
                "decision": event.decision,
            },
        )

    def _tool_context(
        self,
        session: Session,
        turn_id: str,
        step: int,
        tool_call_id: str | None = None,
    ) -> ToolContext:
        world = self._sandbox.world(session.id, session.workdir)
        workdir = CONTAINER_WORKDIR if world.mode() == "container" else session.workdir
        output_callback: Callable[[str], None] | None = None
        if self._on_terminal_output is not None:
            emitter = self._on_terminal_output
            redact_enabled = self._config.safety.redact.enabled

            def output_callback(text: str) -> None:
                if redact_enabled:
                    text = redact_text(text).text
                if text:
                    emitter(
                        session.id,
                        {"tool_call_id": tool_call_id, "text": text},
                    )

        loaded_skills: list[str] = []
        loaded_tokens = 0
        for event in session.events:
            if event.type != "context/skill_loaded":
                continue
            skill_name = str(event.payload.get("skill") or "")
            if skill_name and skill_name not in loaded_skills:
                loaded_skills.append(skill_name)
                loaded_tokens += int(event.payload.get("tokens") or 0)
        return ToolContext(
            session_id=session.id,
            turn_id=turn_id,
            step=step,
            workdir=workdir,
            host_workdir=session.workdir,
            world=world,
            read_tracker=self._read_trackers.setdefault(session.id, ReadTracker()),
            max_output_bytes=self._config.tools.max_output_bytes,
            read_default_lines=self._config.tools.read_default_lines,
            bash_timeout_s=self._config.tools.bash_timeout_s,
            max_file_bytes=self._config.safety.max_file_bytes,
            protect_globs=tuple(self._config.safety.protect_globs),
            output_callback=output_callback,
            compact_callback=lambda reason: self._compact_context(
                session, turn_id, step, reason
            ),
            subagent_callback=lambda task, max_steps: self._run_subagent(
                session, turn_id, step, task, max_steps
            ),
            loaded_skills=tuple(loaded_skills),
            loaded_skill_tokens=loaded_tokens,
        )

    def _begin_span(
        self, turn_id: str, parent_id: str | None, name: str
    ) -> _SpanFrame:
        return _SpanFrame(
            span_id=str(uuid.uuid4()),
            turn_id=turn_id,
            parent_id=parent_id,
            name=name,
            start=now_iso(),
            started=time.monotonic(),
        )

    def _end_span(
        self,
        session: Session,
        frame: _SpanFrame | None,
        attrs: dict[str, Any] | None = None,
    ) -> None:
        """落一条 span；span 是观测数据，写失败只记日志、不影响轮次（F-38）。"""
        if frame is None:
            return
        span = Span(
            span_id=frame.span_id,
            session_id=session.id,
            turn_id=frame.turn_id,
            parent_id=frame.parent_id,
            name=frame.name,
            start=frame.start,
            duration_ms=max(0, int((time.monotonic() - frame.started) * 1000)),
            attrs=dict(attrs or {}),
        )
        try:
            self._store.create_span(span)
        except Exception:
            logger.exception("记录 span 失败")

    def _step_parent_id(self, session_id: str, turn_id: str) -> str | None:
        active = self._active.get(session_id)
        if active is None or active.turn_id != turn_id:
            return None
        if active.open_step is not None:
            return active.open_step.span_id
        return active.root_span.span_id if active.root_span else None

    @staticmethod
    def _turn_outcome(session: Session, turn_id: str) -> tuple[str, str | None]:
        for event in reversed(session.events):
            if event.payload.get("turn_id") != turn_id:
                continue
            if event.type == "turn/finished":
                return "finished", str(event.payload.get("stop_reason") or "")
            if event.type == "turn/interrupted":
                return "interrupted", None
            if event.type == "turn/failed":
                return "failed", str(event.payload.get("error_code") or "")
        return "unknown", None

    def _emit(self, session: Session, event_type: str, payload: dict[str, Any]) -> None:
        self._store.append(session, event_type, payload)
