"""M0 内存态会话与事件：seq 连续、软删、列表排序、事件投影起点。"""

from __future__ import annotations

import pytest

from app.store.memory import SessionStore

pytestmark = pytest.mark.unit


@pytest.fixture()
def store() -> SessionStore:
    return SessionStore()


def test_create_emits_session_created_as_seq_1(store):
    session = store.create(workdir="/workspace/proj", title="演示")
    assert session.last_seq == 1
    event = session.events[0]
    assert event.type == "session/created"
    assert event.seq == 1
    assert event.session_id == session.id
    assert event.payload == {
        "workdir": "/workspace/proj",
        "sandbox_mode": "container",
        "title": "演示",
    }


def test_seq_is_contiguous(store):
    session = store.create(workdir="/workspace/proj")
    for _ in range(4):
        store.append(session, "user/message", {"content": "hi"})
    assert [event.seq for event in session.events] == [1, 2, 3, 4, 5]


def test_append_copies_payload(store):
    session = store.create(workdir="/workspace/proj")
    payload = {"content": "原文"}
    event = store.append(session, "user/message", payload)
    payload["content"] = "改过了"
    assert event.payload["content"] == "原文"


def test_list_is_newest_first_and_excludes_deleted(store):
    old = store.create(workdir="/workspace/a")
    new = store.create(workdir="/workspace/b")
    old.updated_at = "2026-01-01T00:00:00.000+00:00"
    new.updated_at = "2026-01-02T00:00:00.000+00:00"
    assert [item.id for item in store.list()] == [new.id, old.id]

    store.update(old, status="deleted")
    assert [item.id for item in store.list()] == [new.id]


def test_get_returns_none_for_unknown_and_deleted(store):
    session = store.create(workdir="/workspace/proj")
    assert store.get(session.id) is session
    assert store.get("不存在") is None
    store.update(session, status="deleted")
    assert store.get(session.id) is None


def test_update_only_emits_when_something_changes(store):
    session = store.create(workdir="/workspace/proj", title="原标题")
    store.update(session, title="原标题")
    assert session.last_seq == 1

    store.update(session, title="新标题")
    assert session.last_seq == 2
    assert session.events[-1].type == "session/updated"
    assert session.events[-1].payload == {"title": "新标题"}


def test_events_after_respects_after_seq_and_limit(store):
    session = store.create(workdir="/workspace/proj")
    for _ in range(4):
        store.append(session, "user/message", {"content": "hi"})
    assert [event.seq for event in store.events_after(session, 0, 10)] == [1, 2, 3, 4, 5]
    assert [event.seq for event in store.events_after(session, 2, 10)] == [3, 4, 5]
    assert [event.seq for event in store.events_after(session, 0, 2)] == [1, 2]


def test_session_dict_matches_api_contract(store):
    session = store.create(workdir="/workspace/proj", title="演示")
    assert set(session.to_dict()) == {
        "id",
        "title",
        "workdir",
        "sandbox_mode",
        "status",
        "created_at",
        "updated_at",
        "last_seq",
        "active_turn_id",
    }
    assert session.to_dict()["status"] == "active"
    assert session.to_dict()["active_turn_id"] is None


def test_event_dict_matches_event_schema(store):
    session = store.create(workdir="/workspace/proj")
    assert set(session.events[0].to_dict()) == {
        "event_id",
        "session_id",
        "seq",
        "ts",
        "type",
        "schema_version",
        "payload",
    }
