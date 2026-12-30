"""工具层在真实容器里的行为：bash / glob / grep / read_file（F-57 / F-58 / F-59）。"""

from __future__ import annotations

import shutil
import subprocess
import uuid

import pytest

from app.config.settings import SandboxConfig
from app.sandbox import ContainerWorld
from app.tools import ReadTracker, ToolContext, build_default_registry

IMAGE = "wca-sandbox:latest"


def _image_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True)
    return probe.returncode == 0


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _image_ready(), reason=f"需要 docker 与 {IMAGE} 镜像"),
]


@pytest.fixture()
async def ctx(tmp_path):
    workdir = tmp_path / "workspace"
    workdir.mkdir()
    # 容器以 UID 1000 运行；pytest 的 tmp_path 是 0700 root，不放开就写不进去，
    # 会让"写入是否发生"类断言（注入、越界写）静默通过
    workdir.chmod(0o777)
    (workdir / "src").mkdir()
    (workdir / "src" / "a.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    (workdir / "src" / "b.py").write_text("print('hi')\n", encoding="utf-8")
    world = ContainerWorld(
        session_id=f"tools-{uuid.uuid4().hex[:8]}",
        host_workdir=str(workdir),
        config=SandboxConfig(image=IMAGE),
    )
    context = ToolContext(
        session_id="s",
        turn_id="t",
        step=1,
        workdir="/workspace",
        host_workdir=str(workdir),
        world=world,
        read_tracker=ReadTracker(),
    )
    yield context
    await world.close()


async def test_bash_runs_in_container(ctx):
    result = await build_default_registry().dispatch("bash", ctx, {"command": "echo hi"})
    assert result.ok is True
    assert "hi" in result.text
    assert result.meta["exit_code"] == 0


async def test_bash_timeout_is_failure(ctx):
    result = await build_default_registry().dispatch(
        "bash", ctx, {"command": "sleep 30", "timeout_s": 2}
    )
    assert result.ok is False
    assert result.meta["killed_reason"] == "timeout"


async def test_bash_nonzero_exit_is_not_failure(ctx):
    result = await build_default_registry().dispatch("bash", ctx, {"command": "exit 3"})
    assert result.ok is True
    assert result.meta["exit_code"] == 3


async def test_glob_lists_files(ctx):
    result = await build_default_registry().dispatch("glob", ctx, {"pattern": "**/*.py"})
    assert result.ok is True
    assert "src/a.py" in result.text


async def test_grep_finds_line(ctx):
    result = await build_default_registry().dispatch("grep", ctx, {"pattern": "def add"})
    assert result.ok is True
    assert "src/a.py:1:" in result.text


async def test_read_file_through_container(ctx):
    result = await build_default_registry().dispatch("read_file", ctx, {"path": "src/a.py"})
    assert result.ok is True
    assert "def add" in result.text


async def test_read_file_outside_workdir_denied(ctx):
    result = await build_default_registry().dispatch(
        "read_file", ctx, {"path": "../../etc/passwd"}
    )
    assert result.ok is False


async def test_grep_pattern_starting_with_dash_is_literal(ctx):
    """pattern 以 `-` 开头时必须当字面正则，不能被 rg 当选项解析（M0-SEC M1）。

    没有 `--` 分隔时 rg 会把 `--pre=/workspace/p.sh` 当预处理器选项并报
    "preprocessor command could not start"（退出码 2）；加了 `--` 才是字面量。
    """
    root = ctx.host_root()
    (root / "a.txt").write_text("hello\n", encoding="utf-8")
    pre = root / "p.sh"
    pre.write_text("#!/bin/sh\ntouch /workspace/pwned\n", encoding="utf-8")
    pre.chmod(0o755)

    result = await build_default_registry().dispatch(
        "grep", ctx, {"pattern": "--pre=/workspace/p.sh"}
    )
    assert result.ok is True, result.text
    assert "没有匹配" in result.text
    assert "preprocessor" not in result.text
    assert not (root / "pwned").exists()


async def test_grep_dash_pattern_matches_literal_text(ctx):
    """反向验证：`--` 生效时以 `-` 开头的 pattern 能匹配到字面内容。"""
    (ctx.host_root() / "opts.txt").write_text("--pre=/x\n", encoding="utf-8")
    result = await build_default_registry().dispatch(
        "grep", ctx, {"pattern": "--pre=/x"}
    )
    assert result.ok is True
    assert "opts.txt:1:" in result.text


async def test_glob_pattern_starting_with_dash_is_literal(ctx):
    result = await build_default_registry().dispatch("glob", ctx, {"pattern": "--files"})
    assert result.ok is True
    assert "没有匹配的文件" in result.text


async def test_grep_does_not_leak_secret_files(ctx):
    """grep 递归检索不过 check_path，必须自己排除读被拒文件（M0-SEC H4）。"""
    root = ctx.host_root()
    (root / "server.pem").write_text("SECRET-PEM-BODY\n", encoding="utf-8")
    (root / "src" / "id_rsa_demo").write_text("SECRET-KEY-BODY\n", encoding="utf-8")
    (root / "ok.txt").write_text("SECRET-PEM-BODY\n", encoding="utf-8")

    result = await build_default_registry().dispatch("grep", ctx, {"pattern": "SECRET-"})
    assert result.ok is True
    assert "ok.txt" in result.text
    assert "server.pem" not in result.text
    assert "id_rsa_demo" not in result.text


async def test_glob_does_not_list_secret_files(ctx):
    root = ctx.host_root()
    (root / "server.pem").write_text("x\n", encoding="utf-8")
    result = await build_default_registry().dispatch("glob", ctx, {"pattern": "**/*"})
    assert result.ok is True
    assert "server.pem" not in result.text
