"""只读终端输出广播（F-43）。

终端流是实时跟随，不入事件库：每个订阅者一个队列，命令输出块进来就推；
没有订阅者时直接丢弃，不增加任何存储负担。
"""

from __future__ import annotations

import asyncio
from typing import Any

from app.store.base import SCHEMA_VERSION, new_event_id, now_iso

TERMINAL_EVENT_TYPE = "terminal/output"
# 慢订阅者（不读 SSE）不能把内存撑爆：队列有上限，满了丢最旧帧
MAX_QUEUE_FRAMES = 256


class TerminalHub:
    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self._seqs: dict[str, int] = {}

    def publish(self, session_id: str, payload: dict[str, Any]) -> None:
        queues = self._subscribers.get(session_id)
        if not queues:
            return
        seq = self._seqs.get(session_id, 0) + 1
        self._seqs[session_id] = seq
        frame = {
            "event_id": new_event_id(),
            "session_id": session_id,
            "seq": seq,
            "ts": now_iso(),
            "type": TERMINAL_EVENT_TYPE,
            "schema_version": SCHEMA_VERSION,
            "payload": payload,
        }
        for queue in list(queues):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(frame)

    def subscribe(self, session_id: str) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=MAX_QUEUE_FRAMES)
        self._subscribers.setdefault(session_id, set()).add(queue)
        return queue

    def unsubscribe(
        self, session_id: str, queue: asyncio.Queue[dict[str, Any]]
    ) -> None:
        subscribers = self._subscribers.get(session_id)
        if subscribers is None:
            return
        subscribers.discard(queue)
        if not subscribers:
            self._subscribers.pop(session_id, None)
