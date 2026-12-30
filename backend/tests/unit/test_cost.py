"""F-37 成本计价、汇总与账本存储。"""

from __future__ import annotations

import pytest

from app.config import load_config
from app.observability.cost import calculate_cost_usd, summarize_costs
from app.store.base import CostEntry
from app.store.memory import SessionStore
from app.store.sqlite import SqliteSessionStore

pytestmark = pytest.mark.unit


def _entry(session_id: str, turn_id: str, step: int, cost: float) -> CostEntry:
    return CostEntry(
        session_id=session_id,
        turn_id=turn_id,
        step=step,
        model="fake",
        input_tokens=100 * step,
        cached_tokens=10 * step,
        output_tokens=20 * step,
        cost_usd=cost,
        ts="2026-12-17T00:00:00.000+00:00",
    )


def test_cost_formula_bills_cached_at_input_price_by_default():
    cost = calculate_cost_usd(
        input_tokens=1000,
        cached_tokens=400,
        output_tokens=500,
        input_usd_per_1m=2.0,
        output_usd_per_1m=8.0,
    )
    # (600 * 2 + 400 * 2 + 500 * 8) / 1e6
    assert cost == 0.006


def test_cost_formula_supports_explicit_cached_price():
    cost = calculate_cost_usd(
        input_tokens=1000,
        cached_tokens=400,
        output_tokens=500,
        input_usd_per_1m=2.0,
        output_usd_per_1m=8.0,
        cached_input_usd_per_1m=0.5,
    )
    # (600 * 2 + 400 * 0.5 + 500 * 8) / 1e6
    assert cost == 0.0054


def test_cost_is_zero_when_prices_unset_and_cached_is_clamped():
    assert (
        calculate_cost_usd(
            input_tokens=1000,
            cached_tokens=0,
            output_tokens=500,
            input_usd_per_1m=0.0,
            output_usd_per_1m=0.0,
        )
        == 0.0
    )
    # cached 不应超过 input，避免出现负的未缓存输入
    assert (
        calculate_cost_usd(
            input_tokens=100,
            cached_tokens=999,
            output_tokens=0,
            input_usd_per_1m=1.0,
            output_usd_per_1m=0.0,
            cached_input_usd_per_1m=0.0,
        )
        == 0.0
    )


def test_summarize_costs_tracks_latest_turn_and_can_select_turn():
    entries = [
        _entry("s1", "t1", 1, 0.01),
        _entry("s1", "t1", 2, 0.02),
        _entry("s1", "t2", 1, 0.03),
    ]
    summary = summarize_costs(entries, budget_usd=0.05)
    assert summary == {
        "session_usd": 0.06,
        "turn_usd": 0.03,
        "budget_usd": 0.05,
        "remaining_usd": -0.01,
        "input_tokens": 400,
        "cached_tokens": 40,
        "output_tokens": 80,
    }
    first_turn = summarize_costs(entries, budget_usd=0.05, turn_id="t1")
    assert first_turn["turn_usd"] == 0.03  # 0.01 + 0.02
    empty = summarize_costs([], budget_usd=5.0)
    assert empty["session_usd"] == 0.0
    assert empty["turn_usd"] == 0.0
    assert empty["remaining_usd"] == 5.0


def test_price_config_defaults_and_env_override():
    cfg = load_config(environ={}, secret_file=None)
    assert cfg.provider.price_input_usd_per_1m == 0.0
    assert cfg.provider.price_output_usd_per_1m == 0.0
    assert cfg.provider.price_cached_input_usd_per_1m is None
    cfg = load_config(
        environ={
            "WCA_PROVIDER_PRICE_INPUT_USD_PER_1M": "2",
            "WCA_PROVIDER_PRICE_OUTPUT_USD_PER_1M": "8",
            "WCA_PROVIDER_PRICE_CACHED_INPUT_USD_PER_1M": "0.5",
        },
        secret_file=None,
    )
    assert cfg.provider.price_input_usd_per_1m == 2.0
    assert cfg.provider.price_output_usd_per_1m == 8.0
    assert cfg.provider.price_cached_input_usd_per_1m == 0.5


def test_memory_store_records_and_filters_costs_by_session():
    store = SessionStore()
    first = store.create(workdir="/workspace/a")
    second = store.create(workdir="/workspace/b")
    saved = store.record_cost(_entry(first.id, "t1", 1, 0.01))
    store.record_cost(_entry(second.id, "t2", 1, 0.02))
    assert saved.id == 1
    costs = store.list_costs(first.id)
    assert len(costs) == 1
    assert costs[0].cost_usd == 0.01


def test_sqlite_cost_ledger_persists_across_restart(tmp_path):
    store = SqliteSessionStore(tmp_path / "events.db")
    session = store.create(workdir="/workspace/proj")
    saved = store.record_cost(_entry(session.id, "t1", 1, 0.001234))
    store.close()

    assert saved.id >= 1
    reopened = SqliteSessionStore(tmp_path / "events.db")
    try:
        costs = reopened.list_costs(session.id)
        assert len(costs) == 1
        assert costs[0].id == saved.id
        assert costs[0].turn_id == "t1"
        assert costs[0].model == "fake"
        assert costs[0].input_tokens == 100
        assert costs[0].cached_tokens == 10
        assert costs[0].output_tokens == 20
        assert costs[0].cost_usd == 0.001234
    finally:
        reopened.close()
