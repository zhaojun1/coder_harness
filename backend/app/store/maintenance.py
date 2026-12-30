"""备份与事件日志体积控制（F-41，02-data-model.md 第 5 节）。

- 备份：`VACUUM INTO` 生成一致性快照，按前缀保留最近 N 份，默认每天一次。
- 体积控制：事件数或事件库大小超过阈值时，把已归档会话整体导出为 `.jsonl.gz`
  后从事件库移除（audit.db 永不压缩）；活跃会话不动，触发条件与阈值可配置。
- 维护操作只在启动时串行执行，失败只记日志、不阻塞服务启动。
"""

from __future__ import annotations

import gzip
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import AppConfig
from app.observability.logging import get_logger, log

logger = get_logger("maintenance")

_TRIGGER_SQL = (
    """
    CREATE TRIGGER trg_events_no_update BEFORE UPDATE ON events
    BEGIN SELECT RAISE(ABORT, 'events is append-only'); END
    """,
    """
    CREATE TRIGGER trg_events_no_delete BEFORE DELETE ON events
    BEGIN SELECT RAISE(ABORT, 'events is append-only'); END
    """,
)


def resolve_backup_dir(cfg: AppConfig) -> Path:
    """显式配置优先；留空时放在事件库同级的 `backups/` 下。"""
    if cfg.store.backup_dir.strip():
        return Path(cfg.store.backup_dir)
    return Path(cfg.store.events_db).parent / "backups"


def _escape_sql_path(path: Path) -> str:
    return str(path).replace("'", "''")


