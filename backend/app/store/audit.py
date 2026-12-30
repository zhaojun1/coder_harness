"""审计事件存储（F-21 / F-17 前置）：独立 `audit.db`，append-only，触发器守护。

`audit_events` 为权威；事件库同时落 `audit/recorded` 摘要供前端时间线展示（ADR-02 双写）。
"""

from __future__ import annotations

import sqlite3
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from app.store.base import now_iso


@dataclass(frozen=True)
class AuditEvent:
    id: str
    ts: str
    session_id: str | None
    category: str
    action: str
    actor: str
    target: str | None
    decision: str
    detail: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ts": self.ts,
            "session_id": self.session_id,
            "category": self.category,
            "action": self.action,
            "actor": self.actor,
            "target": self.target,
            "decision": self.decision,
            "detail": self.detail,
        }


class AuditStoreError(RuntimeError):
    pass


class AuditStore(Protocol):
    def record(
        self,
        *,
        session_id: str | None,
        category: str,
        action: str,
        actor: str,
        target: str | None,
        decision: str,
        detail: dict[str, Any] | None = None,
    ) -> AuditEvent: ...

    def list(
        self,
        *,
        session_id: str | None = None,
        category: str | None = None,
    ) -> list[AuditEvent]: ...


class NullAuditStore:
    """无审计库时的兜底（引擎单测）；不落盘。"""

    def record(
        self,
        *,
        session_id: str | None,
        category: str,
        action: str,
        actor: str,
        target: str | None,
        decision: str,
        detail: dict[str, Any] | None = None,
    ) -> AuditEvent:
        return AuditEvent(
            id=str(uuid.uuid4()),
            ts=now_iso(),
            session_id=session_id,
            category=category,
            action=action,
            actor=actor,
            target=target,
            decision=decision,
            detail=detail or {},
        )

    def list(
        self,
        *,
        session_id: str | None = None,
        category: str | None = None,
    ) -> list[AuditEvent]:
        return []


class SqliteAuditStore:
    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 5000) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(
                str(self._path), check_same_thread=False, isolation_level=None
            )
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            self._conn.execute("PRAGMA synchronous = NORMAL")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_events (
                  id          TEXT PRIMARY KEY,
                  ts          TEXT NOT NULL,
                  session_id  TEXT,
                  category    TEXT NOT NULL,
                  action      TEXT NOT NULL,
                  actor       TEXT NOT NULL,
                  target      TEXT,
                  decision    TEXT NOT NULL,
                  detail      TEXT NOT NULL CHECK (json_valid(detail))
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_events(ts DESC)"
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_audit_session
                  ON audit_events(session_id, ts DESC)
                """
            )
            self._conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_audit_no_update
                BEFORE UPDATE ON audit_events
                BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END
                """
            )
            self._conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete
                BEFORE DELETE ON audit_events
                BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END
                """
            )
        except (sqlite3.Error, OSError) as exc:
            raise AuditStoreError(f"审计库不可用：{self._path}：{exc}") from exc

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def record(
        self,
        *,
        session_id: str | None,
        category: str,
        action: str,
        actor: str,
        target: str | None,
        decision: str,
        detail: dict[str, Any] | None = None,
    ) -> AuditEvent:
        import json

        event = AuditEvent(
            id=str(uuid.uuid4()),
            ts=now_iso(),
            session_id=session_id,
            category=category,
            action=action,
            actor=actor,
            target=target,
            decision=decision,
            detail=detail or {},
        )
        try:
            with self._lock:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.execute(
                    """
                    INSERT INTO audit_events
                      (id, ts, session_id, category, action, actor, target, decision, detail)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event.id,
                        event.ts,
                        event.session_id,
                        event.category,
                        event.action,
                        event.actor,
                        event.target,
                        event.decision,
                        json.dumps(event.detail, ensure_ascii=False),
                    ),
                )
                self._conn.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise AuditStoreError(f"审计写入失败：{exc}") from exc
        return event

    def list(
        self,
        *,
        session_id: str | None = None,
        category: str | None = None,
    ) -> list[AuditEvent]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if category is not None:
            clauses.append("category = ?")
            params.append(category)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT id, ts, session_id, category, action, actor, target, decision, detail
                  FROM audit_events{where}
                 ORDER BY ts DESC, id DESC
                """,
                params,
            ).fetchall()
        import json

        return [
            AuditEvent(
                id=row[0],
                ts=row[1],
                session_id=row[2],
                category=row[3],
                action=row[4],
                actor=row[5],
                target=row[6],
                decision=row[7],
                detail=json.loads(row[8]),
            )
            for row in rows
        ]
