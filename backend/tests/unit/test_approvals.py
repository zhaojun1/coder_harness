"""F-17 审批状态机：状态只能由服务端推进，重复决定 / 过期 / 持久化。"""

from __future__ import annotations

import pytest

from app.safety import (
    ApprovalAlreadyDecided,
    ApprovalExpired,
    ApprovalManager,
    ApprovalValidationError,
)
from app.store.base import Approval, now_iso
from app.store.memory import SessionStore
from app.store.sqlite import SqliteSessionStore

pytestmark = pytest.mark.unit


def _manager(store_cls=SessionStore, tmp_path=None):
    if store_cls is SqliteSessionStore:
        store = SqliteSessionStore(tmp_path / "events.db")
        session = store.create(workdir="/workspace/proj")
    else:
        store = SessionStore()
        session = store.create(workdir="/workspace/proj")
    return store, session, ApprovalManager(store)


def _create(manager, session, *, timeout_s=300):
    return manager.create(
        session_id=session.id,
        turn_id="t1",
        tool_call_id="c1",
        kind="command",
        target="rm -rf build",
        risk="high_risk",
        reason="递归删除",
        timeout_s=timeout_s,
    )


def test_approve_requires_valid_scope_and_reject_sets_status(tmp_path):
    store, session, manager = _manager(SqliteSessionStore, tmp_path)
    approval = _create(manager, session)
    with pytest.raises(ApprovalValidationError):
        manager.decide(session.id, approval.id, decision="approve")
    with pytest.raises(ApprovalValidationError):
        manager.decide(session.id, approval.id, decision="approve", scope="bogus")
    with pytest.raises(ApprovalValidationError):
        manager.decide(session.id, approval.id, decision="maybe")

    decided = manager.decide(
        session.id, approval.id, decision="reject", note="不要删"
    )
    assert decided.status == "rejected"
    assert decided.decision_note == "不要删"
    assert decided.decided_at is not None
    with pytest.raises(ApprovalAlreadyDecided):
        manager.decide(session.id, approval.id, decision="reject")
    store.close()


def test_expired_approval_cannot_be_approved(tmp_path):
    store, session, manager = _manager(SqliteSessionStore, tmp_path)
    approval = _create(manager, session, timeout_s=0)
    import asyncio

    result = asyncio.run(manager.wait(approval.id, timeout_s=0))
    assert result.status == "expired"
    with pytest.raises(ApprovalExpired):
        manager.decide(
            session.id, approval.id, decision="approve", scope="once"
        )
    store.close()


def test_pending_approval_survives_restart(tmp_path):
    store, session, manager = _manager(SqliteSessionStore, tmp_path)
    approval = _create(manager, session)
    store.close()

    reopened = SqliteSessionStore(tmp_path / "events.db")
    try:
        restored = reopened.get_approval(approval.id)
        assert restored is not None
        assert restored.status == "pending"
        assert restored.target == "rm -rf build"
        assert [item.id for item in reopened.list_approvals(session.id, "pending")] == [
            approval.id
        ]
        # 条件更新兜底：已决定的审批不能被二次改写
        first = reopened.update_approval_if_pending(
            approval.id, status="rejected", decided_at=now_iso()
        )
        second = reopened.update_approval_if_pending(
            approval.id, status="approved", scope="once", decided_at=now_iso()
        )
        assert first is not None and first.status == "rejected"
        assert second is None
    finally:
        reopened.close()


def test_memory_store_matches_approval_contract():
    store, session, manager = _manager()
    approval = _create(manager, session)
    assert [item.id for item in store.list_approvals(session.id)] == [approval.id]
    updated = store.update_approval_if_pending(
        approval.id, status="approved", scope="once", decided_at=now_iso()
    )
    assert updated is not None and updated.status == "approved"
    assert store.update_approval_if_pending(approval.id, status="rejected") is None


def test_scope_grants_match_session_and_pattern():
    store, session, manager = _manager()
    manager.add_grant(
        session_id=session.id,
        kind="command",
        tool_name="bash",
        target="rm -rf build",
        scope="pattern",
    )
    assert manager.is_granted(
        session_id=session.id, kind="command", tool_name="bash", target="rm -rf build"
    )
    assert manager.is_granted(
        session_id=session.id,
        kind="command",
        tool_name="bash",
        target="rm -rf dist",
    )
    assert not manager.is_granted(
        session_id="other", kind="command", tool_name="bash", target="rm -rf build"
    )


def test_pattern_grant_is_scoped_to_same_risk_reason():
    store, session, manager = _manager()
    manager.add_grant(
        session_id=session.id,
        kind="command",
        tool_name="bash",
        target="git reset --hard HEAD~1",
        scope="pattern",
        pattern="git reset --hard 会覆盖未提交改动",
    )
    assert manager.is_granted(
        session_id=session.id,
        kind="command",
        tool_name="bash",
        target="git reset --hard HEAD",
        pattern="git reset --hard 会覆盖未提交改动",
    )
    assert not manager.is_granted(
        session_id=session.id,
        kind="command",
        tool_name="bash",
        target="git push --force origin main",
        pattern="git push --force 会覆盖远端历史",
    )
    # session 授权只认完全相同的命令
    manager.add_grant(
        session_id=session.id,
        kind="command",
        tool_name="bash",
        target="rm -rf build",
        scope="session",
    )
    assert manager.is_granted(
        session_id=session.id,
        kind="command",
        tool_name="bash",
        target="rm -rf build",
    )
    assert not manager.is_granted(
        session_id=session.id,
        kind="command",
        tool_name="bash",
        target="rm -rf dist",
        pattern="递归删除目录（rm -r / rm -rf）",
    )
