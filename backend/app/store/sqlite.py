"""SQLite 事件库（F-35）：会话与 append-only 事件落盘，重启后历史可恢复。

契约见 `02-data-model.md`：WAL、外键、忙等待、`synchronous=NORMAL`；
事件表由触发器守护 append-only（ADR-06）；`seq` 在一个写事务内取 `MAX(seq)+1`
并插入，唯一约束冲突即回滚整事务，不允许"取号后失败"造成跳号。
迁移与事件版本解释分别见 `app.store.migrations` 与 `app.store.schema`（F-36）。
接口与 `app.store.memory.SessionStore` 一致（`app.store.base.EventStore`）。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from app.store.base import (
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
from app.store.migrations import check_definitions, pending, unknown_versions
from app.store.schema import current_version, read_payload


class StoreError(RuntimeError):
    """事件库不可用（建库、迁移或写入失败）；调用方必须让启动或请求失败。"""


class SqliteSessionStore:
    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 5000) -> None:
        self._path = Path(path)
        # 单连接 + 一把锁：读写都串行，避免同连接被并发使用
        self._lock = threading.Lock()
        self._sessions: dict[str, Session] = {}
        self._subscribers: dict[str, set[asyncio.Queue[Event]]] = {}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # isolation_level=None：事务边界由本模块显式控制
            self._conn = sqlite3.connect(
                str(self._path), check_same_thread=False, isolation_level=None
            )
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            self._conn.execute("PRAGMA synchronous = NORMAL")
        except (sqlite3.Error, OSError) as exc:
            raise StoreError(f"事件库不可用：{self._path}：{exc}") from exc

        self._migrate()

    # ---- 建库与迁移 ----

    def _migrate(self) -> None:
        check_definitions()
        with self._write_tx() as cursor:
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                  version     INTEGER PRIMARY KEY,
                  applied_at  TEXT NOT NULL
                )
                """
            )
            applied = {
                row[0] for row in cursor.execute("SELECT version FROM schema_migrations")
            }
            # 库比代码新：拒绝启动，不做半迁移也不瞎读
            newer = unknown_versions(applied)
            if newer:
                raise StoreError(
                    "事件库迁移版本比本代码新："
                    + "、".join(str(item) for item in newer)
                    + "；请升级后端后再启动"
                )
            for migration in pending(applied):
                for statement in migration.statements:
                    cursor.execute(statement)
                cursor.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (migration.version, now_iso()),
                )

    def healthy(self) -> bool:
        try:
            with self._lock:
                self._conn.execute("SELECT 1").fetchone()
        except sqlite3.Error:
            return False
        return True

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- 会话 ----

    def create(
        self, *, workdir: str, title: str = "", sandbox_mode: str = "container"
    ) -> Session:
        """建会话并落 `session/created`；会话行与 seq=1 事件在同一事务里。"""
        ts = now_iso()
        session = Session(
            id=str(uuid.uuid4()),
            workdir=workdir,
            title=title,
            sandbox_mode=sandbox_mode,
            created_at=ts,
            updated_at=ts,
        )
        with self._write_tx() as cursor:
            cursor.execute(
                """
                INSERT INTO sessions
                  (id, title, workdir, sandbox_mode, status, schema_version,
                   created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session.id,
                    title,
                    workdir,
                    sandbox_mode,
                    session.status,
                    current_version(),
                    ts,
                    ts,
                ),
            )
            event = self._insert_event(
                cursor,
                session.id,
                "session/created",
                {"workdir": workdir, "sandbox_mode": sandbox_mode, "title": title},
            )

        self._sessions[session.id] = session
        self._publish(session, event)
        return session

    def list(self) -> list[Session]:
        """按 `updated_at` 倒序；软删的会话不出现；不载入事件。"""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT s.id, s.title, s.workdir, s.sandbox_mode, s.status,
                       s.created_at, s.updated_at,
                       (SELECT COALESCE(MAX(e.seq), 0) FROM events e WHERE e.session_id = s.id)
                  FROM sessions s
                 WHERE s.status != 'deleted'
                 ORDER BY s.updated_at DESC
                """
            ).fetchall()
        result: list[Session] = []
        for row in rows:
            cached = self._sessions.get(row[0])
            result.append(cached if cached is not None else self._session_from_row(row))
        return result

    def get(self, session_id: str) -> Session | None:
        session = self._sessions.get(session_id)
        if session is None:
            session = self._load(session_id)
            if session is None:
                return None
            self._sessions[session_id] = session
        if session.status == "deleted":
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
            changed["title"] = title
        if status is not None and status != session.status:
            changed["status"] = status
        if sandbox_mode is not None and sandbox_mode != session.sandbox_mode:
            changed["sandbox_mode"] = sandbox_mode
        if not changed:
            return session

        with self._write_tx() as cursor:
            event = self._insert_event(cursor, session.id, "session/updated", changed)
            cursor.execute(
                """
                UPDATE sessions
                   SET title = ?, status = ?, sandbox_mode = ?, updated_at = ?
                 WHERE id = ?
                """,
                (
                    changed.get("title", session.title),
                    changed.get("status", session.status),
                    changed.get("sandbox_mode", session.sandbox_mode),
                    event.ts,
                    session.id,
                ),
            )

        # 库已提交才改内存对象，失败时两边保持一致
        session.title = changed.get("title", session.title)
        session.status = changed.get("status", session.status)
        session.sandbox_mode = changed.get("sandbox_mode", session.sandbox_mode)
        self._publish(session, event)
        return session

    # ---- 事件 ----

    def append(self, session: Session, event_type: str, payload: dict[str, Any]) -> Event:
        with self._write_tx() as cursor:
            event = self._insert_event(cursor, session.id, event_type, payload)
            cursor.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (event.ts, session.id),
            )
        self._publish(session, event)
        return event

    def record_tool_output(self, session: Session, tool_call_id: str, text: str) -> None:
        with self._write_tx() as cursor:
            cursor.execute(
                """
                INSERT INTO tool_outputs (session_id, tool_call_id, text, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (session_id, tool_call_id)
                DO UPDATE SET text = excluded.text, created_at = excluded.created_at
                """,
                (session.id, tool_call_id, text, now_iso()),
            )
        session.tool_outputs[tool_call_id] = text

    # ---- 审批（F-17） ----

    def create_approval(self, approval: Approval) -> Approval:
        with self._write_tx() as cursor:
            cursor.execute(
                """
                INSERT INTO approvals
                  (id, session_id, turn_id, tool_call_id, kind, target, risk, reason,
                   status, scope, decision_note, created_at, expires_at, decided_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    approval.id,
                    approval.session_id,
                    approval.turn_id,
                    approval.tool_call_id,
                    approval.kind,
                    approval.target,
                    approval.risk,
                    approval.reason,
                    approval.status,
                    approval.scope,
                    approval.decision_note,
                    approval.created_at,
                    approval.expires_at,
                    approval.decided_at,
                ),
            )
        return approval

    def get_approval(self, approval_id: str) -> Approval | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, session_id, turn_id, tool_call_id, kind, target, risk,
                       reason, status, scope, decision_note, created_at, expires_at,
                       decided_at
                  FROM approvals WHERE id = ?
                """,
                (approval_id,),
            ).fetchone()
        return self._approval_from_row(row) if row is not None else None

    def list_approvals(
        self, session_id: str, status: str | None = None
    ) -> list[Approval]:
        with self._lock:
            if status is None:
                rows = self._conn.execute(
                    """
                    SELECT id, session_id, turn_id, tool_call_id, kind, target, risk,
                           reason, status, scope, decision_note, created_at, expires_at,
                           decided_at
                      FROM approvals WHERE session_id = ?
                     ORDER BY created_at DESC
                    """,
                    (session_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, session_id, turn_id, tool_call_id, kind, target, risk,
                           reason, status, scope, decision_note, created_at, expires_at,
                           decided_at
                      FROM approvals WHERE session_id = ? AND status = ?
                     ORDER BY created_at DESC
                    """,
                    (session_id, status),
                ).fetchall()
        return [self._approval_from_row(row) for row in rows]

    def update_approval_if_pending(
        self,
        approval_id: str,
        *,
        status: str,
        scope: str | None = None,
        decision_note: str | None = None,
        decided_at: str | None = None,
    ) -> Approval | None:
        with self._write_tx() as cursor:
            cursor.execute(
                """
                UPDATE approvals
                   SET status = ?, scope = ?, decision_note = ?, decided_at = ?
                 WHERE id = ? AND status = 'pending'
                """,
                (status, scope, decision_note, decided_at, approval_id),
            )
            if cursor.rowcount == 0:
                return None
        return self.get_approval(approval_id)

    @staticmethod
    def _approval_from_row(row: tuple[Any, ...]) -> Approval:
        return Approval(
            id=row[0],
            session_id=row[1],
            turn_id=row[2],
            tool_call_id=row[3],
            kind=row[4],
            target=row[5],
            risk=row[6],
            reason=row[7],
            status=row[8],
            scope=row[9],
            decision_note=row[10],
            created_at=row[11],
            expires_at=row[12],
            decided_at=row[13],
        )

    # ---- 检查点（F-24） ----

    def create_checkpoint(self, checkpoint: Checkpoint) -> Checkpoint:
        with self._write_tx() as cursor:
            cursor.execute(
                """
                INSERT INTO checkpoints
                  (id, session_id, turn_id, git_ref, files_changed, created_at,
                   rolled_back_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    checkpoint.id,
                    checkpoint.session_id,
                    checkpoint.turn_id,
                    checkpoint.git_ref,
                    checkpoint.files_changed,
                    checkpoint.created_at,
                    checkpoint.rolled_back_at,
                ),
            )
        return checkpoint

    def get_checkpoint(self, checkpoint_id: str) -> Checkpoint | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, session_id, turn_id, git_ref, files_changed, created_at,
                       rolled_back_at
                  FROM checkpoints WHERE id = ?
                """,
                (checkpoint_id,),
            ).fetchone()
        return self._checkpoint_from_row(row) if row is not None else None

    def list_checkpoints(self, session_id: str) -> list[Checkpoint]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, session_id, turn_id, git_ref, files_changed, created_at,
                       rolled_back_at
                  FROM checkpoints WHERE session_id = ?
                 ORDER BY created_at DESC
                """,
                (session_id,),
            ).fetchall()
        return [self._checkpoint_from_row(row) for row in rows]

    def mark_checkpoint_rolled_back(
        self, checkpoint_id: str, rolled_back_at: str
    ) -> Checkpoint | None:
        with self._write_tx() as cursor:
            cursor.execute(
                "UPDATE checkpoints SET rolled_back_at = ? WHERE id = ?",
                (rolled_back_at, checkpoint_id),
            )
            if cursor.rowcount == 0:
                return None
        return self.get_checkpoint(checkpoint_id)

    @staticmethod
    def _checkpoint_from_row(row: tuple[Any, ...]) -> Checkpoint:
        return Checkpoint(
            id=row[0],
            session_id=row[1],
            turn_id=row[2],
            git_ref=row[3],
            files_changed=int(row[4]),
            created_at=row[5],
            rolled_back_at=row[6],
        )

    # ---- 成本账本（F-37） ----

    def record_cost(self, entry: CostEntry) -> CostEntry:
        with self._write_tx() as cursor:
            cursor.execute(
                """
                INSERT INTO cost_ledger
                  (session_id, turn_id, step, model, input_tokens, cached_tokens,
                   output_tokens, cost_usd, ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.session_id,
                    entry.turn_id,
                    entry.step,
                    entry.model,
                    entry.input_tokens,
                    entry.cached_tokens,
                    entry.output_tokens,
                    entry.cost_usd,
                    entry.ts,
                ),
            )
            entry.id = int(cursor.lastrowid)
        return entry

    def list_costs(self, session_id: str) -> list[CostEntry]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, session_id, turn_id, step, model, input_tokens,
                       cached_tokens, output_tokens, cost_usd, ts
                  FROM cost_ledger
                 WHERE session_id = ?
                 ORDER BY ts, id
                """,
                (session_id,),
            ).fetchall()
        return [
            CostEntry(
                id=int(row[0]),
                session_id=row[1],
                turn_id=row[2],
                step=int(row[3]),
                model=row[4],
                input_tokens=int(row[5]),
                cached_tokens=int(row[6]),
                output_tokens=int(row[7]),
                cost_usd=float(row[8]),
                ts=row[9],
            )
            for row in rows
        ]

    # ---- trace span（F-38） ----

    def create_span(self, span: Span) -> Span:
        with self._write_tx() as cursor:
            cursor.execute(
                """
                INSERT INTO spans
                  (span_id, session_id, turn_id, parent_id, name, start,
                   duration_ms, attrs)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    span.span_id,
                    span.session_id,
                    span.turn_id,
                    span.parent_id,
                    span.name,
                    span.start,
                    span.duration_ms,
                    json.dumps(span.attrs, ensure_ascii=False),
                ),
            )
        return span

    def list_spans(self, session_id: str, turn_id: str | None = None) -> list[Span]:
        with self._lock:
            if turn_id is None:
                rows = self._conn.execute(
                    """
                    SELECT span_id, session_id, turn_id, parent_id, name, start,
                           duration_ms, attrs
                      FROM spans WHERE session_id = ?
                     ORDER BY start, rowid
                    """,
                    (session_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT span_id, session_id, turn_id, parent_id, name, start,
                           duration_ms, attrs
                      FROM spans WHERE session_id = ? AND turn_id = ?
                     ORDER BY start, rowid
                    """,
                    (session_id, turn_id),
                ).fetchall()
        return [
            Span(
                span_id=row[0],
                session_id=row[1],
                turn_id=row[2],
                parent_id=row[3],
                name=row[4],
                start=row[5],
                duration_ms=int(row[6]),
                attrs=json.loads(row[7]),
            )
            for row in rows
        ]

    def events_after(self, session: Session, after_seq: int, limit: int) -> list[Event]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT event_id, session_id, seq, ts, type, schema_version, payload
                  FROM events
                 WHERE session_id = ? AND seq > ?
                 ORDER BY seq
                 LIMIT ?
                """,
                (session.id, after_seq, limit),
            ).fetchall()
        events = [self._event_from_row(row) for row in rows]
        self._check_contiguous(session.id, events, start=after_seq + 1)
        return events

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

    # ---- 内部 ----

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Cursor]:
        """一个写事务：任何失败都整事务回滚，不留半条事件。"""
        with self._lock:
            cursor = self._conn.cursor()
            try:
                cursor.execute("BEGIN IMMEDIATE")
                yield cursor
                cursor.execute("COMMIT")
            except BaseException as exc:
                try:
                    cursor.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                if isinstance(exc, sqlite3.Error):
                    raise StoreError(f"事件库写入失败：{exc}") from exc
                raise

    def _insert_event(
        self,
        cursor: sqlite3.Cursor,
        session_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> Event:
        """在调用方已开启的写事务内取号并插入；冲突由主键拦下，整事务回滚。"""
        seq = cursor.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE session_id = ?",
            (session_id,),
        ).fetchone()[0]
        event = Event(
            event_id=new_event_id(),
            session_id=session_id,
            seq=int(seq),
            ts=now_iso(),
            type=event_type,
            schema_version=current_version(),
            payload=dict(payload),
        )
        cursor.execute(
            """
            INSERT INTO events (session_id, seq, event_id, ts, type, schema_version, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.session_id,
                event.seq,
                event.event_id,
                event.ts,
                event.type,
                event.schema_version,
                json.dumps(event.payload, ensure_ascii=False),
            ),
        )
        return event

    def _publish(self, session: Session, event: Event) -> None:
        session.events.append(event)
        session.last_seq = event.seq
        session.updated_at = event.ts
        for queue in list(self._subscribers.get(session.id, ())):
            queue.put_nowait(event)

    def _load(self, session_id: str) -> Session | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, title, workdir, sandbox_mode, status, created_at, updated_at
                  FROM sessions WHERE id = ?
                """,
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            event_rows = self._conn.execute(
                """
                SELECT event_id, session_id, seq, ts, type, schema_version, payload
                  FROM events WHERE session_id = ? ORDER BY seq
                """,
                (session_id,),
            ).fetchall()
            output_rows = self._conn.execute(
                "SELECT tool_call_id, text FROM tool_outputs WHERE session_id = ?",
                (session_id,),
            ).fetchall()

        session = self._session_from_row(row)
        events = [self._event_from_row(item) for item in event_rows]
        self._check_contiguous(session_id, events, start=1)
        session.events = events
        session.last_seq = events[-1].seq if events else 0
        session.tool_outputs = {item[0]: item[1] for item in output_rows}
        return session

    @staticmethod
    def _session_from_row(row: tuple[Any, ...]) -> Session:
        session = Session(
            id=row[0],
            title=row[1],
            workdir=row[2],
            sandbox_mode=row[3],
            status=row[4],
            created_at=row[5],
            updated_at=row[6],
        )
        # list() 的第 8 列是 last_seq；_load() 的行没有它
        if len(row) > 7:
            session.last_seq = int(row[7])
        return session

    @staticmethod
    def _event_from_row(row: tuple[Any, ...]) -> Event:
        event_type = row[4]
        stored_version = int(row[5])
        # 旧版本事件按登记的读取器逐版升级，不改写历史行（F-36）；
        # 升级后 payload 已是当前形状，所以对外报当前版本，原始版本仍在库里
        payload = read_payload(event_type, stored_version, json.loads(row[6]))
        return Event(
            event_id=row[0],
            session_id=row[1],
            seq=int(row[2]),
            ts=row[3],
            type=event_type,
            schema_version=current_version(),
            payload=payload,
        )

    @staticmethod
    def _check_contiguous(session_id: str, events: list[Event], *, start: int) -> None:
        expected = start
        for event in events:
            if event.seq != expected:
                raise EventSeqGapError(
                    f"会话 {session_id} 事件序号不连续：期望 {expected}，实际 {event.seq}"
                )
            expected += 1