def backup_sqlite(
    db_path: str | Path,
    backup_dir: str | Path,
    *,
    prefix: str,
    keep: int = 7,
    interval_s: int = 86400,
    force: bool = False,
    now: float | None = None,
) -> Path | None:
    """用 `VACUUM INTO` 给 SQLite 做一致性快照；未到间隔且非强制则跳过。"""
    source = Path(db_path)
    if not source.is_file():
        return None
    target_dir = Path(backup_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    existing = sorted(target_dir.glob(f"{prefix}-*.db"))
    current_time = time.time() if now is None else now
    if not force and existing:
        newest = max(existing, key=lambda item: item.stat().st_mtime)
        if current_time - newest.stat().st_mtime < max(0, int(interval_s)):
            return None

    stamp = datetime.fromtimestamp(current_time, tz=timezone.utc).strftime(
        "%Y%m%d-%H%M%S"
    )
    destination = target_dir / f"{prefix}-{stamp}.db"
    suffix = 1
    while destination.exists():
        destination = target_dir / f"{prefix}-{stamp}-{suffix}.db"
        suffix += 1

    conn = sqlite3.connect(str(source), timeout=5.0)
    try:
        conn.execute(f"VACUUM INTO '{_escape_sql_path(destination)}'")
    finally:
        conn.close()
    # VACUUM INTO 生成的新文件 mtime 是当前时间；按注入时间判断间隔的测试需要
    if now is not None:
        try:
            import os

            os.utime(destination, (current_time, current_time))
        except OSError:
            pass
    backups = sorted(target_dir.glob(f"{prefix}-*.db"))
    keep_count = max(1, int(keep))
    for stale in backups[:-keep_count]:
        if stale != destination:
            try:
                stale.unlink()
            except OSError:
                logger.exception("清理旧备份失败")
    return destination


def backup_databases(
    cfg: AppConfig, *, force: bool = False, now: float | None = None
) -> list[Path]:
    """备份事件库与审计库（各自独立文件与保留份数）。"""
    backup_dir = resolve_backup_dir(cfg)
    created: list[Path] = []
    for db_path, prefix in (
        (cfg.store.events_db, "events"),
        (cfg.store.audit_db, "audit"),
    ):
        try:
            result = backup_sqlite(
                db_path,
                backup_dir,
                prefix=prefix,
                keep=cfg.store.backup_keep,
                interval_s=cfg.store.backup_interval_s,
                force=force,
                now=now,
            )
        except (sqlite3.Error, OSError):
            logger.exception("数据库备份失败：%s", prefix)
            continue
        if result is not None:
            created.append(result)
    return created


def _over_limit(conn: sqlite3.Connection, db_path: Path, cfg: AppConfig) -> bool:
    count = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
    if cfg.store.max_events > 0 and count > cfg.store.max_events:
        return True
    if cfg.store.max_db_bytes > 0:
        size = db_path.stat().st_size
        wal = db_path.with_name(db_path.name + "-wal")
        if wal.exists():
            size += wal.stat().st_size
        if size > cfg.store.max_db_bytes:
            return True
    return False


def _export_session(
    conn: sqlite3.Connection, session_id: str, archive_dir: Path
) -> Path:
    archive_dir.mkdir(parents=True, exist_ok=True)
    destination = archive_dir / f"{session_id}.jsonl.gz"
    session_row = conn.execute(
        """
        SELECT id, title, workdir, sandbox_mode, status, schema_version,
               created_at, updated_at
          FROM sessions WHERE id = ?
        """,
        (session_id,),
    ).fetchone()
    event_rows = conn.execute(
        """
        SELECT event_id, seq, ts, type, schema_version, payload
          FROM events WHERE session_id = ? ORDER BY seq
        """,
        (session_id,),
    ).fetchall()
    output_rows = conn.execute(
        "SELECT tool_call_id, text, created_at FROM tool_outputs WHERE session_id = ?",
        (session_id,),
    ).fetchall()
    with gzip.open(destination, "wt", encoding="utf-8") as handle:
        if session_row is not None:
            handle.write(
                json.dumps(
                    {
                        "type": "session",
                        "row": {
                            "id": session_row[0],
                            "title": session_row[1],
                            "workdir": session_row[2],
                            "sandbox_mode": session_row[3],
                            "status": session_row[4],
                            "schema_version": session_row[5],
                            "created_at": session_row[6],
                            "updated_at": session_row[7],
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        for row in event_rows:
            handle.write(
                json.dumps(
                    {
                        "type": "event",
                        "event_id": row[0],
                        "seq": row[1],
                        "ts": row[2],
                        "event_type": row[3],
                        "schema_version": row[4],
                        "payload": json.loads(row[5]),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        for row in output_rows:
            handle.write(
                json.dumps(
                    {
                        "type": "tool_output",
                        "tool_call_id": row[0],
                        "text": row[1],
                        "created_at": row[2],
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    return destination


def _delete_session(conn: sqlite3.Connection, session_id: str) -> None:
    # 事件表 append-only 触发器在运行期守护删除；维护归档在同一事务里临时移除并重建
    conn.execute("DROP TRIGGER IF EXISTS trg_events_no_update")
    conn.execute("DROP TRIGGER IF EXISTS trg_events_no_delete")
    for table in (
        "spans",
        "cost_ledger",
        "checkpoints",
        "approvals",
        "tool_outputs",
        "events",
    ):
        conn.execute(f"DELETE FROM {table} WHERE session_id = ?", (session_id,))
    conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
    for statement in _TRIGGER_SQL:
        conn.execute(statement)


def archive_archived_sessions(cfg: AppConfig) -> list[str]:
    """事件数 / 库大小超阈值时归档最旧的已归档会话；返回被归档的 session_id。"""
    db_path = Path(cfg.store.events_db)
    if not db_path.is_file():
        return []
    archive_dir = resolve_backup_dir(cfg) / "archive"
    archived: list[str] = []
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        if not _over_limit(conn, db_path, cfg):
            return []
        rows = conn.execute(
            """
            SELECT id FROM sessions
             WHERE status = 'archived'
             ORDER BY updated_at ASC, created_at ASC
            """
        ).fetchall()
        for (session_id,) in rows:
            if not _over_limit(conn, db_path, cfg):
                break
            conn.execute("BEGIN IMMEDIATE")
            try:
                _export_session(conn, session_id, archive_dir)
                _delete_session(conn, session_id)
                conn.execute("COMMIT")
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            archived.append(session_id)
    except (sqlite3.Error, OSError):
        logger.exception("事件日志归档失败")
    finally:
        conn.close()
    return archived


def run_maintenance(cfg: AppConfig, *, force_backup: bool = False) -> dict[str, Any]:
    """启动期维护：每日备份 + 超阈值归档；任何失败都不阻塞启动。"""
    backups = backup_databases(cfg, force=force_backup)
    archived = archive_archived_sessions(cfg)
    if backups or archived:
        log(
            logger,
            "启动维护完成",
            reason=(
                f"backups={len(backups)} archived={len(archived)}"
            ),
        )
    return {
        "backups": [str(item) for item in backups],
        "archived_sessions": archived,
    }
