"""F-38 span 持久化：内存 / SQLite 两种 store 行为一致，重启可按 turn_id 回放。"""

from __future__ import annotations

import pytest

from app.store.base import Span
from app.store.memory import SessionStore
from app.store.sqlite import SqliteSessionStore

pytestmark = pytest.mark.unit


def _span(session_id: str, turn_id: str, span_id: str, parent_id=None) -> Span:
    return Span(
        span_id=span_id,
        session_id=session_id,
        turn_id=turn_id,
        parent_id=parent_id,
        name="turn" if parent_id is None else "step.1",
        start="2026-12-18T10:00:00.000+00:00",
        duration_ms=5,
        attrs={"step": 1},
    )


def _exercise(store):
    session = store.create(workdir="/tmp/ws")
    root = store.create_span(_span(session.id, "t1", "s-root"))
    store.create_span(_span(session.id, "t1", "s-step", parent_id=root.span_id))
    store.create_span(_span(session.id, "t2", "s-other"))

    all_spans = store.list_spans(session.id)
    assert [item.span_id for item in all_spans] == ["s-root", "s-step", "s-other"]
    only_t1 = store.list_spans(session.id, "t1")
    assert [item.span_id for item in only_t1] == ["s-root", "s-step"]
    assert only_t1[1].parent_id == "s-root"
    assert only_t1[1].attrs == {"step": 1}
    assert store.list_spans("missing-session") == []


def test_memory_store_spans():
    _exercise(SessionStore())


def test_sqlite_store_spans_survive_restart(tmp_path):
    path = tmp_path / "events.db"
    store = SqliteSessionStore(path)
    _exercise(store)
    store.close()

    reopened = SqliteSessionStore(path)
    try:
        session = reopened.list()[0]
        spans = reopened.list_spans(session.id, "t1")
        assert [item.span_id for item in spans] == ["s-root", "s-step"]
        assert spans[1].parent_id == "s-root"
        assert spans[1].duration_ms == 5
        assert spans[1].attrs == {"step": 1}
    finally:
        reopened.close()
