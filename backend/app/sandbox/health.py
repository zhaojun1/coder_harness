"""沙箱可用性探测（`/api/health` 用，F-49）。"""

from __future__ import annotations

import asyncio


async def sandbox_available(
    image: str, *, docker: str = "docker", timeout_s: float = 10.0
) -> bool:
    """docker 可用且沙箱镜像在本地，才算沙箱就绪；探测失败只降级，不抛异常。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            docker,
            "image",
            "inspect",
            image,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=timeout_s)
    except (OSError, asyncio.TimeoutError):
        return False
    return proc.returncode == 0
