"""Unit and contract tests for etf_anchor_wide_grid (v1) strategy bundle."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import yaml

from etf_strategy_admission.cards import load_card
from etf_strategy_admission.profiles import load_profile
from etf_strategy_admission.strategy_api import StrategyRequest

REPO_ROOT = Path(__file__).resolve().parents[2]
STRATEGY_DIR = REPO_ROOT / "strategies/etf_anchor_wide_grid"


def _load_strategy_module():
    path = STRATEGY_DIR / "etf_anchor_wide_grid.py"
    spec = importlib.util.spec_from_file_location("etf_anchor_wide_grid", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_mock_request(
    prices_df: pd.DataFrame,
    universe_df: pd.DataFrame,
    signal_config: dict[str, object],
    portfolio_state: object | None = None,
    max_total_exposure: float = 1.0,
) -> StrategyRequest:
    data = SimpleNamespace(
        universe=lambda: universe_df.copy(),
        history=lambda codes, fields=None: prices_df[
            prices_df["security_code"].isin(codes)
        ].copy(),
    )
    runtime = SimpleNamespace(
        strategy_id="etf_anchor_wide_grid",
        strategy_version="v1",
        profile_id="div_lowvol_broker_combo_v1",
        runtime_spec_hash="test_hash",
        max_single_etf_weight=1.0,
        signal_config=signal_config,
        risk_budget={"max_total_exposure": max_total_exposure},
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
                "security_code": "512890.SH",
                "sleeve": "core_equity",
                "tracking_index_id": "H30269.CSI",
                "clone_group_id": "CSI_DIV_LOWVOL",
            },
            {
                "security_code": "510880.SH",
                "sleeve": "broad_style",
                "tracking_index_id": "SSE_DIVIDEND",
                "clone_group_id": "SSE_DIVIDEND",
            },
            {
                "security_code": "512880.SH",
                "sleeve": "sector_theme",
                "tracking_index_id": "CSI_ALL_SECURITIES",
                "clone_group_id": "CSI_ALL_SECURITIES",
            },
            {
                "security_code": "511880.SH",
                "sleeve": "defensive",
                "tracking_index_id": "MONEY_MARKET",
                "clone_group_id": "MONEY_MARKET",
            },
            {
                "security_code": "511010.SH",
                "sleeve": "defensive",
                "tracking_index_id": "TREASURY_5Y",
                "clone_group_id": "TREASURY_5Y",
            },
        ]
    )


def _build_synthetic_prices(dates: pd.DatetimeIndex) -> pd.DataFrame:
    n = len(dates)
    t = np.arange(n, dtype=float)
    series_map = {
        "512890.SH": 1.0 + 0.0005 * t + 0.08 * np.sin(t / 25.0),
        "510880.SH": 2.5 + 0.0004 * t + 0.12 * np.cos(t / 35.0),
        "512880.SH": 1.0 + 0.18 * np.sin(t / 18.0),
        "511880.SH": 100.0 * (1.00009 ** t),
        "511010.SH": 100.0 * (1.00012 ** t),
    }
    rows: list[dict[str, object]] = []
    for code, closes in series_map.items():
        for dt, cl in zip(dates, closes):
            rows.append(
                {
                    "trade_date": dt,
                    "security_code": code,
                    "open": float(cl),
                    "close": float(cl),
                }
            )
    return pd.DataFrame(rows)


def test_card_and_profiles_load_cleanly() -> None:
    card = load_card(STRATEGY_DIR / "strategy.yaml")
    assert card.strategy_id == "etf_anchor_wide_grid"
    assert card.version == "v1"
    assert card.family == "allocation"
    assert card.status == "registered"

    for pname in (
        "div_lowvol_broker_combo_v1",
        "div_lowvol_512890_ema120_v1",
        "div_510880_ema250_v1",
        "fixture_v1",
    ):
        prof = load_profile(
            STRATEGY_DIR / "profiles" / f"{pname}.yaml",
            strategy_id="etf_anchor_wide_grid",
            strategy_version="v1",
            profile_id=pname,
        )
        assert prof.strategy_id == "etf_anchor_wide_grid"
        assert prof.profile_id == pname


def test_ema_z_grid_direction_and_guardrails() -> None:
    mod = _load_strategy_module()
    idx = pd.bdate_range("2024-01-02", periods=160)
    flat = pd.Series(1.0 + 0.02 * np.sin(np.arange(160) / 5.0), index=idx)

    # Strong spike above EMA -> positive Z -> weight drops towards w_min
    spike_up = flat.copy()
    spike_up.iloc[-1] = 1.40
    w_up, z_up, _ = mod.compute_ema_z_grid_weight(
        spike_up, span=120, w_base=0.60, slope=0.18, w_min=0.10, w_max=0.95
    )
    assert z_up > 2.0
    assert 0.10 <= w_up < 0.25

    # Strong dip below EMA -> negative Z -> weight rises towards w_max
    dip_dn = flat.copy()
    dip_dn.iloc[-1] = 0.60
    w_dn, z_dn, _ = mod.compute_ema_z_grid_weight(
        dip_dn, span=120, w_base=0.60, slope=0.18, w_min=0.10, w_max=0.95
    )
    assert z_dn < -2.0
    assert 0.85 < w_dn <= 0.95


def test_wide_step_grid_symmetric_non_martingale() -> None:
    mod = _load_strategy_module()
    idx = pd.bdate_range("2024-01-02", periods=15)
    # Warmup=2 -> anchor=1.0, init_wt=0.50
    # Bar 3: 1.09 (+9% >= 8%) -> sell 0.15 => w=0.35, anchor=1.09
    # Bar 4: 1.19 (+9.17% >= 8%) -> sell 0.15 => w=0.20 (floor), anchor=1.19
    # Bar 5: 1.35 (+13.4%) -> already at w_min=0.20, no further sell
    # Bar 6: 1.08 (-9.24% vs 1.19) -> buy 0.15 => w=0.35, anchor=1.08
    vals = [1.0, 1.0, 1.0, 1.09, 1.19, 1.35, 1.08] + [1.08] * 8
    s = pd.Series(vals, index=idx)
    w, anchor, triggers = mod.compute_wide_step_grid_weight(
        s, step_pct=0.08, init_wt=0.50, slice_wt=0.15, w_min=0.20, w_max=0.95, warmup=2
    )
    assert triggers == 3
    assert np.isclose(w, 0.35, atol=1e-9)
    assert np.isclose(anchor, 1.08, atol=1e-9)


def test_combo_profile_generates_ready_intent_with_cash_park() -> None:
    mod = _load_strategy_module()
    prof_raw = yaml.safe_load(
        (STRATEGY_DIR / "profiles/div_lowvol_broker_combo_v1.yaml").read_text(encoding="utf-8")
    )
    dates = pd.bdate_range("2024-01-02", periods=180)
    prices = _build_synthetic_prices(dates)
    universe = _build_universe()
    req = _make_mock_request(prices, universe, prof_raw["signal"])
    res = mod.generate_intent(req)

    assert res.status == "READY"
    weights = dict(zip(res.intents["security_code"], res.intents["target_weight"]))
    assert set(weights) == {"512890.SH", "512880.SH", "511880.SH"}
    assert np.isclose(sum(weights.values()), 1.0, atol=1e-9)
    # Sleeve guardrails respected: 512890 in [0.07, 0.665], 512880 in [0.06, 0.285]
    assert 0.07 - 1e-9 <= weights["512890.SH"] <= 0.70 * 0.95 + 1e-9
    assert 0.06 - 1e-9 <= weights["512880.SH"] <= 0.30 * 0.95 + 1e-9
    assert weights["511880.SH"] >= 0.0


def test_deadband_suppresses_tiny_drift() -> None:
    mod = _load_strategy_module()
    prof_raw = yaml.safe_load(
        (STRATEGY_DIR / "profiles/div_lowvol_broker_combo_v1.yaml").read_text(encoding="utf-8")
    )
    dates = pd.bdate_range("2024-01-02", periods=180)
    prices = _build_synthetic_prices(dates)
    universe = _build_universe()

    # First run without portfolio_state to get exact target weights
    res0 = mod.generate_intent(_make_mock_request(prices, universe, prof_raw["signal"]))
    weights = dict(zip(res0.intents["security_code"], res0.intents["target_weight"]))

    # Portfolio within 1% of target (< 10% deadband) -> NO_REBALANCE
    p_state_near = SimpleNamespace(
        nav=100_000.0,
        positions={
            "512890.SH": SimpleNamespace(market_value=(weights["512890.SH"] + 0.01) * 100_000.0),
            "512880.SH": SimpleNamespace(market_value=(weights["512880.SH"] - 0.01) * 100_000.0),
            "511880.SH": SimpleNamespace(market_value=weights["511880.SH"] * 100_000.0),
        },
    )
    res_near = mod.generate_intent(
        _make_mock_request(prices, universe, prof_raw["signal"], portfolio_state=p_state_near)
    )
    assert res_near.status == "NO_REBALANCE"
    assert "WITHIN_REBALANCE_BUFFER" in res_near.reason_codes

    # Portfolio drifted by 15% (>= 10% deadband) -> READY
    p_state_far = SimpleNamespace(
        nav=100_000.0,
        positions={
            "512890.SH": SimpleNamespace(
                market_value=max(0.0, weights["512890.SH"] - 0.15) * 100_000.0
            ),
            "512880.SH": SimpleNamespace(market_value=weights["512880.SH"] * 100_000.0),
            "511880.SH": SimpleNamespace(market_value=(weights["511880.SH"] + 0.15) * 100_000.0),
        },
    )
    res_far = mod.generate_intent(
        _make_mock_request(prices, universe, prof_raw["signal"], portfolio_state=p_state_far)
    )
    assert res_far.status == "READY"


def test_strict_causality_and_edge_cases() -> None:
    mod = _load_strategy_module()
    prof_raw = yaml.safe_load(
        (STRATEGY_DIR / "profiles/div_lowvol_broker_combo_v1.yaml").read_text(encoding="utf-8")
    )
    dates_short = pd.bdate_range("2024-01-02", periods=160)
    prices_short = _build_synthetic_prices(dates_short)
    universe = _build_universe()

    # Deterministic repeatability on identical history
    r1 = mod.generate_intent(_make_mock_request(prices_short, universe, prof_raw["signal"]))
    r2 = mod.generate_intent(_make_mock_request(prices_short, universe, prof_raw["signal"]))
    pd.testing.assert_frame_equal(r1.intents, r2.intents)

    # Empty universe -> NO_REBALANCE
    r_empty = mod.generate_intent(
        _make_mock_request(prices_short, pd.DataFrame(), prof_raw["signal"])
    )
    assert r_empty.status == "NO_REBALANCE"
    assert "EMPTY_UNIVERSE" in r_empty.reason_codes

    # Insufficient history -> NO_REBALANCE
    r_short = mod.generate_intent(
        _make_mock_request(
            _build_synthetic_prices(pd.bdate_range("2024-01-02", periods=10)),
            universe,
            prof_raw["signal"],
        )
    )
    assert r_short.status == "NO_REBALANCE"
    assert "INSUFFICIENT_ASSET_HISTORY" in r_short.reason_codes

    # Unlisted sleeve gracefully parked in cash when renormalize_missing_sleeves=False
    uni_no_div = universe[universe["security_code"] != "512890.SH"].copy()
    r_partial = mod.generate_intent(
        _make_mock_request(prices_short, uni_no_div, prof_raw["signal"])
    )
    assert r_partial.status == "READY"
    w_part = dict(
        zip(r_partial.intents["security_code"], r_partial.intents["target_weight"])
    )
    assert "512890.SH" not in w_part
    assert "512880.SH" in w_part and "511880.SH" in w_part
    assert np.isclose(sum(w_part.values()), 1.0, atol=1e-9)

    # Unsupported rule raises ValueError
    bad_cfg = {
        "asset_configs": {"512890.SH": {"rule": "unknown_grid_rule", "sleeve_budget": 1.0}}
    }
    with pytest.raises(ValueError, match="Unsupported grid rule"):
        mod.generate_intent(_make_mock_request(prices_short, universe, bad_cfg))
