"""真实 Agent 驱动（F-51）：用本项目的 Engine + provider 在隔离工作区跑任务。

评测工作区是临时目录，用 HostWorld 直接读写（不需要容器）；sandbox 模式开关
在评测里恒为 host，且配置默认 allow_host_mode=false 不受影响——这里不走 API
的 switch_mode，而是直接构造 HostWorld，属于评测 harness 的受控调用。
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app.config import AppConfig
from app.engine.loop import Engine
from app.provider.base import Provider
from app.provider.factory import build_provider
from app.sandbox.base import ExecutionWorld
from app.sandbox.host import HostWorld
from app.store.base import CostEntry, Event
from app.store.memory import SessionStore
from app.tools import build_default_registry


class _EvalSandbox:
    """最小沙箱：评测工作区固定用 HostWorld，不做模式切换。"""

    def world(self, session_id: str, host_workdir: str) -> ExecutionWorld:
        return HostWorld(workdir=host_workdir)

    async def close(self, session_id: str) -> None:
        return None


def make_real_run_agent(
    config: AppConfig, *, provider: Provider | None = None
) -> "RunAgent":
    """构造一个用真实 Engine 驱动任务的可调用，供 runner.run_task 使用。"""
    from app.eval.runner import RunAgent

    def run_agent(workdir: str, prompt: str, timeout_s: int) -> tuple[list[Event], list[CostEntry]]:
        store = SessionStore()
        session = store.create(workdir=workdir)
        engine = Engine(
            store=store,
            registry=build_default_registry(),
            sandbox=_EvalSandbox(),
            provider=provider or build_provider(config),
            config=config,
        )
        turn_id, _ = engine.begin_turn(session.id, prompt)

        async def _run() -> None:
            await asyncio.wait_for(engine.run_turn(session.id, turn_id), timeout=timeout_s)

        try:
            asyncio.run(_run())
        except asyncio.TimeoutError:
            pass  # 超时按未完成任务处理，verify 仍会跑，反映真实结果
        return list(session.events), list(store.list_costs(session.id))

    return run_agent


def default_eval_config(**overrides: Any) -> AppConfig:
    """评测默认配置：继承进程 WCA_*（含 WCA_CONFIG 指向的 config.toml），
    再叠加 temperature=0 / 评测模型 / host 执行；调用方覆盖项优先级最高。"""
    import os

    from app.config import load_config

    env: dict[str, str] = dict(os.environ)  # 继承 WCA_CONFIG / WCA_PROVIDER_BASE_URL 等
    env.setdefault("WCA_PROVIDER_TEMPERATURE", "0")
    env.setdefault("WCA_PROVIDER_MODEL", "qwen4:35b-a3b")
    # 评测限步：简单任务 12 步足够，避免 50 步上限 × qwen4 思考链拖到超时
    env.setdefault("WCA_ENGINE_MAX_STEPS_PER_TURN", "12")
    env.setdefault("WCA_PROVIDER_TIMEOUT_S", "60")
    env.setdefault("WCA_PROVIDER_MAX_RETRIES", "1")
    env["WCA_SANDBOX_ALLOW_HOST_MODE"] = "true"  # 评测硬编码 host，规避开关
    env.update({k: str(v) for k, v in overrides.items()})
    # 若进程没指定 WCA_CONFIG 且仓库根有 config.toml（本机模型地址），自动采用
    if not env.get("WCA_CONFIG"):
        root_config = Path(__file__).resolve().parents[3] / "config.toml"
        if root_config.is_file():
            env["WCA_CONFIG"] = str(root_config)
    return load_config(environ=env, secret_file=None)
