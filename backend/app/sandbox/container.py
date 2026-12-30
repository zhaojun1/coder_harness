"""容器执行世界（F-08 / F-10 / F-11）。

每会话一个常驻容器；命令经 `docker exec` 在容器内以独立进程组运行，
结束或超时都杀整个进程组，不留孤儿。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from app.config.settings import SandboxConfig
from app.safety.paths import safe_file_io
from app.sandbox.base import ExecResult, KilledReason, Mode, NetPolicy
from app.sandbox.stream import cancel_pumps, collect_pumps, pump_stream

CONTAINER_WORKDIR = "/workspace"
DEFAULT_MAX_OUTPUT_BYTES = 4 * 1024 * 1024


class SandboxError(RuntimeError):
    """沙箱不可用或操作被拒；由工具层转成 ToolOutput(ok=False)。"""


def _decode(data: bytes, limit: int) -> tuple[str, bool]:
    truncated = len(data) > limit
    if truncated:
        data = data[:limit]
    return data.decode("utf-8", "replace"), truncated


class ContainerWorld:
    def __init__(
        self,
        *,
        session_id: str,
        host_workdir: str,
        config: SandboxConfig,
        docker: str = "docker",
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    ) -> None:
        self._session_id = session_id
        self._host_workdir = str(Path(host_workdir))
        self._config = config
        self._docker = docker
        self._max_output_bytes = max_output_bytes
        self._started = False
        self.last_used = time.monotonic()

    @property
    def name(self) -> str:
        return f"wca-{self._session_id}"

    def mode(self) -> Mode:
        return "container"

    async def ensure(self) -> None:
        if self._started:
            return
        if await self._running():
            self._started = True
            return
        await self._exec_docker(["rm", "-f", self.name])
        argv = [
            self._docker,
            "run",
            "-d",
            "--name",
            self.name,
            # tini 作为 PID 1 回收僵尸进程，否则被杀的进程组会堆积成 defunct
            "--init",
            "--network",
            "none",
            "--cpus",
            str(self._config.cpus),
            "--memory",
            self._config.memory,
            "--memory-swap",
            self._config.memory,
            "--pids-limit",
            str(self._config.pids_limit),
            "--cap-drop",
            "ALL",
            "--user",
            f"{self._config.uid}:{self._config.uid}",
            "-v",
            f"{self._host_workdir}:{CONTAINER_WORKDIR}:rw",
            "--workdir",
            CONTAINER_WORKDIR,
            self._config.image,
            "sleep",
            "infinity",
        ]
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise SandboxError(
                "沙箱容器启动失败：" + stderr.decode("utf-8", "replace").strip()
            )
        self._started = True

    async def _running(self) -> bool:
        proc = await asyncio.create_subprocess_exec(
            self._docker,
            "inspect",
            "-f",
            "{{.State.Running}}",
            self.name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        return proc.returncode == 0 and out.decode().strip() == "true"

    async def _exec_docker(self, args: list[str]) -> None:
        proc = await asyncio.create_subprocess_exec(
            self._docker,
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.communicate()

    def _container_path(self, path: str) -> str:
        candidate = self._normalize(path)
        try:
            relative = candidate.relative_to(CONTAINER_WORKDIR)
        except ValueError:
            raise SandboxError(f"容器内路径必须在 {CONTAINER_WORKDIR} 下：{path}") from None
        return str(Path(CONTAINER_WORKDIR) / relative)

    def _host_path(self, path: str) -> Path:
        relative = self._normalize(path).relative_to(CONTAINER_WORKDIR)
        return Path(self._host_workdir) / relative

    @staticmethod
    def _normalize(path: str) -> Path:
        """规范化后再判边界：纯词法 relative_to 会放过 `/workspace/../etc`（M0-SEC M6）。"""
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = Path(CONTAINER_WORKDIR) / candidate
        normalized = Path(os.path.normpath(candidate))
        if ".." in normalized.parts:
            raise SandboxError(f"容器内路径不能含 ..：{path}")
        try:
            normalized.relative_to(CONTAINER_WORKDIR)
        except ValueError:
            raise SandboxError(f"容器内路径必须在 {CONTAINER_WORKDIR} 下：{path}") from None
        return normalized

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
        if net != "deny":
            raise SandboxError("沙箱默认禁外联；M0 未开放 allow，需要外网请走审批")
        await self.ensure()
        self.last_used = time.monotonic()

        pidfile = f"/tmp/wca-pgid-{uuid.uuid4().hex}"
        inner = f'echo $$ > {pidfile}; exec sh -c "$1"'
        argv = [self._docker, "exec", "-i", "-w", self._container_path(cwd)]
        for key, value in (env or {}).items():
            argv += ["-e", f"{key}={value}"]
        # setsid 必须带 -w：否则它在进程组首时会 fork 并立刻返回 0，
        # docker exec 就拿不到真实退出码，命令还会留在后台跑
        argv += [self.name, "setsid", "-w", "sh", "-c", inner, "_", cmd]

        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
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
            await self._kill_group(pidfile)
            if proc.returncode is None:
                proc.kill()
            try:
                out_pump_trunc, err_pump_trunc = await asyncio.wait_for(collect, timeout=5)
            except Exception:
                await cancel_pumps(collect, out_task, err_task)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1)
        except asyncio.CancelledError:
            # 用户中断：杀整个进程组后把取消继续往上抛，由引擎落 cancelled。
            # 清理单独起任务并 shield：再被取消一次也拦不断它
            kill = asyncio.create_task(self._kill_group(pidfile))
            if proc.returncode is None:
                proc.kill()
            await cancel_pumps(collect, out_task, err_task)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), timeout=1)
            await asyncio.shield(kill)
            raise
        else:
            # 正常结束也要清掉进程组，避免后台子进程残留
            await self._kill_group(pidfile)

        duration_ms = int((time.monotonic() - started) * 1000)
        exit_code = proc.returncode if proc.returncode is not None else -1
        if killed is None:
            killed = await self._detect_kill_reason(exit_code, bytes(err_buf))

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

    async def _kill_group(self, pidfile: str) -> None:
        script = (
            f'pgid=$(cat {pidfile} 2>/dev/null || true); '
            'if [ -n "$pgid" ]; then '
            # 容器内 /bin/sh 是 dash，kill 不认 `-- -PGID`，只能写 `-PGID`
            'kill -TERM -"$pgid" 2>/dev/null || true; '
            'sleep 0.5; '
            'kill -KILL -"$pgid" 2>/dev/null || true; '
            "fi; "
            f"rm -f {pidfile}"
        )
        await self._exec_docker(["exec", self.name, "sh", "-c", script])

    async def _detect_kill_reason(
        self, exit_code: int, stderr: bytes
    ) -> KilledReason | None:
        text = stderr.decode("utf-8", "replace")
        if "Resource temporarily unavailable" in text:
            return "pids_limit"
        if exit_code == 137:
            proc = await asyncio.create_subprocess_exec(
                self._docker,
                "inspect",
                "-f",
                "{{.State.OOMKilled}}",
                self.name,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await proc.communicate()
            if out.decode().strip() == "true":
                return "oom"
        return None

    async def read(self, path: str) -> bytes:
        # H3：容器内的文件读写实际由宿主 open，逐段 O_NOFOLLOW 防 check→open 软链替换
        result = await asyncio.to_thread(
            safe_file_io,
            self._host_workdir,
            str(self._host_path(path)),
            write=False,
        )
        assert result is not None
        return result

    async def write(self, path: str, data: bytes) -> None:
        await asyncio.to_thread(
            safe_file_io,
            self._host_workdir,
            str(self._host_path(path)),
            write=True,
            data=data,
        )

    async def close(self) -> None:
        if not self._started:
            return
        await self._exec_docker(["rm", "-f", self.name])
        self._started = False
