"""集成层冒烟：配置与日志能一起工作。

引擎 / provider / 执行世界落地后，集成用例（引擎 + 假 provider + 临时 git 仓库 +
假执行世界）在本目录扩展。
"""

from __future__ import annotations

import json

import pytest

from app.config import AppConfig
from app.observability import configure_logging, get_logger, log, log_context

pytestmark = pytest.mark.integration


def test_config_and_logging_work_together(tmp_path, default_config: AppConfig):
    configure_logging(default_config.log.level, default_config.log.format, tmp_path)
    logger = get_logger("integration")

    with log_context(session_id="s-smoke"):
        log(logger, "smoke", event_type="smoke/checked")

    lines = (tmp_path / "app.log").read_text(encoding="utf-8").splitlines()
    record = json.loads(lines[0])
    assert record["msg"] == "smoke"
    assert record["session_id"] == "s-smoke"
    assert record["event_type"] == "smoke/checked"
