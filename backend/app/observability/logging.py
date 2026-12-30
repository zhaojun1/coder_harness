"""结构化 JSON 日志；trace_id / session_id / turn_id / step_id 经 contextvars 贯穿。

日志保护（security.md 8.1）：只有白名单字段才打印值，其余字段只记名字，
避免密钥或大段内容顺着 extra 落进日志。
"""

from __future__ import annotations

import contextvars
import json
import logging
import sys
import traceback
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.safety.redact import redact_text

CONTEXT_FIELDS = ("trace_id", "session_id", "turn_id", "step_id")

WHITELISTED_FIELDS = frozenset(
    {
        "blocker",
        "cache_hit_ratio",
        "cached_tokens",
        "duration_ms",
        "error_code",
        "event_type",
        "http_method",
        "input_tokens",
        "model",
        "ok",
        "output_tokens",
        "path",
        "prompt_sha256",
        "prompt_version",
        "reason",
        "recoverable",
        "sandbox_mode",
        "seq",
        "status_code",
        "tool_call_id",
        "tool_name",
    }
)

_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARN": logging.WARNING,
    "ERROR": logging.ERROR,
}

_context: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar(
    "wca_log_context", default={}
)


class LogConfigError(ValueError):
    """日志配置不可用；调用方应让启动失败。"""


def new_trace_id() -> str:
    return uuid.uuid4().hex


def bind(**fields: str) -> contextvars.Token[dict[str, str]]:
    unknown = sorted(set(fields) - set(CONTEXT_FIELDS))
    if unknown:
        # 上下文字段会进每一条日志，不允许塞任意值
        raise ValueError("未知上下文字段：" + "、".join(unknown))
    current = dict(_context.get())
    current.update({key: str(value) for key, value in fields.items() if value})
    return _context.set(current)


@contextmanager
def log_context(**fields: str) -> Iterator[None]:
    token = bind(**fields)
    try:
        yield
    finally:
        _context.reset(token)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact_text(record.getMessage()).text,
        }
        payload.update(_context.get())

        fields: dict[str, Any] = getattr(record, "fields", None) or {}
        unknown = sorted(key for key in fields if key not in WHITELISTED_FIELDS)
        for key, value in fields.items():
            if key in WHITELISTED_FIELDS:
                payload[key] = (
                    redact_text(value).text if isinstance(value, str) else value
                )
        if unknown:
            payload["unknown_fields"] = unknown

        if record.exc_info:
            exc_type, exc_value, exc_tb = record.exc_info
            payload["error"] = {
                "type": exc_type.__name__ if exc_type else "",
                "message": redact_text(str(exc_value)).text,
                "stack": redact_text(
                    "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
                ).text,
            }
        return json.dumps(payload, ensure_ascii=False)


def log(
    logger: logging.Logger,
    msg: str,
    *,
    level: int = logging.INFO,
    **fields: Any,
) -> None:
    logger.log(level, msg, extra={"fields": fields})


def configure_logging(
    level: str,
    fmt: str,
    log_dir: str | Path | None = None,
    *,
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 3,
) -> logging.Logger:
    if fmt != "json":
        raise LogConfigError(f"暂不支持的日志格式：{fmt}")
    if level not in _LEVELS:
        raise LogConfigError(f"未知日志级别：{level}")

    root = logging.getLogger("wca")
    root.handlers.clear()
    root.setLevel(_LEVELS[level])
    root.propagate = False

    formatter = JsonFormatter()
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    root.addHandler(stream_handler)

    if log_dir is not None:
        from logging.handlers import RotatingFileHandler

        directory = Path(log_dir)
        directory.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            directory / "app.log",
            maxBytes=max(0, int(max_bytes)),
            backupCount=max(0, int(backup_count)),
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)

    return root


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"wca.{name}")
