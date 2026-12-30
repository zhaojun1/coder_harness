"""F-39 结构化日志：JSON 输出、上下文贯穿、字段白名单、可检索。"""

from __future__ import annotations

import json
import logging

import pytest

from app.observability import (
    LogConfigError,
    configure_logging,
    get_logger,
    log,
    log_context,
    new_trace_id,
)

pytestmark = pytest.mark.unit


@pytest.fixture()
def log_file(tmp_path):
    configure_logging("DEBUG", "json", tmp_path)
    return tmp_path / "app.log"


def _records(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def test_record_has_base_fields(log_file):
    log(get_logger("engine"), "hello")
    record = _records(log_file)[0]
    assert record["level"] == "INFO"
    assert record["logger"] == "wca.engine"
    assert record["msg"] == "hello"
    assert record["ts"].endswith("+00:00")


def test_context_fields_injected_and_scoped(log_file):
    logger = get_logger("engine")
    with log_context(trace_id=new_trace_id(), session_id="s1"):
        with log_context(turn_id="t1", step_id="st1"):
            log(logger, "inner")
        log(logger, "outer")
    log(logger, "outside")

    inner, outer, outside = _records(log_file)
    assert inner["session_id"] == "s1"
    assert inner["turn_id"] == "t1"
    assert inner["step_id"] == "st1"
    assert inner["trace_id"]
    assert outer["session_id"] == "s1"
    assert "turn_id" not in outer
    assert "session_id" not in outside


def test_whitelisted_fields_print_values(log_file):
    log(get_logger("tools"), "tool done", tool_name="read_file", duration_ms=12, ok=True)
    record = _records(log_file)[0]
    assert record["tool_name"] == "read_file"
    assert record["duration_ms"] == 12
    assert record["ok"] is True


def test_unknown_fields_record_names_without_values(log_file):
    log(get_logger("tools"), "x", api_key="sk-secret", weird="plain-value")
    record = _records(log_file)[0]
    assert record["unknown_fields"] == ["api_key", "weird"]
    serialized = json.dumps(record, ensure_ascii=False)
    assert "sk-secret" not in serialized
    assert "plain-value" not in serialized


def test_exception_includes_stack(log_file):
    logger = get_logger("engine")
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        logger.exception("failed")
    record = _records(log_file)[0]
    assert record["error"]["type"] == "RuntimeError"
    assert record["error"]["message"] == "boom"
    assert "Traceback" in record["error"]["stack"]


def test_logs_retrievable_by_session_and_step(log_file):
    logger = get_logger("engine")
    with log_context(session_id="s1", step_id="st1"):
        log(logger, "a")
    with log_context(session_id="s1", step_id="st2"):
        log(logger, "b")
    with log_context(session_id="s2", step_id="st1"):
        log(logger, "c")

    records = _records(log_file)
    assert [r["msg"] for r in records if r.get("session_id") == "s1"] == ["a", "b"]
    assert [r["msg"] for r in records if r.get("step_id") == "st1"] == ["a", "c"]


def test_bind_rejects_unknown_context_field():
    with pytest.raises(ValueError):
        with log_context(api_key="sk-secret"):
            pass


def test_configure_logging_rejects_unknown_level_and_format(tmp_path):
    with pytest.raises(LogConfigError):
        configure_logging("TRACE", "json", tmp_path)
    with pytest.raises(LogConfigError):
        configure_logging("INFO", "text", tmp_path)


def test_level_filters_debug(tmp_path):
    configure_logging("INFO", "json", tmp_path)
    logger = get_logger("engine")
    log(logger, "debug msg", level=logging.DEBUG)
    log(logger, "info msg")
    assert [r["msg"] for r in _records(tmp_path / "app.log")] == ["info msg"]
