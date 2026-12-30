"""内存态会话与事件（F-01 / F-55 / F-63 的底座）。

事件是事实源（ADR-01）：append-only，`seq` 会话内连续不跳号。
M1 的 F-35 已把服务切到 `app.store.sqlite`；本模块保留为无数据库时的实现，
两者接口一致（`app.store.base.EventStore`），路由与引擎只依赖接口。
本模块是最底层，不依赖任何上层模块（architecture.md 第 1 节）。
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from app.store.base import (
    SCHEMA_VERSION,
    Approval,
    Checkpoint,
    CostEntry,
    Event,
    EventSeqGapError,
    Session,
    Span,
    new_event_id,
    now_iso,
)

__all__ = [
    "SCHEMA_VERSION",
    "Event",
    "EventSeqGapError",
    "Session",
    "SessionStore",
    "now_iso",
]


class SessionStore:
    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}
        self._subscribers: dict[str, set[asyncio.Queue[Event]]] = {}
        self._approvals: dict[str, Approval] = {}
        self._checkpoints: dict[str, Checkpoint] = {}
        self._costs: list[CostEntry] = []
        self._next_cost_id = 1
        self._spans: list[Span] = []

    def create(
        self, *, workdir: str, title: str = "", sandbox_mode: str = "container"
    ) -> Session:
        """建会话并落 `session/created`；每个会话的 seq=1 必是它，投影才有起点。"""
        ts = now_iso()
        session = Session(
            id=str(uuid.uuid4()),
            workdir=workdir,
            title=title,
            sandbox_mode=sandbox_mode,
            created_at=ts,
            updated_at=ts,
        )
        self._sessions[session.id] = session
        self.append(
            session,
            "session/created",
            {"workdir": workdir, "sandbox_mode": sandbox_mode, "title": title},
        )
        return session

    def list(self) -> list[Session]:
        """按 `updated_at` 倒序；软删的会话不出现。"""
        return sorted(
            (item for item in self._sessions.values() if item.status != "deleted"),
            key=lambda item: item.updated_at,
            reverse=True,
        )

    def get(self, session_id: str) -> Session | None:
        session = self._sessions.get(session_id)
        if session is None or session.status == "deleted":
            return None
        return session

    def update(
        self,
        session: Session,
        *,
        title: str | None = None,
        status: str | None = None,
        sandbox_mode: str | None = None,
    ) -> Session:
        changed: dict[str, Any] = {}
        if title is not None and title != session.title:
            session.title = title
            changed["title"] = title
        if status is not None and status != session.status:
            session.status = status
            changed["status"] = status
        if sandbox_mode is not None and sandbox_mode != session.sandbox_mode:
            session.sandbox_mode = sandbox_mode
            changed["sandbox_mode"] = sandbox_mode
        if changed:
            self.append(session, "session/updated", changed)
        return session

    def append(self, session: Session, event_type: str, payload: dict[str, Any]) -> Event:
        event = Event(
            event_id=new_event_id(),
            session_id=session.id,
            seq=session.last_seq + 1,
            ts=now_iso(),
            type=event_type,
            schema_version=SCHEMA_VERSION,
            payload=dict(payload),
        )
        session.events.append(event)
        session.last_seq = event.seq
        session.updated_at = event.ts
        for queue in list(self._subscribers.get(session.id, ())):
            queue.put_nowait(event)
        return event

    def record_tool_output(self, session: Session, tool_call_id: str, text: str) -> None:
        session.tool_outputs[tool_call_id] = text

    def create_approval(self, approval: Approval) -> Approval:
        self._approvals[approval.id] = approval
        return approval

    def get_approval(self, approval_id: str) -> Approval | None:
        return self._approvals.get(approval_id)

    def list_approvals(
        self, session_id: str, status: str | None = None
    ) -> list[Approval]:
        items = [
            item
            for item in self._approvals.values()
            if item.session_id == session_id
            and (status is None or item.status == status)
        ]
        return sorted(items, key=lambda item: item.created_at, reverse=True)

    def update_approval_if_pending(
        self,
        approval_id: str,
        *,
        status: str,
        scope: str | None = None,
        decision_note: str | None = None,
        decided_at: str | None = None,
    ) -> Approval | None:
        approval = self._approvals.get(approval_id)
        if approval is None or approval.status != "pending":
            return None
        approval.status = status
        approval.scope = scope
        approval.decision_note = decision_note
        approval.decided_at = decided_at
        return approval

    def create_checkpoint(self, checkpoint: Checkpoint) -> Checkpoint:
        self._checkpoints[checkpoint.id] = checkpoint
        return checkpoint

    def get_checkpoint(self, checkpoint_id: str) -> Checkpoint | None:
        return self._checkpoints.get(checkpoint_id)

    def list_checkpoints(self, session_id: str) -> list[Checkpoint]:
        items = [
            item
            for item in self._checkpoints.values()
            if item.session_id == session_id
        ]
        return sorted(items, key=lambda item: item.created_at, reverse=True)

    def mark_checkpoint_rolled_back(
        self, checkpoint_id: str, rolled_back_at: str
    ) -> Checkpoint | None:
        checkpoint = self._checkpoints.get(checkpoint_id)
        if checkpoint is None:
            return None
        checkpoint.rolled_back_at = rolled_back_at
        return checkpoint

    def record_cost(self, entry: CostEntry) -> CostEntry:
        entry.id = self._next_cost_id
        self._next_cost_id += 1
        self._costs.append(entry)
        return entry

    def list_costs(self, session_id: str) -> list[CostEntry]:
        items = [item for item in self._costs if item.session_id == session_id]
        return sorted(items, key=lambda item: (item.ts, item.id))

    def subscribe(self, session_id: str) -> asyncio.Queue[Event]:
        """SSE 用：只收订阅之后新落的事件，历史走 `events_after`。"""
        queue: asyncio.Queue[Event] = asyncio.Queue()
        self._subscribers.setdefault(session_id, set()).add(queue)
        return queue

    def unsubscribe(self, session_id: str, queue: asyncio.Queue[Event]) -> None:
        subscribers = self._subscribers.get(session_id)
        if subscribers is None:
            return
        subscribers.discard(queue)
        if not subscribers:
            self._subscribers.pop(session_id, None)

    def create_span(self, span: Span) -> Span:
        self._spans.append(span)
        return span

    def list_spans(self, session_id: str, turn_id: str | None = None) -> list[Span]:
        items = [
            item
            for item in self._spans
            if item.session_id == session_id
            and (turn_id is None or item.turn_id == turn_id)
        ]
        return sorted(items, key=lambda item: item.start)

    def events_after(self, session: Session, after_seq: int, limit: int) -> list[Event]:
        return [event for event in session.events if event.seq > after_seq][:limit]

    def healthy(self) -> bool:
        return True
