"""F-35 SQLite 事件库：落盘、append-only、seq 连续、重启恢复、空洞检测。"""

from __future__ import annotations

import json
import sqlite3

import pytest

from app.store.base import EventSeqGapError
from app.store.sqlite import SqliteSessionStore, StoreError

pytestmark = pytest.mark.unit


@pytest.fixture()
def db_path(tmp_path):
    return tmp_path / "data" / "events.db"


@pytest.fixture()
def store(db_path):
    item = SqliteSessionStore(db_path)
    yield item
    item.close()


def test_create_persists_session_created_as_seq_1(store):
    session = store.create(workdir="/workspace/proj", title="演示")
    assert session.last_seq == 1
    assert session.events[0].type == "session/created"

    rows = sqlite3.connect(str(store._path)).execute(
        "SELECT seq, type, payload FROM events WHERE session_id = ? ORDER BY seq",
        (session.id,),
    ).fetchall()
    assert rows == [
        (
            1,
            "session/created",
            json.dumps(
                {
                    "workdir": "/workspace/proj",
                    "sandbox_mode": "container",
                    "title": "演示",
                },
                ensure_ascii=False,
            ),
        )
    ]


def test_seq_is_contiguous_in_db(store):
    session = store.create(workdir="/workspace/proj")
    for _ in range(4):
        store.append(session, "user/message", {"content": "hi"})
    seqs = [
        row[0]
        for row in sqlite3.connect(str(store._path)).execute(
            "SELECT seq FROM events WHERE session_id = ? ORDER BY seq", (session.id,)
        )
    ]
    assert seqs == [1, 2, 3, 4, 5]


def test_failed_write_rolls_back_and_leaves_no_gap(store):
    session = store.create(workdir="/workspace/proj")
    with pytest.raises(TypeError):
        store.append(session, "user/message", {"content": object()})

    event = store.append(session, "user/message", {"content": "正常"})
    assert event.seq == 2
    assert [item.seq for item in store.events_after(session, 0, 10)] == [1, 2]


def test_events_are_append_only(store):
    session = store.create(workdir="/workspace/proj")
    conn = sqlite3.connect(str(store._path))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE events SET type = 'x' WHERE session_id = ?", (session.id,))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM events WHERE session_id = ?", (session.id,))
    conn.close()


def test_history_survives_restart(db_path):
    first = SqliteSessionStore(db_path)
    session = first.create(workdir="/workspace/proj", title="演示")
    first.append(session, "user/message", {"turn_id": "t1", "content": "你好"})
    first.record_tool_output(session, "c1", "工具输出全文")
    first.close()

    second = SqliteSessionStore(db_path)
    try:
        restored = second.get(session.id)
        assert restored is not None
        assert restored.title == "演示"
        assert restored.workdir == "/workspace/proj"
        assert [item.type for item in restored.events] == [
            "session/created",
            "user/message",
        ]
        assert restored.events[1].payload["content"] == "你好"
        assert restored.last_seq == 2
        assert restored.tool_outputs == {"c1": "工具输出全文"}
        # 重启后继续写，seq 接着往下走
        assert second.append(restored, "turn/finished", {}).seq == 3
    finally:
        second.close()


def test_list_is_newest_first_and_excludes_deleted(db_path):
    store = SqliteSessionStore(db_path)
    old = store.create(workdir="/workspace/a")
    new = store.create(workdir="/workspace/b")
    store.update(old, status="deleted")
    store.close()

    reopened = SqliteSessionStore(db_path)
    try:
        assert [item.id for item in reopened.list()] == [new.id]
        assert reopened.get(old.id) is None
    finally:
        reopened.close()


def test_list_reports_last_seq_without_loading_events(db_path):
    store = SqliteSessionStore(db_path)
    session = store.create(workdir="/workspace/proj")
    for _ in range(3):
        store.append(session, "user/message", {"content": "hi"})
    store.close()

    reopened = SqliteSessionStore(db_path)
    try:
        listed = next(item for item in reopened.list() if item.id == session.id)
        assert listed.last_seq == 4
        assert listed.events == []
    finally:
        reopened.close()


