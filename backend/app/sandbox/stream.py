"""子进程输出流式读取（F-43 只读终端）。

执行世界在收集 stdout / stderr 的同时把文本块回调出去；回调只服务展示，
出错不能影响命令本身与最终 ExecResult。
"""

from __future__ import annotations

import asyncio
import codecs
from collections.abc import Callable

OutputCallback = Callable[[str], None]


def _notify(on_output: OutputCallback | None, text: str) -> None:
    if on_output is None or not text:
        return
    try:
        on_output(text)
    except Exception:
        # 展示层故障不能打断命令执行与输出收集
        pass


async def pump_stream(
    stream: asyncio.StreamReader | None,
    sink: bytearray,
    *,
    max_bytes: int,
    on_output: OutputCallback | None = None,
) -> bool:
    """读尽一条管道：累计到 sink（上限 max_bytes），有回调就边读边推送。

    返回输出是否因超过 max_bytes 被截断。
    """
    if stream is None:
        return False
    decoder = (
        codecs.getincrementaldecoder("utf-8")("replace")
        if on_output is not None
        else None
    )
    truncated = False
    forward_remaining = max_bytes
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        remaining = max_bytes - len(sink)
        if remaining > 0:
            sink.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated = True
        else:
            truncated = True
        if decoder is not None and forward_remaining > 0:
            forwarded = chunk[:forward_remaining]
            forward_remaining -= len(forwarded)
            _notify(on_output, decoder.decode(forwarded))
    if decoder is not None:
        _notify(on_output, decoder.decode(b"", final=True))
    return truncated


async def collect_pumps(
    out_task: asyncio.Task[bool], err_task: asyncio.Task[bool]
) -> tuple[bool, bool]:
    results = await asyncio.gather(out_task, err_task, return_exceptions=True)
    return (results[0] is True, results[1] is True)


async def cancel_pumps(
    collect_task: asyncio.Task[tuple[bool, bool]],
    out_task: asyncio.Task[bool],
    err_task: asyncio.Task[bool],
) -> None:
    collect_task.cancel()
    for task in (out_task, err_task):
        if not task.done():
            task.cancel()
    await asyncio.gather(collect_task, out_task, err_task, return_exceptions=True)
