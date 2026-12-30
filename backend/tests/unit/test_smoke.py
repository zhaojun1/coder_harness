"""单测层冒烟：模块可导入、默认配置可加载。"""

from __future__ import annotations

import pytest

from app.config import AppConfig

pytestmark = pytest.mark.unit


def test_modules_importable():
    import app.config  # noqa: F401
    import app.observability  # noqa: F401


def test_default_config_loads(default_config: AppConfig):
    assert default_config.server.port == 8000
