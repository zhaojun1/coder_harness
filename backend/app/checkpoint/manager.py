"""检查点编排（F-24）：轮次前快照、轮次末提交独立 ref、读 Diff、回滚。

回滚只动工作区，不改事件日志；回滚本身落 `checkpoint/rolled_back` + 审计事件。
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from app.checkpoint.diff import parse_unified_diff
from app.checkpoint.git import (
    GitError,
    commit_tree,
    diff_names,
    diff_text,
    is_git_repo,
    restore_tree,
    rev_parse,
    snapshot_tree,
    tree_of,
    update_ref,
)
from app.observability.logging import get_logger, log
from app.store.audit import AuditStore, NullAuditStore
from app.store.base import Checkpoint, EventStore, Session, now_iso

logger = get_logger("checkpoint")


class CheckpointError(RuntimeError):
    code = "CHECKPOINT_ERROR"


class CheckpointNotFound(CheckpointError):
    code = "NOT_FOUND"


class CheckpointConflict(CheckpointError):
    code = "CHECKPOINT_CONFLICT"


class CheckpointManager:
    def __init__(
        self, store: EventStore, *, audit: AuditStore | None = None
    ) -> None:
        self._store = store
        self._audit = audit or NullAuditStore()
        self._pre_turn: dict[tuple[str, str], str] = {}

    def list(self, session_id: str) -> list[Checkpoint]:
        return self._store.list_checkpoints(session_id)

    def get(self, checkpoint_id: str) -> Checkpoint | None:
        return self._store.get_checkpoint(checkpoint_id)

    def checkpoint_for_turn(self, session_id: str, turn_id: str) -> Checkpoint | None:
        for item in self._store.list_checkpoints(session_id):
            if item.turn_id == turn_id:
                return item
        return None

    async def prepare_turn(self, session: Session, turn_id: str) -> None:
        """首次写操作前拍下"该轮之前"的快照（提交对象，挂到 HEAD 下）。"""
        key = (session.id, turn_id)
        if key in self._pre_turn:
            return
        try:
            if not await is_git_repo(session.workdir):
                return
            tree = await snapshot_tree(session.workdir)
            head = await rev_parse(session.workdir, "HEAD")
            commit = await commit_tree(
                session.workdir, tree, head, f"wca: pre-turn {turn_id}"
            )
        except (OSError, GitError) as exc:
            log(
                logger,
                "准备检查点失败，已跳过",
                level=logging.WARNING,
                path=session.workdir,
                error_code="CHECKPOINT_ERROR",
            )
            logger.debug("准备检查点异常：%s", exc)
            return
        self._pre_turn[key] = commit

    async def finish_turn(self, session: Session, turn_id: str) -> Checkpoint | None:
        pre_commit = self._pre_turn.pop((session.id, turn_id), None)
        if pre_commit is None:
            return None
        try:
            tree = await snapshot_tree(session.workdir)
            changed = await diff_names(session.workdir, pre_commit, tree)
            if not changed:
                # 本轮没有实际文件改动（例如工具失败或被拦截），不建检查点
                return None
            files_changed = len(changed)
            checkpoint_id = str(uuid.uuid4())
            git_ref = f"refs/wca/checkpoints/{session.id}/{checkpoint_id}"
            commit = await commit_tree(
                session.workdir,
                tree,
                pre_commit,
                f"wca: checkpoint turn {turn_id}",
            )
            await update_ref(session.workdir, git_ref, commit)
        except (OSError, GitError) as exc:
            log(
                logger,
                "创建检查点失败，已跳过",
                level=logging.WARNING,
                path=session.workdir,
                error_code="CHECKPOINT_ERROR",
            )
            logger.debug("创建检查点异常：%s", exc)
            return None
        checkpoint = Checkpoint(
            id=checkpoint_id,
            session_id=session.id,
            turn_id=turn_id,
            git_ref=git_ref,
            files_changed=files_changed,
            created_at=now_iso(),
        )
        self._store.create_checkpoint(checkpoint)
        self._store.append(
            session,
            "checkpoint/created",
            {
                "checkpoint_id": checkpoint.id,
                "turn_id": turn_id,
                "git_ref": git_ref,
                "files_changed": files_changed,
            },
        )
        return checkpoint

    async def diff_for_turn(
        self, session: Session, turn_id: str | None
    ) -> dict[str, Any]:
        if turn_id is None:
            checkpoints = self._store.list_checkpoints(session.id)
            checkpoint = checkpoints[0] if checkpoints else None
        else:
            checkpoint = self.checkpoint_for_turn(session.id, turn_id)
        if checkpoint is None:
            return {"turn_id": turn_id, "files": [], "checkpoint_id": None}
        if not await is_git_repo(session.workdir):
            return {"turn_id": checkpoint.turn_id, "files": [], "checkpoint_id": checkpoint.id}
        try:
            commit = await rev_parse(session.workdir, checkpoint.git_ref)
            if commit is None:
                return {"turn_id": checkpoint.turn_id, "files": [], "checkpoint_id": checkpoint.id}
            parent = await rev_parse(session.workdir, f"{commit}^")
            text = await diff_text(
                session.workdir, parent or commit, commit
            )
        except (OSError, GitError) as exc:
            raise CheckpointError(f"计算 Diff 失败：{exc}") from exc
        return {
            "turn_id": checkpoint.turn_id,
            "files": parse_unified_diff(text),
            "checkpoint_id": checkpoint.id,
        }

    async def accept_turn(self, session: Session, turn_id: str) -> Checkpoint:
        checkpoint = self.checkpoint_for_turn(session.id, turn_id)
        if checkpoint is None:
            raise CheckpointNotFound(f"该轮没有检查点：{turn_id}")
        self._store.append(
            session,
            "review/decided",
            {
                "turn_id": turn_id,
                "decision": "accept",
                "checkpoint_id": checkpoint.id,
            },
        )
        return checkpoint

    async def reject_turn(self, session: Session, turn_id: str) -> tuple[Checkpoint, int]:
        checkpoint = self.checkpoint_for_turn(session.id, turn_id)
        if checkpoint is None:
            raise CheckpointNotFound(f"该轮没有检查点：{turn_id}")
        rolled, restored = await self.rollback_turn(
            session, turn_id, trigger="review_reject"
        )
        if rolled is None:
            raise CheckpointNotFound(f"该轮没有检查点：{turn_id}")
        self._store.append(
            session,
            "review/decided",
            {
                "turn_id": turn_id,
                "decision": "reject",
                "checkpoint_id": rolled.id,
            },
        )
        return rolled, restored

    async def rollback_turn(
        self, session: Session, turn_id: str, *, trigger: str
    ) -> tuple[Checkpoint | None, int]:
        checkpoint = self.checkpoint_for_turn(session.id, turn_id)
        if checkpoint is None:
            return None, 0
        if not await is_git_repo(session.workdir):
            raise CheckpointError("工作区不是 git 仓库，无法回滚")
        commit = await rev_parse(session.workdir, checkpoint.git_ref)
        if commit is None:
            raise CheckpointError("检查点提交不存在，无法回滚")
        parent = await rev_parse(session.workdir, f"{commit}^")
        if parent is None:
            raise CheckpointError("检查点缺少轮次前快照，无法回滚")
        target_tree = await tree_of(session.workdir, parent)
        restored = await self._apply_rollback(
            session, checkpoint, target_tree, trigger
        )
        return checkpoint, restored

    async def rollback_to_checkpoint(
        self, session: Session, checkpoint_id: str, *, trigger: str
    ) -> tuple[Checkpoint, int]:
        checkpoint = self._store.get_checkpoint(checkpoint_id)
        if checkpoint is None or checkpoint.session_id != session.id:
            raise CheckpointNotFound(f"检查点不存在：{checkpoint_id}")
        if not await is_git_repo(session.workdir):
            raise CheckpointError("工作区不是 git 仓库，无法回滚")
        commit = await rev_parse(session.workdir, checkpoint.git_ref)
        if commit is None:
            raise CheckpointError("检查点提交不存在，无法回滚")
        target_tree = await tree_of(session.workdir, commit)
        restored = await self._apply_rollback(
            session, checkpoint, target_tree, trigger
        )
        return checkpoint, restored

    async def _apply_rollback(
        self,
        session: Session,
        checkpoint: Checkpoint,
        target_tree: str,
        trigger: str,
    ) -> int:
        workdir = session.workdir
        current_tree = await snapshot_tree(workdir)
        # 当前树不在已知树里 = 工作区有用户自己未提交的改动，回滚会覆盖它们
        known_trees = {target_tree}
        head = await rev_parse(workdir, "HEAD")
        if head is not None:
            known_trees.add(await tree_of(workdir, head))
        for item in self._store.list_checkpoints(session.id):
            commit = await rev_parse(workdir, item.git_ref)
            if commit is None:
                continue
            known_trees.add(await tree_of(workdir, commit))
            parent = await rev_parse(workdir, f"{commit}^")
            if parent is not None:
                known_trees.add(await tree_of(workdir, parent))
        if current_tree not in known_trees:
            raise CheckpointConflict(
                "工作区有未提交改动，与回滚冲突；请先提交或撤销这些改动"
            )
        restored = await restore_tree(workdir, target_tree)
        self._store.mark_checkpoint_rolled_back(checkpoint.id, now_iso())
        self._store.append(
            session,
            "checkpoint/rolled_back",
            {
                "checkpoint_id": checkpoint.id,
                "turn_id": checkpoint.turn_id,
                "trigger": trigger,
                "restored_files": restored,
            },
        )
        audit_event = self._audit.record(
            session_id=session.id,
            category="rollback",
            action="rollback",
            actor="user",
            target=checkpoint.id,
            decision="allow",
            detail={
                "checkpoint_id": checkpoint.id,
                "turn_id": checkpoint.turn_id,
                "trigger": trigger,
                "restored_files": restored,
            },
        )
        self._store.append(
            session,
            "audit/recorded",
            {
                "audit_id": audit_event.id,
                "category": audit_event.category,
                "action": audit_event.action,
                "decision": audit_event.decision,
            },
        )
        return restored
