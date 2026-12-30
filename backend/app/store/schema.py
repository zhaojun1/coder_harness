"""事件 payload 的版本化读取（F-36）。

契约（02-data-model.md 第 4 节）：
- 兼容变更（加可选字段）不改版本号，只补文档；
- 破坏性变更必须升 `schema_version`、写迁移脚本，并在这里补一条旧版本读取器，
  旧版本读取器保留一个发布周期。

事件是 append-only，历史行不会被改写，所以"旧会话可读"靠读取时逐版升级 payload 实现，
而不是回填数据库。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.store import base

Payload = dict[str, Any]
Upcaster = Callable[[Payload], Payload]

# {事件类型: {from_version: 升级到 from_version+1 的函数}}；没有破坏性变更时保持为空
_UPCASTERS: dict[str, dict[int, Upcaster]] = {}


class EventSchemaError(RuntimeError):
    """事件版本读不了：没有对应读取器，或事件比本代码新。"""


def current_version() -> int:
    """当前代码写事件用的版本；读取时把旧事件升到这个版本。"""
    return base.SCHEMA_VERSION


def register_upcaster(event_type: str, from_version: int, upcaster: Upcaster) -> None:
    """登记一条破坏性变更的读取器：把 `from_version` 的 payload 升到下一版。"""
    _UPCASTERS.setdefault(event_type, {})[from_version] = upcaster


def read_payload(event_type: str, schema_version: int, payload: Payload) -> Payload:
    """按事件自带的版本解释 payload，统一升到当前版本。"""
    target = current_version()
    if schema_version > target:
        raise EventSchemaError(
            f"事件 {event_type} 的 schema_version={schema_version} 比本代码支持的"
            f"版本 {target} 新，请升级后端后再读"
        )
    chain = _UPCASTERS.get(event_type)
    if not chain:
        # 该类型没有破坏性变更，payload 跨版本兼容（02-data-model.md 第 4 节）
        return payload
    current = schema_version
    result = payload
    while current < target:
        upcaster = chain.get(current)
        if upcaster is None:
            raise EventSchemaError(
                f"事件 {event_type} 缺少 schema_version={current} 的读取器，"
                f"无法升级到 {target}"
            )
        result = upcaster(result)
        current += 1
    return result
