"""e2e 层占位：真实容器沙箱就绪（F-08）后启用。"""

from __future__ import annotations

import pytest

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skip(reason="F-08 容器沙箱完成后启用"),
]


def test_placeholder():
    ...
