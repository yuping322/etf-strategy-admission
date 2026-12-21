"""Unit tests for etf_all_weather_trend (v4.1) strategy bundle and admission profiles."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import yaml

from etf_strategy_admission.cards import load_card
from etf_strategy_admission.profiles import load_profile
from etf_strategy_admission.strategy_api import StrategyRequest

REPO_ROOT = Path(__file__).resolve().parents[2]
STRATEGY_DIR = REPO_ROOT / "strategies/etf_all_weather_trend"


def _load_strategy_module():
    path = STRATEGY_DIR / "etf_all_weather_trend.py"
    spec = importlib.util.spec_from_file_location("etf_all_weather_trend", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_mock_request(
    prices_df: pd.DataFrame,
    universe_df: pd.DataFrame,
    signal_config: dict[str, object],
    portfolio_state: object | None = None,
) -> StrategyRequest:
    data = SimpleNamespace(
        universe=lambda: universe_df.copy(),
        history=lambda codes, fields=None: prices_df[prices_df["security_code"].isin(codes)].copy(),
    )
    runtime = SimpleNamespace(
        strategy_id="etf_all_weather_trend",
        strategy_version="v1",
        profile_id="aw_trend_6etf_v41",
        runtime_spec_hash="test_hash",
        max_single_etf_weight=1.0,
        signal_config=signal_config,
        risk_budget={"max_total_exposure": 1.0},
        rebalance_config={"frequency": "daily"},
    )
    context = SimpleNamespace(
        as_of_date=pd.Timestamp("2025-06-18").date(),
        effective_from=pd.Timestamp("2025-06-19").date(),
        known_cutoff=pd.Timestamp("2025-06-18 15:00:00+08:00"),
        decision_at=pd.Timestamp("2025-06-18 15:05:00+08:00"),
        data_snapshot_id="test_snap",
        decision_time="T_close",
        run_id="test_run",
        mode="backtest",
    )
    return SimpleNamespace(
        data=data,
        runtime=runtime,
        context=context,
        portfolio_state=portfolio_state,
    )  # type: ignore[return-value]


def _build_universe() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "security_code": "159915.SZ",
                "sleeve": "equity_cn",
                "tracking_index_id": "IDX_CHINEXT",
                "clone_group_id": "CG_CHINEXT",
            },
            {
                "security_code": "510880.SH",
                "sleeve": "dividend",
                "tracking_index_id": "IDX_DIV",
                "clone_group_id": "CG_DIV",
            },
            {
                "security_code": "513100.SH",
                "sleeve": "equity_us",
                "tracking_index_id": "IDX_NDX",
                "clone_group_id": "CG_NDX",
            },
            {
                "security_code": "513180.SH",
                "sleeve": "equity_hk",
                "tracking_index_id": "IDX_HSTECH",
                "clone_group_id": "CG_HSTECH",
            },
            {
                "security_code": "518880.SH",
                "sleeve": "commodity",
                "tracking_index_id": "IDX_GOLD",
                "clone_group_id": "CG_GOLD",
            },
            {
                "security_code": "511260.SH",
                "sleeve": "defensive",
                "tracking_index_id": "IDX_10Y_CGB",
                "clone_group_id": "CG_10Y_CGB",
            },
            {
                "security_code": "511880.SH",
                "sleeve": "cash",
                "tracking_index_id": "IDX_MMF",
                "clone_group_id": "CG_MMF",
            },
        ]
    )


def _build_synthetic_prices(dates: pd.DatetimeIndex) -> pd.DataFrame:
    rng = np.random.default_rng(42)
    n = len(dates)
    series_map = {
        "159915.SZ": np.linspace(1.5, 2.5, n) + rng.normal(0, 0.015, n),
        "510880.SH": np.linspace(3.6, 3.1, n) + rng.normal(0, 0.015, n),
        "513100.SH": np.linspace(2.2, 1.3, n) + rng.normal(0, 0.01, n),
        "513180.SH": np.linspace(0.7, 0.4, n) + rng.normal(0, 0.004, n),
        "518880.SH": np.linspace(5.0, 7.2, n) + rng.normal(0, 0.02, n),
        "511260.SH": np.linspace(128.0, 136.0, n) + rng.normal(0, 0.12, n),
        "511880.SH": np.linspace(100.0, 101.2, n),
    }
    rows: list[dict[str, object]] = []
    for code, arr in series_map.items():
        for dt, px in zip(dates, arr, strict=True):
            c = float(max(px, 0.05))
            rows.append(
                {
                    "trade_date": dt,
                    "security_code": code,
                    "open": c,
                    "high": c * 1.005,
                    "low": c * 0.995,
                    "close": c,
                    "amount": 1e8,
                }
            )
    return pd.DataFrame(rows)


def test_strategy_card_and_profiles_valid() -> None:
    card = load_card(STRATEGY_DIR / "strategy.yaml")
    assert card.strategy_id == "etf_all_weather_trend"
    assert card.family == "allocation"
    for prof_id in ("aw_trend_6etf_v41", "fixture_v1"):
        prof = load_profile(
            STRATEGY_DIR / "profiles" / f"{prof_id}.yaml",
            strategy_id="etf_all_weather_trend",
            strategy_version="v1",
            profile_id=prof_id,
        )
        assert prof.strategy_id == "etf_all_weather_trend"
        assert prof.raw["signal"]["implementation"] == "all_weather_trend_v41"


def test_all_weather_trend_gates_downtrends_caps_bond_and_parks_cash() -> None:
    mod = _load_strategy_module()
    dates = pd.bdate_range("2024-10-01", periods=170)
    prices = _build_synthetic_prices(dates)
    universe = _build_universe()
    prof = yaml.safe_load(
        (STRATEGY_DIR / "profiles/aw_trend_6etf_v41.yaml").read_text(encoding="utf-8")
    )

    req = _make_mock_request(prices, universe, prof["signal"])
    res = mod.generate_intent(req)

    assert res.status == "READY"
    weights = dict(zip(res.intents["security_code"], res.intents["target_weight"], strict=True))
    assert "513100.SH" not in weights
    assert "513180.SH" not in weights
    assert weights["510880.SH"] > 0.0
    assert 0.0 < weights["511260.SH"] <= 0.25 + 1e-9
    assert weights["159915.SZ"] > 0.0
    assert weights["518880.SH"] > 0.0
    assert weights["511880.SH"] > 0.0
    assert abs(sum(weights.values()) - 1.0) < 1e-6


def test_rebalance_buffer_suppresses_tiny_midmonth_churn() -> None:
    mod = _load_strategy_module()
    dates = pd.bdate_range("2024-10-01", periods=170)
    prices = _build_synthetic_prices(dates)
    universe = _build_universe()
    prof = yaml.safe_load(
        (STRATEGY_DIR / "profiles/aw_trend_6etf_v41.yaml").read_text(encoding="utf-8")
    )

    res0 = mod.generate_intent(_make_mock_request(prices, universe, prof["signal"]))
    assert res0.status == "READY"
    positions = {
        row["security_code"]: SimpleNamespace(market_value=float(row["target_weight"]) * 200000.0)
        for _, row in res0.intents.iterrows()
    }
    p_state = SimpleNamespace(nav=200000.0, positions=positions)

    res1 = mod.generate_intent(
        _make_mock_request(prices, universe, prof["signal"], portfolio_state=p_state)
    )
    assert res1.status == "NO_REBALANCE"
    assert "WITHIN_REBALANCE_BUFFER" in res1.reason_codes


def test_fail_closed_on_insufficient_history() -> None:
    mod = _load_strategy_module()
    dates = pd.bdate_range("2025-06-01", periods=10)
    prices = _build_synthetic_prices(dates)
    universe = _build_universe()
    prof = yaml.safe_load(
        (STRATEGY_DIR / "profiles/aw_trend_6etf_v41.yaml").read_text(encoding="utf-8")
    )

    res = mod.generate_intent(_make_mock_request(prices, universe, prof["signal"]))
    assert res.status == "NO_REBALANCE"
    assert "INSUFFICIENT_ASSET_HISTORY" in res.reason_codes
