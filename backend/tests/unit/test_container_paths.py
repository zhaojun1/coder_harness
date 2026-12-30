"""M0-SEC M6：容器路径映射必须拒绝 `..` 穿越与越界绝对路径。

纯词法 relative_to 会放过 `/workspace/../etc`（得到 `../etc`），
_host_path 拼到宿主路径上就成了 `host_workdir/../etc`。
"""

from __future__ import annotations

import pytest

from app.config.settings import SandboxConfig
from app.sandbox import ContainerWorld, SandboxError

pytestmark = pytest.mark.unit


@pytest.fixture()
def world(tmp_path):
    return ContainerWorld(
        session_id="unit",
        host_workdir=str(tmp_path),
        config=SandboxConfig(),
    )


def test_relative_path_maps_under_workspace(world, tmp_path):
    assert world._container_path("src/a.py") == "/workspace/src/a.py"
    assert world._host_path("src/a.py") == tmp_path / "src" / "a.py"


def test_absolute_workspace_path_allowed(world, tmp_path):
    assert world._container_path("/workspace/src") == "/workspace/src"
    assert world._host_path("/workspace/src") == tmp_path / "src"


def test_dotdot_escape_rejected(world):
    with pytest.raises(SandboxError):
        world._container_path("/workspace/../etc")
    with pytest.raises(SandboxError):
        world._host_path("/workspace/../etc")


def test_relative_dotdot_escape_rejected(world):
    with pytest.raises(SandboxError):
        world._host_path("../../etc/passwd")


def test_outside_absolute_path_rejected(world):
    with pytest.raises(SandboxError):
        world._container_path("/etc/passwd")
    with pytest.raises(SandboxError):
        world._host_path("/etc/passwd")


def test_inner_dotdot_that_stays_inside_is_normalized(world, tmp_path):
    assert world._host_path("/workspace/src/../a.py") == tmp_path / "a.py"
