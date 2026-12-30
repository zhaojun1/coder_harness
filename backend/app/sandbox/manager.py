"""会话级执行世界与模式切换（F-12）。"""

from __future__ import annotations

from collections.abc import Callable

from app.config import AppConfig
from app.sandbox.base import ExecutionWorld, Mode
from app.sandbox.container import ContainerWorld
from app.sandbox.host import HostWorld

Emit = Callable[[str, dict], None]


class ModeSwitchError(ValueError):
    """模式切换被拒。"""


class SandboxManager:
    def __init__(self, *, config: AppConfig, emit: Emit) -> None:
        self._config = config
        self._emit = emit
        self._worlds: dict[str, ExecutionWorld] = {}
        self._modes: dict[str, Mode] = {}

    def mode(self, session_id: str) -> Mode:
        return self._modes.get(session_id, "container")

    def restore_mode(self, session_id: str, mode: Mode) -> None:
        """重启后按事件库里的会话模式恢复；不落事件（历史里已经有切换记录）。

        H2：服务端未开启信任模式时，历史里的 host 也强制降级为 container，
        否则攻击者只要让库里留下 host 记录，重启后就能绕过开关继续执行。
        """
        if mode == "host" and not self._config.sandbox.allow_host_mode:
            self._modes[session_id] = "container"
        else:
            self._modes[session_id] = mode

    def world(self, session_id: str, host_workdir: str) -> ExecutionWorld:
        world = self._worlds.get(session_id)
        if world is None:
            world = self._build(self.mode(session_id), session_id, host_workdir)
            self._worlds[session_id] = world
        return world

    def _build(
        self, mode: Mode, session_id: str, host_workdir: str
    ) -> ExecutionWorld:
        if mode == "host":
            return HostWorld(workdir=host_workdir)
        return ContainerWorld(
            session_id=session_id,
            host_workdir=host_workdir,
            config=self._config.sandbox,
        )

    async def switch_mode(
        self,
        session_id: str,
        host_workdir: str,
        mode: Mode,
        *,
        confirm: bool = False,
        reason: str = "",
    ) -> Mode:
        current = self.mode(session_id)
        # H2：即便要切换的模式与当前相同，也不能在开关关闭时把会话变成 host
        # （例如存量 host 会话在 switch_mode("host") 时借快捷返回重新生效）。
        if mode == current:
            if mode == "host" and not self._config.sandbox.allow_host_mode:
                raise ModeSwitchError("信任模式已在服务端禁用（WCA_SANDBOX_ALLOW_HOST_MODE）")
            return current
        if mode == "host":
            # H2：服务端总开关优先于请求体 confirm；默认禁用，必须显式开启
            if not self._config.sandbox.allow_host_mode:
                raise ModeSwitchError("信任模式已在服务端禁用（WCA_SANDBOX_ALLOW_HOST_MODE）")
            if not confirm:
                raise ModeSwitchError("切到信任模式必须二次确认（confirm=true）")
            if not reason.strip():
                raise ModeSwitchError("切到信任模式必须填写理由")

        old = self._worlds.pop(session_id, None)
        close = getattr(old, "close", None)
        if close is not None:
            await close()

        self._modes[session_id] = mode
        # session_id 进 payload：调用方靠它把事件落到对应会话
        payload = {"session_id": session_id, "from": current, "to": mode, "reason": reason}
        self._emit("sandbox/mode_changed", payload)
        self._emit("audit/recorded", {"category": "mode", **payload})
        return mode

    async def close(self, session_id: str) -> None:
        world = self._worlds.pop(session_id, None)
        self._modes.pop(session_id, None)
        close = getattr(world, "close", None)
        if close is not None:
            await close()
