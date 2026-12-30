"""F-08 / F-10 / F-11：容器执行世界（需要 docker 与 wca-sandbox:latest）。"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import uuid

import pytest

from app.config.settings import SandboxConfig
from app.sandbox import ContainerWorld, SandboxError

IMAGE = "wca-sandbox:latest"


def _image_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(
        ["docker", "image", "inspect", IMAGE], capture_output=True
    )
    return probe.returncode == 0


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _image_ready(), reason=f"需要 docker 与 {IMAGE} 镜像"),
]


@pytest.fixture()
async def world(tmp_path):
    workdir = tmp_path / "workspace"
    workdir.mkdir()
    # 容器以 UID 1000 运行；pytest 的 tmp_path 是 0700 root，不放开编译产物写不进去
    workdir.chmod(0o777)
    (workdir / "a.txt").write_text("hello\n", encoding="utf-8")
    instance = ContainerWorld(
        session_id=f"test-{uuid.uuid4().hex[:8]}",
        host_workdir=str(workdir),
        config=SandboxConfig(image=IMAGE),
    )
    yield instance
    await instance.close()


async def test_run_returns_stdout(world):
    result = await world.run("echo hi", cwd=".", timeout=60)
    assert result.exit_code == 0
    assert "hi" in result.stdout
    assert result.killed_reason is None


async def test_workspace_mount_is_writable(world):
    await world.write("/workspace/b.txt", b"x\n")
    assert await world.read("/workspace/b.txt") == b"x\n"
    assert await world.read("a.txt") == b"hello\n"


async def test_network_is_denied(world):
    dns = await world.run("getent hosts example.com", cwd=".", timeout=60)
    assert dns.exit_code != 0
    http = await world.run("curl -sS -m 5 https://example.com", cwd=".", timeout=60)
    assert http.exit_code != 0


async def test_timeout_kills_process_group(world):
    result = await world.run("sleep 30", cwd=".", timeout=2)
    assert result.killed_reason == "timeout"
    check = await world.run('pgrep -f "sleep 3[0-9]" || true', cwd=".", timeout=60)
    assert check.stdout.strip() == ""


async def test_cancel_kills_process_group(world):
    """F-06：被取消时同样杀容器内进程组，并把取消继续往上抛。"""
    task = asyncio.create_task(world.run("sleep 30", cwd=".", timeout=60))
    await asyncio.sleep(1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    check = await world.run('pgrep -f "sleep 3[0-9]" || true', cwd=".", timeout=60)
    assert check.stdout.strip() == ""


async def test_allow_net_rejected(world):
    with pytest.raises(SandboxError):
        await world.run("echo hi", cwd=".", timeout=30, net="allow")


async def test_container_removed_on_close(tmp_path):
    instance = ContainerWorld(
        session_id=f"test-{uuid.uuid4().hex[:8]}",
        host_workdir=str(tmp_path),
        config=SandboxConfig(image=IMAGE),
    )
    await instance.ensure()
    name = instance.name
    await instance.close()
    probe = subprocess.run(["docker", "inspect", name], capture_output=True)
    assert probe.returncode != 0


async def test_dev_toolchain_available(world):
    """镜像预装常用工具链：命令能找到，不需要运行期 apt 安装。"""
    result = await world.run(
        'for t in gcc g++ make cmake ninja python3 pip3 node npm jq unzip zip pkg-config; do '
        'command -v "$t" >/dev/null || { echo "missing $t"; exit 1; }; done',
        cwd=".",
        timeout=60,
    )
    assert result.exit_code == 0, result.stderr


async def test_can_compile_cpp(world):
    """能实际编译并运行 C++：这是工具链可用的证明，不只是版本字符串存在。"""
    await world.write(
        "/workspace/hello.cpp",
        b'#include <iostream>\nint main() { std::cout << "hello-toolchain\\n"; }\n',
    )
    result = await world.run(
        "g++ -O2 -o /workspace/hello /workspace/hello.cpp && /workspace/hello",
        cwd=".",
        timeout=60,
    )
    assert result.exit_code == 0, result.stderr
    assert "hello-toolchain" in result.stdout
