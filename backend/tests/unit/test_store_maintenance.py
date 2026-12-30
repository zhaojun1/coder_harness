"""F-41 备份与事件日志体积控制：VACUUM INTO 可恢复、保留份数、超阈值归档已归档会话。"""

from __future__ import annotations

import gzip
import json
import logging
import sqlite3

import pytest

from app.config import load_config
from app.observability.logging import configure_logging, get_logger, log
from app.store.audit import SqliteAuditStore
from app.store.maintenance import (
    archive_archived_sessions,
    backup_sqlite,
    run_maintenance,
)
from app.store.sqlite import SqliteSessionStore

pytestmark = pytest.mark.unit


def _config(tmp_path, **overrides: str):
    environ = {
        "WCA_STORE_EVENTS_DB": str(tmp_path / "events.db"),
        "WCA_STORE_AUDIT_DB": str(tmp_path / "audit.db"),
        "WCA_STORE_BACKUP_DIR": str(tmp_path / "backups"),
    }
    environ.update(overrides)
    return load_config(environ=environ, secret_file=None)


def test_vacuum_backup_is_restorable_and_retains_n(tmp_path):
    db_path = tmp_path / "events.db"
    store = SqliteSessionStore(db_path)
    session = store.create(workdir=str(tmp_path))
    session_id = session.id
    store.append(session, "user/message", {"turn_id": "t1", "content": "你好"})
    store.record_tool_output(session, "c1", "完整输出")
    store.close()

    first = backup_sqlite(db_path, tmp_path / "backups", prefix="events", keep=2, force=True, now=1000)
    assert first is not None and first.exists()
    # 间隔内重复触发跳过
    assert backup_sqlite(
        db_path, tmp_path / "backups", prefix="events", keep=2, interval_s=86400, now=1001
    ) is None
    second = backup_sqlite(db_path, tmp_path / "backups", prefix="events", keep=2, force=True, now=2000)
    third = backup_sqlite(db_path, tmp_path / "backups", prefix="events", keep=2, force=True, now=3000)
    assert second and third
    kept = sorted((tmp_path / "backups").glob("events-*.db"))
    assert len(kept) == 2
    assert first not in kept

    restored = SqliteSessionStore(third)
    try:
        loaded = restored.get(session_id)
        assert loaded is not None
        events = restored.events_after(loaded, 0, 100)
        assert [event.type for event in events] == ["session/created", "user/message"]
        assert events[-1].payload["content"] == "你好"
        assert loaded.tool_outputs["c1"] == "完整输出"
    finally:
        restored.close()


def test_archive_compresses_archived_sessions_and_keeps_active(tmp_path):
    db_path = tmp_path / "events.db"
    audit_path = tmp_path / "audit.db"
    store = SqliteSessionStore(db_path)
    active = store.create(workdir=str(tmp_path), title="活跃")
    store.append(active, "user/message", {"turn_id": "ta", "content": "继续"})
    archived = store.create(workdir=str(tmp_path), title="旧会话")
    store.append(archived, "user/message", {"turn_id": "to", "content": "旧消息"})
    store.append(archived, "tool/call_requested", {"tool_call_id": "c1", "name": "read_file"})
    store.append(archived, "tool/call_finished", {"tool_call_id": "c1", "ok": True})
    store.record_tool_output(archived, "c1", "旧工具输出")
    archived_id = archived.id
    active_id = active.id
    store.update(archived, status="archived")

    audit = SqliteAuditStore(audit_path)
    audit.record(
        session_id=archived_id,
        category="block",
        action="tool_blocked",
        actor="system",
        target="read_file",
        decision="deny",
    )
    store.close()

    cfg = _config(tmp_path, WCA_STORE_MAX_EVENTS="3")
    # 总量 6 条事件 > 3：只归档 status=archived 的会话
    archived_ids = archive_archived_sessions(cfg)
    assert archived_ids == [archived_id]

    archive_file = tmp_path / "backups" / "archive" / f"{archived_id}.jsonl.gz"
    assert archive_file.exists()
    with gzip.open(archive_file, "rt", encoding="utf-8") as handle:
        records = [json.loads(line) for line in handle]
    assert records[0]["type"] == "session"
    assert records[0]["row"]["id"] == archived_id
    assert {item["type"] for item in records} >= {"event", "tool_output"}
    assert any(item.get("event_type") == "tool/call_finished" for item in records)

    reopened = SqliteSessionStore(db_path)
    try:
        assert reopened.get(archived_id) is None
        kept = reopened.get(active_id)
        assert kept is not None
        assert [event.type for event in kept.events] == ["session/created", "user/message"]
        # 维护后 append-only 触发器仍在：事件表仍不可改删
        with pytest.raises(sqlite3.Error):
            reopened._conn.execute("DELETE FROM events WHERE session_id = ?", (active_id,))
    finally:
        reopened.close()

    # 审计库永不压缩
    assert len(audit.list(session_id=archived_id)) == 1


def test_archive_is_noop_below_threshold(tmp_path):
    store = SqliteSessionStore(tmp_path / "events.db")
    session = store.create(workdir=str(tmp_path))
    store.update(session, status="archived")
    store.close()

    cfg = _config(tmp_path)
    assert archive_archived_sessions(cfg) == []
    reopened = SqliteSessionStore(tmp_path / "events.db")
    try:
        assert reopened.get(session.id) is not None
    finally:
        reopened.close()


def test_run_maintenance_creates_event_and_audit_backups(tmp_path):
    cfg = _config(tmp_path)
    store = SqliteSessionStore(cfg.store.events_db)
    store.close()
    audit = SqliteAuditStore(cfg.store.audit_db)
    audit.record(
        session_id=None,
        category="mode",
        action="test",
        actor="system",
        target=None,
        decision="allow",
    )
    result = run_maintenance(cfg, force_backup=True)
    names = {item.split("/")[-1].split("-")[0] for item in result["backups"]}
    assert names == {"events", "audit"}
    assert all(item.endswith(".db") for item in result["backups"])
    assert result["archived_sessions"] == []


def test_log_file_rotates_by_size(tmp_path):
    configure_logging(
        "INFO", "json", tmp_path / "logs", max_bytes=400, backup_count=2
    )
    logger = get_logger("rotation-test")
    for index in range(30):
        log(logger, f"第 {index} 行日志", seq=index)
    files = sorted((tmp_path / "logs").glob("app.log*"))
    assert (tmp_path / "logs" / "app.log").exists()
    assert (tmp_path / "logs" / "app.log.1").exists()
    assert len(files) <= 3
    # 每个文件都不超过上限太多（RotatingFileHandler 写完当前行再轮转）
    assert (tmp_path / "logs" / "app.log").stat().st_size <= 400
    logging.getLogger("wca").handlers.clear()
