"""会话与事件的共享类型与仓储接口（store 层最底层）。

内存态（`app.store.memory`）与 SQLite（`app.store.sqlite`）实现同一接口，
路由与引擎只依赖这里，不直接碰存储（architecture.md 第 1 节）。
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

SCHEMA_VERSION = 1


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class EventSeqGapError(RuntimeError):
    """事件 `seq` 不连续：数据损坏，调用方应停止投影（03-api.md 第 9 节）。"""


@dataclass(frozen=True)
class Event:
    event_id: str
    session_id: str
    seq: int
    ts: str
    type: str
    schema_version: int
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "session_id": self.session_id,
            "seq": self.seq,
            "ts": self.ts,
            "type": self.type,
            "schema_version": self.schema_version,
            "payload": self.payload,
        }


@dataclass
class Session:
    id: str
    workdir: str
    title: str
    sandbox_mode: str
    created_at: str
    updated_at: str
    status: str = "active"
    events: list[Event] = field(default_factory=list)
    # 工具输出全文：事件里只留摘要（02-data-model.md 3.3），送模型的全文放这里
    tool_outputs: dict[str, str] = field(default_factory=dict)
    active_turn_id: str | None = None
    # 由 store 维护：列表接口不必为了拿 last_seq 载入全部事件
    last_seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        """会话对象，字段与 03-api.md 第 3 节一致。"""
        return {
            "id": self.id,
            "title": self.title,
            "workdir": self.workdir,
            "sandbox_mode": self.sandbox_mode,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_seq": self.last_seq,
            "active_turn_id": self.active_turn_id,
        }


def new_event_id() -> str:
    return str(uuid.uuid4())


@dataclass
class Checkpoint:
    id: str
    session_id: str
    turn_id: str
    git_ref: str
    files_changed: int
    created_at: str
    rolled_back_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "checkpoint_id": self.id,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "git_ref": self.git_ref,
            "files_changed": self.files_changed,
            "created_at": self.created_at,
            "rolled_back_at": self.rolled_back_at,
        }


@dataclass
class CostEntry:
    """成本账本一行（02-data-model.md 2.7）；一次模型请求一条。"""

    session_id: str
    turn_id: str
    step: int
    model: str
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    cost_usd: float
    ts: str
    id: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "step": self.step,
            "model": self.model,
            "input_tokens": self.input_tokens,
            "cached_tokens": self.cached_tokens,
            "output_tokens": self.output_tokens,
            "cost_usd": self.cost_usd,
            "ts": self.ts,
        }


@dataclass
class Span:
    """trace span（F-38，03-api.md 第 8 节）：turn → step → model / tool 的树。"""

    span_id: str
    session_id: str
    turn_id: str
    parent_id: str | None
    name: str
    start: str
    duration_ms: int
    attrs: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "span_id": self.span_id,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "parent_id": self.parent_id,
            "name": self.name,
            "start": self.start,
            "duration_ms": self.duration_ms,
            "attrs": self.attrs,
        }


@dataclass
class Approval:
    """审批单（02-data-model.md 2.4）；状态只能由服务端状态机推进（ADR-05）。"""

    id: str
    session_id: str
    turn_id: str
    tool_call_id: str
    kind: str
    target: str
    risk: str
    reason: str
    status: str
    created_at: str
    expires_at: str
    scope: str | None = None
    decision_note: str | None = None
    decided_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.id,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "tool_call_id": self.tool_call_id,
            "kind": self.kind,
            "target": self.target,
            "risk": self.risk,
            "reason": self.reason,
            "status": self.status,
            "scope": self.scope,
            "decision_note": self.decision_note,
            "created_at": self.created_at,
            "decided_at": self.decided_at,
            "expires_at": self.expires_at,
        }


class EventStore(Protocol):
    """会话与事件的仓储接口；两种实现必须保持一致。"""

    def create(
        self, *, workdir: str, title: str = "", sandbox_mode: str = "container"
    ) -> Session: ...

    def list(self) -> list[Session]: ...

    def get(self, session_id: str) -> Session | None: ...

    def update(
        self,
        session: Session,
        *,
        title: str | None = None,
        status: str | None = None,
        sandbox_mode: str | None = None,
    ) -> Session: ...

    def append(self, session: Session, event_type: str, payload: dict[str, Any]) -> Event: ...

    def record_tool_output(
        self, session: Session, tool_call_id: str, text: str
    ) -> None: ...

    # ---- 审批（F-17） ----
    def create_approval(self, approval: Approval) -> Approval: ...

    def get_approval(self, approval_id: str) -> Approval | None: ...

    def list_approvals(
        self, session_id: str, status: str | None = None
    ) -> list[Approval]: ...

    def update_approval_if_pending(
        self,
        approval_id: str,
        *,
        status: str,
        scope: str | None = None,
        decision_note: str | None = None,
        decided_at: str | None = None,
    ) -> Approval | None: ...

    # ---- 检查点（F-24） ----
    def create_checkpoint(self, checkpoint: Checkpoint) -> Checkpoint: ...

    def get_checkpoint(self, checkpoint_id: str) -> Checkpoint | None: ...

    def list_checkpoints(self, session_id: str) -> list[Checkpoint]: ...

    def mark_checkpoint_rolled_back(
        self, checkpoint_id: str, rolled_back_at: str
    ) -> Checkpoint | None: ...

    # ---- 成本账本（F-37） ----
    def record_cost(self, entry: CostEntry) -> CostEntry: ...

    def list_costs(self, session_id: str) -> list[CostEntry]: ...

    # ---- trace span（F-38） ----
    def create_span(self, span: Span) -> Span: ...

    def list_spans(self, session_id: str, turn_id: str | None = None) -> list[Span]: ...

    def events_after(self, session: Session, after_seq: int, limit: int) -> list[Event]: ...

    def subscribe(self, session_id: str) -> asyncio.Queue[Event]: ...

    def unsubscribe(self, session_id: str, queue: asyncio.Queue[Event]) -> None: ...

    def healthy(self) -> bool: ...
