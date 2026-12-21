"""Unit, PIT invariance, and DATA_BLOCKED tests for Round 8 orthogonal ETF bundles."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.cards import load_card
from etf_strategy_admission.data.bundle import write_bundle_manifest
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.models import DecisionContext
from etf_strategy_admission.profiles import load_profile
from etf_strategy_admission.registry import discover_strategy_registry
from etf_strategy_admission.runner_support import fixture_registry
from etf_strategy_admission.runtime_spec import build_runtime_spec
from etf_strategy_admission.strategy_api import StrategyRequest
from etf_strategy_admission.taxonomy import classify_card

REPO_ROOT = Path(__file__).resolve().parents[2]

ROUND8_STRATEGIES = [
    ("etf_macro_curve_fx_erp", "macro_curve_fx_erp_monthly_v1", "diversifier"),
    ("etf_option_vrp_skew_hrp", "option_vrp_skew_hrp_monthly_v1", "diversifier"),
]

TEST_CODES = [
    "510300.SH",
    "510500.SH",
    "159915.SZ",
    "510880.SH",
    "159920.SZ",
    "513100.SH",
    "513500.SH",
    "513030.SH",
    "518880.SH",
    "510170.SH",
    "511010.SH",
]


def _build_synthetic_bundle(
    root: Path,
    *,
    dates: pd.DatetimeIndex,
    include_macro: bool = True,
    include_val: bool = True,
    include_option: bool = True,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(20261218)
    inst_rows = []
    for i, code in enumerate(TEST_CODES):
        sleeve = (
            "defensive"
            if code.startswith("511")
            else (
                "commodity"
                if code.startswith(("518", "51017"))
                else ("diversifier" if code.startswith(("513", "159920")) else "broad_style")
            )
        )
        inst_rows.append(
            {
                "security_code": code,
                "listing_date": "2015-01-01",
                "delisting_date": pd.NaT,
                "asset_type": "etf",
                "sleeve": sleeve,
                "tracking_index_id": f"IDX_{i}",
                "clone_group_id": f"CG_{code}",
                "settlement_cycle": "T+0" if code.startswith(("511", "518", "513")) else "T+1",
                "cross_border": code.startswith(("513", "159920")),
                "cash_equivalent": False,
                "product_type": "bond" if code.startswith("511") else "domestic_equity",
                "effective_from": pd.Timestamp("2015-01-01"),
                "effective_to": pd.Timestamp("2099-12-31"),
            }
        )
    pd.DataFrame(inst_rows).to_parquet(root / "instrument_master.parquet", index=False)

    mkt_rows = []
    for idx, code in enumerate(TEST_CODES):
        drift, vol = (0.00012, 0.0011) if code.startswith("511") else (0.0005, 0.011)
        rets = drift + rng.normal(0.0, vol, size=len(dates))
        closes = 10.0 * np.cumprod(1.0 + rets)
        for j, dt in enumerate(dates):
            c = float(max(0.5, closes[j]))
            o = float(max(0.5, closes[j - 1])) if j > 0 else c
            mkt_rows.append(
                {
                    "trade_date": dt,
                    "security_code": code,
                    "open": o,
                    "high": max(o, c) * 1.005,
                    "low": min(o, c) * 0.995,
                    "close": c,
                    "volume": 1_000_000.0,
                    "amount": 100_000_000.0,
                    "adj_factor": 1.0,
                    "paused": False,
                    "known_at": pd.Timestamp(f"{dt.date().isoformat()} 16:00:00+08:00"),
                }
            )
    pd.DataFrame(mkt_rows).to_parquet(root / "etf_market_daily.parquet", index=False)

    if include_macro:
        macro_rows = []
        for j, dt in enumerate(dates):
            cn10 = 2.4 + 0.2 * np.sin(j / 25.0)
            cn2 = 1.8 + 0.1 * np.cos(j / 25.0)
            us10 = 4.1 + 0.15 * np.sin(j / 30.0)
            macro_rows.append(
                {
                    "trade_date": dt,
                    "cn_10y": float(cn10),
                    "cn_2y": float(cn2),
                    "cn_10y_2y_spread": float(cn10 - cn2),
                    "us_10y": float(us10),
                    "usd_cnh": float(7.15 + 0.08 * np.sin(j / 20.0)),
                    "shibor_3m": float(2.1 - 0.001 * j),
                    "known_at": pd.Timestamp(f"{dt.date().isoformat()} 22:00:00+08:00"),
                }
            )
        pd.DataFrame(macro_rows).to_parquet(root / "macro_bond_yield.parquet", index=False)

    if include_val:
        val_rows = [
            {
                "trade_date": dt,
                "pe_ttm": float(12.0 + 1.5 * np.sin(j / 30.0)),
                "pb": 1.35,
                "known_at": pd.Timestamp(f"{dt.date().isoformat()} 20:00:00+08:00"),
            }
            for j, dt in enumerate(dates)
        ]
        pd.DataFrame(val_rows).to_parquet(root / "index_valuation.parquet", index=False)

    if include_option:
        opt_rows = []
        for j, dt in enumerate(dates):
            if j % 5 == 0 or j == len(dates) - 1:
                opt_rows.append(
                    {
                        "trade_date": dt,
                        "underlying_code": "510300.SH",
                        "atm_iv": float(0.20 + 0.04 * np.sin(j / 15.0)),
                        "skew_25d": float(0.02 + 0.015 * np.cos(j / 15.0)),
                        "pcr_oi": float(0.85 + 0.10 * np.sin(j / 20.0)),
                        "known_at": pd.Timestamp(f"{dt.date().isoformat()} 16:30:00+08:00"),
                    }
                )
        pd.DataFrame(opt_rows).to_parquet(root / "etf_option_iv_surface.parquet", index=False)

    write_bundle_manifest(root, bundle_id="synthetic_round8", price_basis="raw_with_adj_factor")
    return root


def _make_request(
    bundle_dir: Path,
    *,
    strategy_id: str,
    profile_id: str,
    decision_ts: pd.Timestamp,
) -> tuple[Any, StrategyRequest]:
    registry = fixture_registry(REPO_ROOT)
    entry = registry.resolve(strategy_id, "v1")
    card = load_card(entry.card_path)
    p_path = entry.profile_path(profile_id)
    assert p_path is not None and p_path.exists()
    profile = load_profile(
        p_path, strategy_id=strategy_id, strategy_version="v1", profile_id=profile_id
    )
    runtime = build_runtime_spec(
        card,
        allocation=1.0,
        profile_id=profile_id,
        mode="backtest",
        profile=profile,
        strategy_entrypoint=entry.strategy_entrypoint,
    )

    inst = pd.read_parquet(bundle_dir / "instrument_master.parquet")
    mkt = pd.read_parquet(bundle_dir / "etf_market_daily.parquet")
    mkt = mkt.loc[pd.to_datetime(mkt["trade_date"]) <= decision_ts].copy()

    known_cutoff = pd.Timestamp(f"{decision_ts.date().isoformat()} 16:00:00+08:00")
    cutoff_utc = known_cutoff.tz_convert("UTC")
    opt_frames: dict[str, pd.DataFrame] = {}
    for ds_name in ("macro_bond_yield", "index_valuation", "etf_option_iv_surface"):
        p = bundle_dir / f"{ds_name}.parquet"
        if p.exists():
            df = pd.read_parquet(p)
            df = df.loc[pd.to_datetime(df["trade_date"]) <= decision_ts].copy()
            if "known_at" in df.columns:
                df = df.loc[pd.to_datetime(df["known_at"], utc=True) <= cutoff_utc].copy()
            opt_frames[ds_name] = df
    decision_dt = datetime(
        decision_ts.year, decision_ts.month, decision_ts.day, 15, 0, tzinfo=timezone.utc
    )
    view = StrategyDataView(
        _price_frame=mkt,
        _instrument_frame=inst,
        as_of=decision_ts,
        known_cutoff=known_cutoff,
        _dataset_frames=opt_frames,
    )
    ctx = DecisionContext(
        run_id=f"test_{strategy_id}",
        as_of_date=decision_ts.date(),
        known_cutoff=decision_dt,
        decision_at=decision_dt,
        effective_from=decision_dt,
        mode="backtest",
        data_snapshot_id="test_snap_r8",
    )
    return entry.strategy, StrategyRequest(context=ctx, runtime=runtime, data=view)


@pytest.mark.parametrize("strategy_id,profile_id,expected_role", ROUND8_STRATEGIES)
def test_round8_strategies_discovered_and_classified(
    strategy_id: str, profile_id: str, expected_role: str
) -> None:
    registry = discover_strategy_registry(REPO_ROOT, pd.DataFrame())
    entry = registry.resolve(strategy_id, "v1")
    assert entry.profile_path(profile_id) is not None
    assert entry.profile_path("fixture_v1") is not None
    card = load_card(entry.card_path)
    assert card.strategy_id == strategy_id
    tax = classify_card(card.raw)
    assert tax.profile_id == expected_role


@pytest.mark.parametrize("strategy_id,profile_id,_role", ROUND8_STRATEGIES)
def test_round8_strategies_ready_bounds_and_pit_invariance(
    tmp_path: Path, strategy_id: str, profile_id: str, _role: str
) -> None:
    dates_full = pd.bdate_range("2024-01-02", periods=220)
    decision_ts = dates_full[170]

    b_full = _build_synthetic_bundle(tmp_path / "full", dates=dates_full)
    b_trunc = tmp_path / "trunc"
    b_trunc.mkdir(parents=True, exist_ok=True)
    for pq in b_full.glob("*.parquet"):
        df = pd.read_parquet(pq)
        if "trade_date" in df.columns:
            df = df.loc[pd.to_datetime(df["trade_date"]) <= decision_ts].copy()
        df.to_parquet(b_trunc / pq.name, index=False)
    write_bundle_manifest(
        b_trunc, bundle_id="synthetic_round8_trunc", price_basis="raw_with_adj_factor"
    )

    strat_f, req_f = _make_request(
        b_full, strategy_id=strategy_id, profile_id=profile_id, decision_ts=decision_ts
    )
    strat_t, req_t = _make_request(
        b_trunc, strategy_id=strategy_id, profile_id=profile_id, decision_ts=decision_ts
    )

    res_f = strat_f(req_f)
    res_t = strat_t(req_t)

    assert res_f.status == "READY"
    assert res_t.status == "READY"
    assert not res_f.intents.empty

    w_f = res_f.intents.set_index("security_code")["target_weight"].to_dict()
    w_t = res_t.intents.set_index("security_code")["target_weight"].to_dict()
    assert sum(w_f.values()) <= 1.0 + 1e-9
    assert all(0.0 <= v <= 0.55 + 1e-9 for v in w_f.values())
    assert set(w_f.keys()) == set(w_t.keys())
    for k in w_f:
        assert abs(w_f[k] - w_t[k]) < 1e-12


def test_round8_strategies_data_blocked_when_orthogonal_dataset_missing(tmp_path: Path) -> None:
    dates = pd.bdate_range("2024-01-02", periods=180)
    decision_ts = dates[-1]

    b_no_val = _build_synthetic_bundle(tmp_path / "no_val", dates=dates, include_val=False)
    strat_m, req_m = _make_request(
        b_no_val,
        strategy_id="etf_macro_curve_fx_erp",
        profile_id="macro_curve_fx_erp_monthly_v1",
        decision_ts=decision_ts,
    )
    res_m = strat_m(req_m)
    assert res_m.status == "DATA_BLOCKED"
    assert "INDEX_VALUATION_UNAVAILABLE" in res_m.reason_codes

    b_no_opt = _build_synthetic_bundle(tmp_path / "no_opt", dates=dates, include_option=False)
    strat_o, req_o = _make_request(
        b_no_opt,
        strategy_id="etf_option_vrp_skew_hrp",
        profile_id="option_vrp_skew_hrp_monthly_v1",
        decision_ts=decision_ts,
    )
    res_o = strat_o(req_o)
    assert res_o.status == "DATA_BLOCKED"
    assert "OPTION_IV_SURFACE_UNAVAILABLE" in res_o.reason_codes