def test_update_persists_and_only_emits_on_change(db_path):
    store = SqliteSessionStore(db_path)
    session = store.create(workdir="/workspace/proj", title="原标题")
    store.update(session, title="原标题")
    assert session.last_seq == 1
    store.update(session, title="新标题", sandbox_mode="host")
    store.close()

    reopened = SqliteSessionStore(db_path)
    try:
        restored = reopened.get(session.id)
        assert restored is not None
        assert restored.title == "新标题"
        assert restored.sandbox_mode == "host"
        assert restored.events[-1].payload == {"title": "新标题", "sandbox_mode": "host"}
    finally:
        reopened.close()


def test_events_after_respects_after_seq_and_limit(store):
    session = store.create(workdir="/workspace/proj")
    for _ in range(4):
        store.append(session, "user/message", {"content": "hi"})
    assert [item.seq for item in store.events_after(session, 0, 10)] == [1, 2, 3, 4, 5]
    assert [item.seq for item in store.events_after(session, 2, 10)] == [3, 4, 5]
    assert [item.seq for item in store.events_after(session, 0, 2)] == [1, 2]


def test_seq_gap_is_reported_as_data_corruption(store):
    session = store.create(workdir="/workspace/proj")
    conn = sqlite3.connect(str(store._path))
    conn.execute(
        """
        INSERT INTO events (session_id, seq, event_id, ts, type, schema_version, payload)
        VALUES (?, 5, 'e-gap', '2026-01-01T00:00:00.000+00:00', 'user/message', 1, '{}')
        """,
        (session.id,),
    )
    conn.commit()
    conn.close()

    with pytest.raises(EventSeqGapError):
        store.events_after(session, 0, 10)

    fresh = SqliteSessionStore(store._path)
    try:
        with pytest.raises(EventSeqGapError):
            fresh.get(session.id)
    finally:
        fresh.close()


def test_migration_is_idempotent(db_path):
    first = SqliteSessionStore(db_path)
    first.close()
    second = SqliteSessionStore(db_path)
    try:
        versions = [
            row[0]
            for row in second._conn.execute(
                "SELECT version FROM schema_migrations ORDER BY version"
            )
        ]
        assert versions == [1, 2, 3, 4, 5]
        assert second._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        second.close()


def test_unusable_db_path_fails_loudly(tmp_path):
    directory = tmp_path / "not-a-file"
    directory.mkdir()
    with pytest.raises(StoreError):
        SqliteSessionStore(directory)


def test_old_event_rows_are_upgraded_on_read(db_path, monkeypatch):
    """旧会话可读：库里存的是旧版本 payload，读取时按登记的读取器升级。"""
    from app.store import base, schema

    store = SqliteSessionStore(db_path)
    session = store.create(workdir="/workspace/proj")
    store.append(session, "user/message", {"content": "你好"})
    store.close()

    saved = {key: dict(value) for key, value in schema._UPCASTERS.items()}
    try:
        monkeypatch.setattr(base, "SCHEMA_VERSION", 2)
        schema.register_upcaster("user/message", 1, lambda item: {**item, "v": 2})

        reopened = SqliteSessionStore(db_path)
        try:
            restored = reopened.get(session.id)
            assert restored is not None
            message = restored.events[1]
            assert message.payload == {"content": "你好", "v": 2}
            # 升级后对外报当前版本；库里的原始版本行没被改写
            assert message.schema_version == 2
            stored = reopened._conn.execute(
                "SELECT schema_version, payload FROM events WHERE session_id = ? AND seq = 2",
                (session.id,),
            ).fetchone()
            assert stored == (1, json.dumps({"content": "你好"}, ensure_ascii=False))
        finally:
            reopened.close()
    finally:
        schema._UPCASTERS.clear()
        schema._UPCASTERS.update(saved)


def test_store_refuses_to_start_when_db_is_newer(db_path):
    first = SqliteSessionStore(db_path)
    first._conn.execute(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (99, '2026-01-01T00:00:00.000+00:00')"
    )
    first.close()

    with pytest.raises(StoreError, match="比本代码新"):
        SqliteSessionStore(db_path)
