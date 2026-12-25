from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from etf_strategy_admission.cards import load_card
from etf_strategy_admission.models import DecisionContext
from etf_strategy_admission.profiles import load_profile
from etf_strategy_admission.runner_support import fixture_registry
from etf_strategy_admission.runtime_spec import build_runtime_spec
from etf_strategy_admission.strategy_api import StrategyRequest
from strategies.etf_ashare_bab_erp_quality.etf_ashare_bab_erp_quality import (
    DEFAULT_EQUITY_CODES,
    generate_intent,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
STRATEGY_DIR = REPO_ROOT / "strategies" / "etf_ashare_bab_erp_quality"

FORBIDDEN_NON_ASHARE_CODES = {
    "513100.SH",  # Nasdaq-100
    "513500.SH",  # S&P 500
    "518880.SH",  # Gold
    "159985.SZ",  # Soybean Meal
    "159980.SZ",  # Non-Ferrous
    "159981.SZ",  # Energy/Chem
    "513030.SH",  # Germany DAX
    "513520.SH",  # Nikkei
    "513180.SH",  # Hang Seng Tech
}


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


def _make_context(as_of_date: pd.Timestamp, run_id: str) -> DecisionContext:
    d = as_of_date.date()
    return DecisionContext(
        run_id=run_id,
        as_of_date=d,
        known_cutoff=datetime(d.year, d.month, d.day, 15, 0),
        decision_at=datetime(d.year, d.month, d.day, 15, 30),
        effective_from=datetime(d.year, d.month, d.day, 9, 30),
        mode="admission",
        data_snapshot_id="unit_test",
    )


def _build_request(
    *,
    n_days: int = 220,
    pe_ttm: float = 12.0,
    cn_10y: float = 2.0,
    bond_uptrend: bool = True,
    include_today_macro_shock: bool = False,
) -> StrategyRequest:
    dates = pd.bdate_range("2023-01-03", periods=n_days)
    rng = np.random.default_rng(42)

    mkt_ret = rng.normal(0.0002, 0.011, size=n_days)
    mkt_px = 4.0 * np.cumprod(1.0 + mkt_ret)

    # 510880.SH and 510230.SH: low beta + positive drift (BAB + Sharpe quality leaders)
    # 159915.SZ and 510500.SH: high beta + noisy negative drift
    series_map: dict[str, np.ndarray] = {
        "510300.SH": mkt_px,
        "510050.SH": 3.0 * np.cumprod(1.0 + 0.85 * mkt_ret + rng.normal(0.0001, 0.003, n_days)),
        "510500.SH": 5.0 * np.cumprod(1.0 + 1.35 * mkt_ret + rng.normal(-0.0002, 0.008, n_days)),
        "159915.SZ": 2.5 * np.cumprod(1.0 + 1.55 * mkt_ret + rng.normal(-0.0003, 0.010, n_days)),
        "159901.SZ": 3.5 * np.cumprod(1.0 + 1.20 * mkt_ret + rng.normal(-0.0001, 0.006, n_days)),
        "510880.SH": 3.0 * np.cumprod(1.0 + 0.40 * mkt_ret + rng.normal(0.0007, 0.003, n_days)),
        "510230.SH": 1.2 * np.cumprod(1.0 + 0.45 * mkt_ret + rng.normal(0.0006, 0.003, n_days)),
        "159928.SZ": 1.0 * np.cumprod(1.0 + 0.75 * mkt_ret + rng.normal(0.0000, 0.005, n_days)),
        "512010.SH": 0.6 * np.cumprod(1.0 + 0.90 * mkt_ret + rng.normal(-0.0001, 0.007, n_days)),
        "159930.SZ": 1.5 * np.cumprod(1.0 + 0.60 * mkt_ret + rng.normal(0.0002, 0.005, n_days)),
    }

    if bond_uptrend:
        bond_px = 100.0 * np.cumprod(1.0 + np.full(n_days, 0.00025))
    else:
        bond_px = 100.0 * np.cumprod(1.0 + np.full(n_days, -0.0004))
    cash_px = 100.0 * np.cumprod(1.0 + np.full(n_days, 0.00006))

    series_map["511010.SH"] = bond_px
    series_map["511880.SH"] = cash_px

    universe_rows = []
    price_rows = []
    for code, px in series_map.items():
        sleeve = "defensive" if code in {"511010.SH", "511880.SH"} else "broad_style"
        universe_rows.append(
            {
                "security_code": code,
                "sleeve": sleeve,
                "tracking_index_id": f"IDX_{code[:6]}",
                "clone_group_id": f"CG_{code[:6]}",
                "is_tradable": True,
                "adv_20d_cny": 2.0e8,
            }
        )
        for d, c in zip(dates, px, strict=True):
            price_rows.append(
                {
                    "trade_date": d,
                    "security_code": code,
                    "open": float(c),
                    "high": float(c * 1.005),
                    "low": float(c * 0.995),
                    "close": float(c),
                    "adj_factor": 1.0,
                    "amount": 2.0e8,
                    "is_suspended": False,
                }
            )

    universe_df = pd.DataFrame(universe_rows)
    prices_df = pd.DataFrame(price_rows)

    as_of_ts = dates[-1]
    val_rows = []
    bond_rows = []
    for d in dates:
        p = pe_ttm
        y = cn_10y
        if include_today_macro_shock and d == as_of_ts:
            # Extreme same-day macro shock MUST be ignored under strict T-1 PIT lag
            p = 50.0
            y = 10.0
        val_rows.append({"trade_date": d, "index_code": "000300.SH", "pe_ttm": p})
        bond_rows.append({"trade_date": d, "cn_10y": y})

    val_df = pd.DataFrame(val_rows)
    bond_df = pd.DataFrame(bond_rows)

    card = load_card(STRATEGY_DIR / "strategy.yaml")
    profile = load_profile(
        STRATEGY_DIR / "profiles" / "ashare_bab_erp_k2_monthly_v1.yaml",
        strategy_id="etf_ashare_bab_erp_quality",
        strategy_version="v1",
        profile_id="ashare_bab_erp_k2_monthly_v1",
    )
    runtime = build_runtime_spec(
        card,
        allocation=1.0,
        profile=profile,
        profile_id=profile.profile_id,
        mode="admission",
    )

    return StrategyRequest(
        runtime=runtime,
        context=_make_context(as_of_ts, "test_ashare_bab_erp_quality"),
        data=_DummyDataView(
            universe_df,
            prices_df,
            datasets={"index_valuation": val_df, "macro_bond_yield": bond_df},
        ),  # type: ignore[arg-type]
    )


def _weights_dict(res: Any) -> dict[str, float]:
    return dict(zip(res.intents["security_code"], res.intents["target_weight"], strict=True))


def test_registered_in_fixture_registry_and_pure_ashare_universe() -> None:
    registry = fixture_registry(REPO_ROOT)
    registered = next(
        item for item in registry.list() if item.strategy_id == "etf_ashare_bab_erp_quality"
    )
    assert registered.strategy_id == "etf_ashare_bab_erp_quality"
    assert registered.version == "v1"

    profile = load_profile(
        STRATEGY_DIR / "profiles" / "ashare_bab_erp_k2_monthly_v1.yaml",
        strategy_id="etf_ashare_bab_erp_quality",
        strategy_version="v1",
        profile_id="ashare_bab_erp_k2_monthly_v1",
    )
    equity_codes = set(profile.raw["signal"]["equity_codes"])
    assert equity_codes == set(DEFAULT_EQUITY_CODES)
    assert equity_codes.isdisjoint(FORBIDDEN_NON_ASHARE_CODES)
    assert profile.raw["signal"]["bond_security_code"] == "511010.SH"
    assert profile.raw["signal"]["cash_security_code"] == "511880.SH"


def test_generate_intent_ready_deterministic_and_selects_low_beta_quality() -> None:
    req = _build_request(pe_ttm=11.0, cn_10y=2.0, bond_uptrend=True)
    res_1 = generate_intent(req)
    res_2 = generate_intent(req)

    assert res_1.status == "READY"
    assert res_2.status == "READY"
    w1 = _weights_dict(res_1)
    w2 = _weights_dict(res_2)
    assert w1 == w2
    assert abs(sum(w1.values()) - 1.0) < 1e-6
    assert set(w1).isdisjoint(FORBIDDEN_NON_ASHARE_CODES)

    equity_held = {k: v for k, v in w1.items() if k not in {"511010.SH", "511880.SH"}}
    assert len(equity_held) == 2
    assert "510880.SH" in equity_held
    assert "510230.SH" in equity_held
    assert "511010.SH" in w1
    assert "511880.SH" not in w1


def test_erp_valuation_modulation_reduces_equity_in_bubble() -> None:
    cheap = _build_request(pe_ttm=10.0, cn_10y=2.0, bond_uptrend=True)
    expensive = _build_request(pe_ttm=25.0, cn_10y=3.5, bond_uptrend=True)

    w_cheap = _weights_dict(generate_intent(cheap))
    w_expensive = _weights_dict(generate_intent(expensive))

    eq_cheap = sum(v for k, v in w_cheap.items() if k not in {"511010.SH", "511880.SH"})
    eq_expensive = sum(v for k, v in w_expensive.items() if k not in {"511010.SH", "511880.SH"})

    assert eq_cheap > eq_expensive
    assert eq_expensive <= 0.35


def test_strict_pit_t_minus_1_lag_ignores_same_day_macro() -> None:
    clean = _build_request(
        pe_ttm=11.0, cn_10y=2.0, bond_uptrend=True, include_today_macro_shock=False
    )
    shocked = _build_request(
        pe_ttm=11.0, cn_10y=2.0, bond_uptrend=True, include_today_macro_shock=True
    )

    assert _weights_dict(generate_intent(clean)) == _weights_dict(generate_intent(shocked))


def test_defensive_switch_to_mmf_when_cgb_downtrend() -> None:
    bond_down = _build_request(pe_ttm=15.0, cn_10y=2.5, bond_uptrend=False)
    res = generate_intent(bond_down)
    assert res.status == "READY"

    weights = _weights_dict(res)
    assert "511880.SH" in weights
    assert "511010.SH" not in weights
    assert weights["511880.SH"] > 0.0


def test_fixture_v1_profile_runs_on_short_window() -> None:
    base = _build_request(n_days=35, pe_ttm=12.0, cn_10y=2.0, bond_uptrend=True)
    card = load_card(STRATEGY_DIR / "strategy.yaml")
    profile = load_profile(
        STRATEGY_DIR / "profiles" / "fixture_v1.yaml",
        strategy_id="etf_ashare_bab_erp_quality",
        strategy_version="v1",
        profile_id="fixture_v1",
    )
    runtime = build_runtime_spec(
        card,
        allocation=1.0,
        profile=profile,
        profile_id=profile.profile_id,
        mode="admission",
    )
    req = StrategyRequest(runtime=runtime, context=base.context, data=base.data)
    res = generate_intent(req)
    assert res.status == "READY"
    weights = _weights_dict(res)
    assert abs(sum(weights.values()) - 1.0) < 1e-6
