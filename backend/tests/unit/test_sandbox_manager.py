"""F-12 模式切换：二次确认、理由、审计事件。"""

from __future__ import annotations

import pytest

from app.config import AppConfig, load_config
from app.sandbox import ModeSwitchError, SandboxManager

pytestmark = pytest.mark.unit


@pytest.fixture()
def manager():
    events: list[tuple[str, dict]] = []
    # H2：本文件测切换逻辑本身，显式开启服务端开关（默认关闭由 test_api_auth_h2 覆盖）
    config: AppConfig = load_config(
        environ={"WCA_SANDBOX_ALLOW_HOST_MODE": "true"}, secret_file=None
    )
    return SandboxManager(config=config, emit=lambda t, p: events.append((t, p))), events


def test_default_mode_is_container(manager, tmp_path):
    sandbox, _ = manager
    assert sandbox.mode("s1") == "container"
    assert sandbox.world("s1", str(tmp_path)).mode() == "container"


async def test_switch_to_host_requires_confirm(manager, tmp_path):
    sandbox, events = manager
    with pytest.raises(ModeSwitchError):
        await sandbox.switch_mode("s1", str(tmp_path), "host")
    assert events == []


async def test_switch_to_host_requires_reason(manager, tmp_path):
    sandbox, events = manager
    with pytest.raises(ModeSwitchError):
        await sandbox.switch_mode("s1", str(tmp_path), "host", confirm=True, reason="  ")
    assert events == []


async def test_switch_to_host_emits_mode_and_audit_events(manager, tmp_path):
    sandbox, events = manager
    await sandbox.switch_mode(
        "s1", str(tmp_path), "host", confirm=True, reason="本地调试需要"
    )
    assert sandbox.mode("s1") == "host"
    assert sandbox.world("s1", str(tmp_path)).mode() == "host"
    assert [event for event, _ in events] == ["sandbox/mode_changed", "audit/recorded"]
    assert events[1][1]["category"] == "mode"
    assert events[1][1]["reason"] == "本地调试需要"


async def test_switch_back_to_container_needs_no_confirm(manager, tmp_path):
    sandbox, events = manager
    await sandbox.switch_mode("s1", str(tmp_path), "host", confirm=True, reason="调试")
    await sandbox.switch_mode("s1", str(tmp_path), "container")
    assert sandbox.mode("s1") == "container"
    assert len(events) == 4


async def test_same_mode_is_noop(manager, tmp_path):
    sandbox, events = manager
    await sandbox.switch_mode("s1", str(tmp_path), "container")
    assert events == []
