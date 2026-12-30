"""F-09 执行世界契约：接口形状与 ExecResult 字段。"""

from __future__ import annotations

import pytest

from app.sandbox import ExecResult, ExecutionWorld

pytestmark = pytest.mark.unit


def test_protocol_declares_four_members():
    for member in ("mode", "run", "read", "write"):
        assert callable(getattr(ExecutionWorld, member))


def test_exec_result_defaults():
    result = ExecResult(
        exit_code=0, stdout="", stderr="", duration_ms=1, truncated=False
    )
    assert result.killed_reason is None


def test_exec_result_is_immutable():
    result = ExecResult(
        exit_code=0, stdout="", stderr="", duration_ms=1, truncated=False
    )
    with pytest.raises(AttributeError):
        result.exit_code = 1
