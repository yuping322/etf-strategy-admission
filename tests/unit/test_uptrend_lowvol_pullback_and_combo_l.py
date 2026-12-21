"""Unit tests for etf_uptrend_lowvol_pullback/v1, monthly ERP alignment, and COMBO D policy."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from etf_strategy_admission.cards import load_card
from etf_strategy_admission.models import DecisionContext
from etf_strategy_admission.portfolio.aggregator import load_portfolio_policy
from etf_strategy_admission.registry import discover_strategy_registry
from etf_strategy_admission.runtime_spec import build_runtime_spec
from etf_strategy_admission.strategy_api import StrategyRequest

REPO_ROOT = Path(__file__).resolve().parents[2]


class _DummyDataView:
    def __init__(
        self,
        universe_df: pd.DataFrame,
        prices_df: pd.DataFrame,
        datasets: dict[str, pd.DataFrame] | None = None,
    ) -> None:
        self._universe = universe_df
        self._prices = prices_df
        self._datasets = datasets or {}

    def universe(self) -> pd.DataFrame:
        return self._universe.copy()

    def history(self, codes: list[str], fields: list[str] | None = None) -> pd.DataFrame:
        df = self._prices.loc[self._prices["security_code"].isin(codes)].copy()
        if fields is not None:
            keep = ["trade_date", "security_code", *fields]
            df = df[[c for c in keep if c in df.columns]]
        return df

    def dataset(self, name: str) -> pd.DataFrame:
        if name not in self._datasets:
            raise KeyError(name)
        return self._datasets[name].copy()


def _make_context(as_of: pd.Timestamp, run_id: str) -> DecisionContext:
    d = as_of.date()
    return DecisionContext(
        run_id=run_id,
        as_of_date=d,
        known_cutoff=datetime(d.year, d.month, d.day, 15, 0),
        decision_at=datetime(d.year, d.month, d.day, 15, 30),
        effective_from=datetime(d.year, d.month, d.day, 9, 30),
        mode="admission",
        data_snapshot_id="unit_test",
    )


def _make_synthetic_prices(
    dates: pd.DatetimeIndex,
    specs: dict[str, tuple[float, float, float]],
    *,
    last_5d_jump: dict[str, float] | None = None,
) -> pd.DataFrame:
    """Build deterministic price panel: specs[code] = (start, daily_drift, daily_vol)."""
    rng = np.random.default_rng(42)
    rows: list[dict[str, object]] = []
    for code, (p0, drift, vol) in specs.items():
        rets = drift + vol * rng.standard_normal(len(dates))
        if last_5d_jump and code in last_5d_jump:
            rets[-5:] = last_5d_jump[code] / 5.0
        px = p0 * np.cumprod(1.0 + rets)
        for dt, c in zip(dates, px, strict=True):
            rows.append({"trade_date": dt, "security_code": code, "close": float(c)})
    return pd.DataFrame(rows)


def _u_row(code: str, sleeve: str, idx: str, cg: str) -> dict[str, str]:
    return {
        "security_code": code,
        "sleeve": sleeve,
        "tracking_index_id": idx,
        "clone_group_id": cg,
    }


def test_uptrend_lowvol_pullback_filters_gates_and_parks_cgb() -> None:
    from strategies.etf_uptrend_lowvol_pullback.etf_uptrend_lowvol_pullback import (
        generate_intent,
    )

    card = load_card(REPO_ROOT / "strategies" / "etf_uptrend_lowvol_pullback" / "strategy.yaml")
    runtime = build_runtime_spec(card, allocation=1.0, profile_id="unit", mode="admission")
    dates = pd.bdate_range("2024-01-02", periods=160)
    universe = pd.DataFrame(
        [
            _u_row("510300.SH", "broad_style", "IDX_300", "CG_300"),
            _u_row("510500.SH", "broad_style", "IDX_500", "CG_500"),
            _u_row("510880.SH", "broad_style", "IDX_DIV", "CG_DIV"),
            _u_row("513100.SH", "diversifier", "IDX_NDX", "CG_NDX"),
            _u_row("518880.SH", "commodity", "IDX_AU", "CG_AU"),
            _u_row("512480.SH", "sector_theme", "IDX_SEMI", "CG_SEMI"),
            _u_row("511010.SH", "defensive", "IDX_CGB5", "CG_CGB5"),
        ]
    )
    prices = _make_synthetic_prices(
        dates,
        {
            "510300.SH": (4.0, 0.0008, 0.008),
            "510500.SH": (5.0, 0.0009, 0.010),
            "510880.SH": (3.0, 0.0007, 0.007),
            "513100.SH": (1.5, 0.0010, 0.009),
            "518880.SH": (5.5, 0.0008, 0.006),
            # Downtrend -> filtered out by close <= MA120
            "512480.SH": (2.0, -0.0020, 0.012),
            "511010.SH": (100.0, 0.00015, 0.001),
        },
        # 510500.SH spikes +8% in last 5 days -> filtered out by anti-chase gate
        last_5d_jump={"510500.SH": 0.08},
    )
    req = StrategyRequest(
        runtime=runtime,
        context=_make_context(dates[-1], "test_ulp"),
        data=_DummyDataView(universe, prices),  # type: ignore[arg-type]
    )
    res = generate_intent(req)
    assert res.status == "READY"
    df = res.intents
    assert not df.empty
    weights = dict(zip(df["security_code"], df["target_weight"], strict=True))
    assert "512480.SH" not in weights, "downtrend ETF must be filtered out"
    assert "510500.SH" not in weights, "overbought +8% 5d ETF must be filtered out"
    assert weights.get("511010.SH", 0.0) >= 0.25 - 1e-6, "bond floor must park in 511010.SH"
    assert abs(sum(weights.values()) - 1.0) < 1e-6


def test_uptrend_lowvol_pullback_all_downtrend_parks_100pct_cgb() -> None:
    from strategies.etf_uptrend_lowvol_pullback.etf_uptrend_lowvol_pullback import (
        generate_intent,
    )

    card = load_card(REPO_ROOT / "strategies" / "etf_uptrend_lowvol_pullback" / "strategy.yaml")
    runtime = build_runtime_spec(card, allocation=1.0, profile_id="unit", mode="admission")
    dates = pd.bdate_range("2024-01-02", periods=150)
    universe = pd.DataFrame(
        [
            _u_row("510300.SH", "broad_style", "IDX_300", "CG_300"),
            _u_row("511010.SH", "defensive", "IDX_CGB5", "CG_CGB5"),
        ]
    )
    prices = _make_synthetic_prices(
        dates,
        {
            "510300.SH": (4.0, -0.0025, 0.010),
            "511010.SH": (100.0, 0.00015, 0.001),
        },
    )
    req = StrategyRequest(
        runtime=runtime,
        context=_make_context(dates[-1], "test_ulp_bear"),
        data=_DummyDataView(universe, prices),  # type: ignore[arg-type]
    )
    res = generate_intent(req)
    assert res.status == "READY"
    df = res.intents
    weights = dict(zip(df["security_code"], df["target_weight"], strict=True))
    assert list(weights.keys()) == ["511010.SH"]
    assert abs(weights["511010.SH"] - 1.0) < 1e-6


def test_erp_risk_parity_handles_monthly_valuation_with_daily_bond_yield() -> None:
    from strategies.etf_erp_risk_parity.etf_erp_risk_parity import generate_intent

    card = load_card(REPO_ROOT / "strategies" / "etf_erp_risk_parity" / "strategy.yaml")
    runtime = build_runtime_spec(card, allocation=1.0, profile_id="unit", mode="admission")
    dates = pd.bdate_range("2024-01-02", periods=280)
    bond_df = pd.DataFrame(
        {
            "trade_date": dates,
            "cn_10y": np.linspace(2.5, 2.1, len(dates)),
        }
    )
    # Monthly index valuation (~20 business days apart)
    monthly_dates = dates[::20]
    val_df = pd.DataFrame(
        {
            "trade_date": monthly_dates,
            "index_code": "000300.SH",
            "pe_ttm": np.linspace(11.5, 13.0, len(monthly_dates)),
        }
    )
    universe = pd.DataFrame(
        [
            _u_row("510300.SH", "broad_style", "IDX_300", "CG_300"),
            _u_row("518880.SH", "commodity", "IDX_AU", "CG_AU"),
            _u_row("511010.SH", "defensive", "IDX_CGB5", "CG_CGB5"),
        ]
    )
    prices = _make_synthetic_prices(
        dates,
        {
            "510300.SH": (4.0, 0.0005, 0.010),
            "518880.SH": (5.0, 0.0004, 0.007),
            "511010.SH": (100.0, 0.00015, 0.002),
        },
    )
    req = StrategyRequest(
        runtime=runtime,
        context=_make_context(dates[-1], "test_erp_monthly"),
        data=_DummyDataView(
            universe,
            prices,
            datasets={"macro_bond_yield": bond_df, "index_valuation": val_df},
        ),  # type: ignore[arg-type]
    )
    res = generate_intent(req)
    assert res.status == "READY"
    assert not res.intents.empty
    total_w = float(res.intents["target_weight"].sum())
    assert 0.50 <= total_w <= 1.0 + 1e-6


def test_combo_d_policy_and_registry_wiring() -> None:
    policy_path = REPO_ROOT / "config" / "portfolio_policy_combo_l.yaml"
    policy = load_portfolio_policy(policy_path)
    assert policy.portfolio_id == "combo_l_all_weather_alpha_v1"
    assert policy.allocation_mode == "inv_vol"
    assert policy.vol_target_overlay is not None
    assert policy.vol_target_overlay.get("enabled") is True
    assert abs(sum(w.weight for w in policy.strategy_weights) - 1.0) < 1e-9

    master = pd.DataFrame(
        [
            _u_row("510300.SH", "broad_style", "IDX_300", "CG_300"),
            _u_row("511010.SH", "defensive", "IDX_CGB5", "CG_CGB5"),
        ]
    )
    registry = discover_strategy_registry(REPO_ROOT, master)
    registered_ids = {(item.strategy_id, item.version) for item in registry.list()}
    for sw in policy.strategy_weights:
        assert (sw.strategy_id, sw.version) in registered_ids


def test_zero_eq_defensive_parity_filters_downtrend_commodities() -> None:
    from strategies.etf_zero_eq_defensive_parity.etf_zero_eq_defensive_parity import (
        generate_intent,
    )

    card = load_card(REPO_ROOT / "strategies" / "etf_zero_eq_defensive_parity" / "strategy.yaml")
    runtime = build_runtime_spec(card, allocation=1.0, profile_id="unit", mode="admission")
    dates = pd.bdate_range("2024-01-02", periods=90)
    universe = pd.DataFrame(
        [
            _u_row("511010.SH", "defensive", "IDX_CGB5", "CG_CGB5"),
            _u_row("511260.SH", "defensive", "IDX_CGB10", "CG_CGB10"),
            _u_row("518880.SH", "commodity", "IDX_AU", "CG_AU"),
            _u_row("159985.SZ", "commodity", "IDX_SOY", "CG_SOY"),
            _u_row("159980.SZ", "commodity", "IDX_MET", "CG_MET"),
            # Equity ETF must be ignored completely
            _u_row("510300.SH", "broad_style", "IDX_300", "CG_300"),
        ]
    )
    prices = _make_synthetic_prices(
        dates,
        {
            "511010.SH": (100.0, 0.00015, 0.0012),
            "511260.SH": (100.0, 0.00020, 0.0020),
            "518880.SH": (5.5, 0.0008, 0.006),
            # Downtrend commodities -> must be excluded by close <= MA60
            "159985.SZ": (2.0, -0.0030, 0.010),
            "159980.SZ": (1.8, -0.0030, 0.011),
            "510300.SH": (4.0, 0.0020, 0.010),
        },
    )
    req = StrategyRequest(
        runtime=runtime,
        context=_make_context(dates[-1], "test_ze_dp"),
        data=_DummyDataView(universe, prices),  # type: ignore[arg-type]
    )
    res = generate_intent(req)
    assert res.status == "READY"
    df = res.intents
    weights = dict(zip(df["security_code"], df["target_weight"], strict=True))
    assert "510300.SH" not in weights, "equity ETF must never be selected"
    assert "159985.SZ" not in weights, "downtrend commodity must be excluded"
    assert "159980.SZ" not in weights, "downtrend commodity must be excluded"
    assert "511010.SH" in weights and "511260.SH" in weights
    assert all(w <= 0.45 + 1e-6 for w in weights.values())
    assert abs(sum(weights.values()) - 1.0) < 1e-6


def test_daily_paper_combo_d_config_loads_and_matches_profiles() -> None:
    from etf_strategy_admission.daily_paper import load_daily_config

    cfg = load_daily_config(REPO_ROOT / "config" / "daily_paper_combo_l.yaml")
    assert cfg.book_id == "combo_l_all_weather_alpha_paper_v1"
    assert len(cfg.strategies) == 5
    assert abs(sum(s.allocation for s in cfg.strategies) - 1.0) < 1e-9

    # Verify uptrend_lowvol_pullback profile risk_budget matches strategy.yaml (1.0, not 0.45)
    import yaml

    prof = yaml.safe_load(
        (
            REPO_ROOT
            / "strategies"
            / "etf_uptrend_lowvol_pullback"
            / "profiles"
            / "uptrend_lowvol_pullback_biweekly_v1.yaml"
        ).read_text(encoding="utf-8")
    )
    assert float(prof["risk_budget"]["max_single_etf_weight"]) == 1.0
    assert float(prof["signal"]["max_risky_single_weight"]) == 0.30


def test_zero_eq_defensive_parity_bond_bear_rotates_to_mmf() -> None:
    from strategies.etf_zero_eq_defensive_parity.etf_zero_eq_defensive_parity import (
        generate_intent,
    )

    card = load_card(REPO_ROOT / "strategies" / "etf_zero_eq_defensive_parity" / "strategy.yaml")
    runtime = build_runtime_spec(card, allocation=1.0, profile_id="unit", mode="admission")
    dates = pd.bdate_range("2024-01-02", periods=140)
    universe = pd.DataFrame(
        [
            _u_row("511010.SH", "defensive", "IDX_CGB5", "CG_CGB5"),
            _u_row("511260.SH", "defensive", "IDX_CGB10", "CG_CGB10"),
            _u_row("511880.SH", "defensive", "IDX_MMF", "CG_MMF"),
            _u_row("518880.SH", "commodity", "IDX_AU", "CG_AU"),
        ]
    )
    prices = _make_synthetic_prices(
        dates,
        {
            "511010.SH": (100.0, 0.0001, 0.0012),
            # 10Y CGB in bond bear market (< MA120) -> must rotate out into MMF 511880.SH
            "511260.SH": (100.0, -0.0015, 0.0025),
            "511880.SH": (100.0, 0.00005, 0.0002),
            "518880.SH": (5.5, 0.0006, 0.0060),
        },
    )
    req = StrategyRequest(
        runtime=runtime,
        context=_make_context(dates[-1], "test_ze_dp_bond_bear"),
        data=_DummyDataView(universe, prices),  # type: ignore[arg-type]
    )
    res = generate_intent(req)
    assert res.status == "READY"
    weights = dict(zip(res.intents["security_code"], res.intents["target_weight"], strict=True))
    assert "511260.SH" not in weights, "10Y CGB below MA120 must be gated out"
    assert weights.get("511880.SH", 0.0) > 0.20, "MMF must receive defensive rotation weight"
    assert 0.85 <= sum(weights.values()) <= 1.0 + 1e-6
