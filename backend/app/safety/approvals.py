"""审批状态机（F-17，docs/security.md 第 7 节）。

pending ──approve──> approved
   ├──reject──────> rejected（理由回给模型）
   └──timeout─────> expired（按拒绝处理）

只有服务端可写状态（ADR-05）：模型与插件只能通过 API 提交 decide，
状态迁移与落库都在本模块完成；重复决定 / 过期由存储层条件更新兜底。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

from app.store.base import Approval, EventStore, now_iso

SCOPES = frozenset({"once", "session", "pattern"})


class ApprovalError(RuntimeError):
    code = "APPROVAL_ERROR"


class ApprovalNotFound(ApprovalError):
    code = "NOT_FOUND"


class ApprovalValidationError(ApprovalError):
    code = "VALIDATION_ERROR"


class ApprovalAlreadyDecided(ApprovalError):
    code = "APPROVAL_ALREADY_DECIDED"


class ApprovalExpired(ApprovalError):
    code = "APPROVAL_EXPIRED"


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="milliseconds")


class ApprovalManager:
    def __init__(self, store: EventStore) -> None:
        self._store = store
        self._waiters: dict[str, asyncio.Future[Approval]] = {}
        # scope=session / pattern 的授权只影响本进程内后续判定；重启后重新审批更安全
        # 每条授权带 scope：session 只认完全相同的命令，pattern 只认同一高危判定原因
        self._grants: set[tuple[str, str, str, str, str]] = set()

    def create(
        self,
        *,
        session_id: str,
        turn_id: str,
        tool_call_id: str,
        kind: str,
        target: str,
        risk: str,
        reason: str,
        timeout_s: int | float,
    ) -> Approval:
        now = datetime.now(timezone.utc)
        approval = Approval(
            id=str(uuid.uuid4()),
            session_id=session_id,
            turn_id=turn_id,
            tool_call_id=tool_call_id,
            kind=kind,
            target=target,
            risk=risk,
            reason=reason,
            status="pending",
            created_at=_iso(now),
            expires_at=_iso(now + timedelta(seconds=max(0, timeout_s))),
        )
        return self._store.create_approval(approval)

    def get(self, approval_id: str) -> Approval | None:
        return self._store.get_approval(approval_id)

    def list(self, session_id: str, status: str | None = None) -> list[Approval]:
        return self._store.list_approvals(session_id, status)

    def _expire(self, approval: Approval) -> Approval:
        updated = self._store.update_approval_if_pending(
            approval.id, status="expired", decided_at=now_iso()
        )
        result = updated or self._store.get_approval(approval.id) or approval
        waiter = self._waiters.get(approval.id)
        if waiter is not None and not waiter.done():
            waiter.set_result(result)
        return result

    async def wait(self, approval_id: str, *, timeout_s: int | float) -> Approval:
        approval = self._store.get_approval(approval_id)
        if approval is None:
            raise ApprovalNotFound(f"审批单不存在：{approval_id}")
        if approval.status != "pending":
            return approval
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Approval] = loop.create_future()
        self._waiters[approval_id] = future
        try:
            return await asyncio.wait_for(future, timeout=max(0, timeout_s))
        except asyncio.TimeoutError:
            current = self._store.get_approval(approval_id)
            if current is None:
                raise ApprovalNotFound(f"审批单不存在：{approval_id}") from None
            if current.status != "pending":
                return current
            return self._expire(current)
        finally:
            self._waiters.pop(approval_id, None)

    def decide(
        self,
        session_id: str,
        approval_id: str,
        *,
        decision: str,
        scope: str | None = None,
        note: str | None = None,
    ) -> Approval:
        if decision not in ("approve", "reject"):
            raise ApprovalValidationError("decision 只能是 approve 或 reject")
        if decision == "approve":
            if scope not in SCOPES:
                raise ApprovalValidationError(
                    "approve 必须带 scope：once / session / pattern"
                )
        else:
            scope = None

        approval = self._store.get_approval(approval_id)
        if approval is None or approval.session_id != session_id:
            raise ApprovalNotFound(f"审批单不存在：{approval_id}")
        if approval.status == "expired":
            raise ApprovalExpired("审批已过期，按拒绝处理")
        if approval.status != "pending":
            raise ApprovalAlreadyDecided("该审批已决定，不能重复提交")
        if datetime.now(timezone.utc) >= _parse_iso(approval.expires_at):
            self._expire(approval)
            raise ApprovalExpired("审批已过期，按拒绝处理")

        status = "approved" if decision == "approve" else "rejected"
        updated = self._store.update_approval_if_pending(
            approval_id,
            status=status,
            scope=scope,
            decision_note=note,
            decided_at=now_iso(),
        )
        if updated is None:
            current = self._store.get_approval(approval_id)
            if current is not None and current.status == "expired":
                raise ApprovalExpired("审批已过期，按拒绝处理")
            raise ApprovalAlreadyDecided("该审批已决定，不能重复提交")

        waiter = self._waiters.get(approval_id)
        if waiter is not None and not waiter.done():
            waiter.set_result(updated)
        return updated

    # ---- 始终允许（scope=session / pattern） ----

    @staticmethod
    def grant_key(scope: str, target: str, pattern: str | None = None) -> str:
        if scope == "pattern":
            if pattern:
                return pattern
            parts = target.strip().split()
            return parts[0] if parts else target
        return target

    def expire(self, approval_id: str) -> Approval | None:
        """把仍为 pending 的审批标记为 expired（中断 / 取消时收尾）。"""
        approval = self._store.get_approval(approval_id)
        if approval is None or approval.status != "pending":
            return approval
        return self._expire(approval)

    def add_grant(
        self,
        *,
        session_id: str,
        kind: str,
        tool_name: str,
        target: str,
        scope: str,
        pattern: str | None = None,
    ) -> None:
        if scope not in ("session", "pattern"):
            return
        key = self.grant_key(scope, target, pattern)
        self._grants.add((session_id, kind, tool_name, scope, key))

    def is_granted(
        self,
        *,
        session_id: str,
        kind: str,
        tool_name: str,
        target: str,
        pattern: str | None = None,
    ) -> bool:
        return (
            (session_id, kind, tool_name, "session", target) in self._grants
            or (
                session_id,
                kind,
                tool_name,
                "pattern",
                self.grant_key("pattern", target, pattern),
            )
            in self._grants
        )
