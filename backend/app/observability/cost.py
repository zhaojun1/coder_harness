"""成本计价与汇总（F-37）。

单价来自 `provider.price_*_usd_per_1m`（每 1M token 美元）；默认 0 表示不计价。
`input_tokens` 按 provider 协议包含缓存命中的部分，缓存部分可单独定价，
未配置时按输入单价计。金额统一保留 6 位小数（微美元）。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.store.base import CostEntry

USD_DECIMALS = 6


def calculate_cost_usd(
    *,
    input_tokens: int,
    cached_tokens: int,
    output_tokens: int,
    input_usd_per_1m: float,
    output_usd_per_1m: float,
    cached_input_usd_per_1m: float | None = None,
) -> float:
    tokens_in = max(0, int(input_tokens))
    cached = min(max(0, int(cached_tokens)), tokens_in)
    tokens_out = max(0, int(output_tokens))
    cached_price = (
        input_usd_per_1m
        if cached_input_usd_per_1m is None
        else cached_input_usd_per_1m
    )
    cost = (
        (tokens_in - cached) * input_usd_per_1m
        + cached * cached_price
        + tokens_out * output_usd_per_1m
    ) / 1_000_000
    return round(cost, USD_DECIMALS)


def summarize_costs(
    entries: Sequence[CostEntry],
    *,
    budget_usd: float,
    turn_id: str | None = None,
) -> dict[str, Any]:
    """按账本汇总成 `/cost` 与 `budget/updated` 共用的口径。

    `turn_id` 缺省取账本里最近一条记录的轮次；`remaining_usd` 可为负（已超支）。
    """
    ordered = sorted(entries, key=lambda item: (item.ts, item.id))
    session_usd = round(sum(item.cost_usd for item in ordered), USD_DECIMALS)
    target_turn = turn_id
    if target_turn is None and ordered:
        target_turn = ordered[-1].turn_id
    turn_usd = round(
        sum(item.cost_usd for item in ordered if item.turn_id == target_turn),
        USD_DECIMALS,
    )
    budget = round(float(budget_usd), USD_DECIMALS)
    return {
        "session_usd": session_usd,
        "turn_usd": turn_usd,
        "budget_usd": budget,
        "remaining_usd": round(budget - session_usd, USD_DECIMALS),
        "input_tokens": sum(item.input_tokens for item in ordered),
        "cached_tokens": sum(item.cached_tokens for item in ordered),
        "output_tokens": sum(item.output_tokens for item in ordered),
    }
