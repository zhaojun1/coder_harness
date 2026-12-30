"""宿主机执行世界（F-12 信任模式）。

只去掉容器这一层；路径沙箱、只读保护名单等其余防线由安全网关继续负责。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import time
from collections.abc import Callable
from pathlib import Path

from app.safety.paths import safe_file_io
from app.sandbox.base import ExecResult, KilledReason, Mode, NetPolicy
from app.sandbox.container import DEFAULT_MAX_OUTPUT_BYTES, _decode
from app.sandbox.stream import cancel_pumps, collect_pumps, pump_stream

# 只给子进程这些变量：全量继承 os.environ 会把 WCA_PROVIDER_API_KEY / WCA_AUTH_TOKEN
# 交给模型（一条 printenv 就进事件与上下文）。
_HOST_ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR", "USER")


def _host_env(extra: dict[str, str] | None) -> dict[str, str]:
    env = {
        name: os.environ[name] for name in _HOST_ENV_ALLOWLIST if name in os.environ
    }
    env.update(extra or {})
    return env


class HostWorld:
    def __init__(
        self, *, workdir: str, max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    ) -> None:
        self._workdir = str(Path(workdir))
        self._max_output_bytes = max_output_bytes
        self.last_used = time.monotonic()

    def mode(self) -> Mode:
        return "host"

    def _host_path(self, path: str) -> Path:
        candidate = Path(path)
        return candidate if candidate.is_absolute() else Path(self._workdir) / candidate

    async def run(
        self,
        cmd: str,
        *,
        cwd: str,
        timeout: int,
        env: dict[str, str] | None = None,
        net: NetPolicy = "deny",
        on_output: Callable[[str], None] | None = None,
    ) -> ExecResult:
        # 信任模式下不隔离网络，net 仅作记录；外联控制仍由安全网关与审批负责
        self.last_used = time.monotonic()
        target = self._host_path(cwd)
        environment = _host_env(env)

        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            "sh",
            "-c",
            cmd,
            cwd=str(target),
            env=environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,  # 独立进程组，超时能整组杀
        )
        out_buf, err_buf = bytearray(), bytearray()
        out_task = asyncio.create_task(
            pump_stream(
                proc.stdout,
                out_buf,
                max_bytes=self._max_output_bytes,
                on_output=on_output,
            )
        )
        err_task = asyncio.create_task(
            pump_stream(
                proc.stderr,
                err_buf,
                max_bytes=self._max_output_bytes,
                on_output=on_output,
            )
        )
        collect = asyncio.create_task(collect_pumps(out_task, err_task))
        killed: KilledReason | None = None
        out_pump_trunc = err_pump_trunc = False
        try:
            out_pump_trunc, err_pump_trunc = await asyncio.wait_for(
                asyncio.shield(collect), timeout=timeout
            )
            await proc.wait()
        except asyncio.TimeoutError:
            killed = "timeout"
            self._kill_group(proc.pid)
            if proc.returncode is None:
                proc.kill()
            try:
                out_pump_trunc, err_pump_trunc = await asyncio.wait_for(collect, timeout=5)
            except Exception:
                await cancel_pumps(collect, out_task, err_task)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1)
        except asyncio.CancelledError:
            # 用户中断：杀整个进程组后把取消继续往上抛，由引擎落 cancelled
            self._kill_group(proc.pid)
            if proc.returncode is None:
                proc.kill()
            await cancel_pumps(collect, out_task, err_task)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1)
            raise
        else:
            self._kill_group(proc.pid)

        duration_ms = int((time.monotonic() - started) * 1000)
        exit_code = proc.returncode if proc.returncode is not None else -1
        out_text, out_truncated = _decode(bytes(out_buf), self._max_output_bytes)
        err_text, err_truncated = _decode(bytes(err_buf), self._max_output_bytes)
        return ExecResult(
            exit_code=exit_code,
            stdout=out_text,
            stderr=err_text,
            duration_ms=duration_ms,
            truncated=(
                out_truncated
                or err_truncated
                or out_pump_trunc
                or err_pump_trunc
            ),
            killed_reason=killed,
        )

    @staticmethod
    def _kill_group(pid: int) -> None:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(pid, sig)
            except (ProcessLookupError, PermissionError):
                return
            time.sleep(0.5)

    async def read(self, path: str) -> bytes:
        # H3：逐段 O_NOFOLLOW 打开，堵住 check_path 与 open 之间的软链替换
        result = await asyncio.to_thread(
            safe_file_io, self._workdir, str(self._host_path(path)), write=False
        )
        assert result is not None
        return result

    async def write(self, path: str, data: bytes) -> None:
        await asyncio.to_thread(
            safe_file_io, self._workdir, str(self._host_path(path)), write=True, data=data
        )
