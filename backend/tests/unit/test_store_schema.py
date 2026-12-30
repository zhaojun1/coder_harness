"""F-36 事件 payload 版本化读取：旧事件逐版升级、缺读取器与版本超前都要报错。"""

from __future__ import annotations

import pytest

from app.store import base, schema
from app.store.schema import EventSchemaError, read_payload, register_upcaster

pytestmark = pytest.mark.unit


@pytest.fixture()
def upcasters():
    """登记表是模块级的，测试结束后还原，避免用例互相污染。"""
    saved = {key: dict(value) for key, value in schema._UPCASTERS.items()}
    yield schema._UPCASTERS
    schema._UPCASTERS.clear()
    schema._UPCASTERS.update(saved)


def test_current_version_payload_is_returned_as_is():
    payload = {"content": "你好"}
    assert read_payload("user/message", base.SCHEMA_VERSION, payload) == payload


def test_old_payload_is_upgraded_step_by_step(upcasters, monkeypatch):
    monkeypatch.setattr(base, "SCHEMA_VERSION", 3)
    register_upcaster("user/message", 1, lambda item: {**item, "v": 2})
    register_upcaster("user/message", 2, lambda item: {**item, "v": 3})

    upgraded = read_payload("user/message", 1, {"content": "你好"})
    assert upgraded == {"content": "你好", "v": 3}


def test_missing_upcaster_is_reported(upcasters, monkeypatch):
    monkeypatch.setattr(base, "SCHEMA_VERSION", 3)
    register_upcaster("user/message", 2, lambda item: {**item, "v": 3})
    with pytest.raises(EventSchemaError, match="缺少"):
        read_payload("user/message", 1, {"content": "你好"})


def test_event_newer_than_code_is_rejected(upcasters, monkeypatch):
    monkeypatch.setattr(base, "SCHEMA_VERSION", 1)
    with pytest.raises(EventSchemaError, match="比本代码支持"):
        read_payload("user/message", 2, {"content": "你好"})


def test_type_without_breaking_change_stays_readable(upcasters, monkeypatch):
    """没有登记读取器的类型视为跨版本兼容，旧行照常可读。"""
    monkeypatch.setattr(base, "SCHEMA_VERSION", 2)
    register_upcaster("user/message", 1, lambda item: {**item, "v": 2})
    payload = {"content": "在"}
    assert read_payload("assistant/message", 1, payload) == payload
