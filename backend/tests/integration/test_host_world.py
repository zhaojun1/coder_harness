"""F-12 信任模式：宿主机执行世界。"""

from __future__ import annotations

import asyncio

import pytest

from app.sandbox import HostWorld

pytestmark = pytest.mark.integration


@pytest.fixture()
async def world(tmp_path):
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    return HostWorld(workdir=str(tmp_path))


def test_mode_is_host(world):
    assert world.mode() == "host"


async def test_run_and_read_write(world):
    result = await world.run("echo hi", cwd=".", timeout=30)
    assert result.exit_code == 0
    assert "hi" in result.stdout
    await world.write("b.txt", b"x\n")
    assert await world.read("b.txt") == b"x\n"
    assert await world.read("a.txt") == b"hello\n"


async def test_timeout_kills_process_group(world):
    result = await world.run("sleep 30", cwd=".", timeout=2)
    assert result.killed_reason == "timeout"
    check = await world.run('pgrep -f "sleep 3[0-9]" || true', cwd=".", timeout=30)
    assert check.stdout.strip() == ""


async def test_cancel_kills_process_group(world):
    """F-06：被取消时同样杀整个进程组，并把取消继续往上抛。"""
    task = asyncio.create_task(world.run("sleep 30", cwd=".", timeout=60))
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    check = await world.run('pgrep -f "sleep 3[0-9]" || true', cwd=".", timeout=30)
    assert check.stdout.strip() == ""


async def test_secrets_not_inherited_by_subprocess(world, monkeypatch):
    monkeypatch.setenv("WCA_PROVIDER_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("WCA_AUTH_TOKEN", "tok-should-not-leak")
    result = await world.run("env", cwd=".", timeout=30)
    assert "sk-should-not-leak" not in result.stdout
    assert "tok-should-not-leak" not in result.stdout


async def test_explicit_env_is_passed_through(world):
    result = await world.run('echo "$WCA_PROVIDER_API_KEY"', cwd=".", timeout=30, env={"WCA_PROVIDER_API_KEY": "explicit"})
    assert result.stdout.strip() == "explicit"
