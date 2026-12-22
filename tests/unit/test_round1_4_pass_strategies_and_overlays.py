"""Unit and contract tests for Round 1-4 PASS candidate strategy bundles and v4 overlays."""

from __future__ import annotations

import importlib.util
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.cards import load_card
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.models import DecisionContext
from etf_strategy_admission.portfolio.overlays_v4 import (
    apply_crowding_cap_overlay,
    apply_qdii_premium_guard_filter,
    compute_capped_hrp_meta_weights,
    compute_pca_absorption_hysteresis_scale,
)
from etf_strategy_admission.profiles import load_profile
from etf_strategy_admission.runtime_spec import build_runtime_spec
from etf_strategy_admission.strategy_api import StrategyRequest

NEW_STRATEGIES = (
    ("etf_rate_curve_duration_v2", "rate_curve_duration_hyst_v1"),
    ("etf_sector_ir_ensemble_vt", "sector_ir_ensemble_vt12_v1"),
    ("etf_dividend_duration_dumbbell", "dividend_duration_dumbbell_v1"),
    ("etf_tsmom_ewma_multi_horizon", "tsmom_ewma_no_us_gold_v1"),
    ("etf_tsmom_ewma_multi_horizon", "tsmom_ewma_all_asset_cap20_v1"),
    ("etf_pure_commodity_futures_vt", "pure_comm_3etf_vt8_v1"),
    ("etf_pure_commodity_futures_vt", "pure_comm_3etf_vt8_usd_guard_v1"),
)


def _load_candidate_entrypoint(bundle_dir: Path, strategy_id: str):
    mod_path = bundle_dir / f"{strategy_id}.py"
    spec = importlib.util.spec_from_file_location(f"cand_{strategy_id}", mod_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.generate_intent


def _make_synthetic_view(n_days: int = 280) -> tuple[StrategyDataView, date]:
    dates = pd.bdate_range("2024-01-02", periods=n_days)
    rng = np.random.default_rng(42)
    codes = [
        ("510300.SH", "broad_style", "CSI300"),
        ("510880.SH", "broad_style", "DIV"),
        ("512890.SH", "broad_style", "DIV_LOWVOL"),
        ("515080.SH", "broad_style", "CSI_DIV"),
        ("512480.SH", "sector_theme", "SEMI"),
        ("512880.SH", "sector_theme", "SEC"),
        ("512010.SH", "sector_theme", "PHARMA"),
        ("159928.SZ", "sector_theme", "CONS"),
        ("159980.SZ", "commodity", "NONFERROUS"),
        ("159981.SZ", "commodity", "ENERGY"),
        ("159985.SZ", "commodity", "SOYMEAL"),
        ("511260.SH", "defensive", "CGB10Y"),
        ("511010.SH", "defensive", "CGB5Y"),
        ("511360.SH", "defensive", "SHORT_BOND"),
        ("511880.SH", "defensive", "MMF"),
    ]
    inst_rows = []
    px_rows = []
    for idx, (code, sleeve, tid) in enumerate(codes):
        inst_rows.append(
            {
                "security_code": code,
                "listing_date": "2015-01-01",
                "asset_type": "etf",
                "sleeve": sleeve,
                "tracking_index_id": tid,
                "clone_group_id": tid,
                "delisting_date": None,
                "cross_border": False,
                "currency": "CNY",
                "exchange": "SSE" if code.endswith(".SH") else "SZSE",
            }
        )
        drift = 0.0005 + (idx % 4) * 0.0002 if sleeve != "defensive" else 0.00015
        vol = 0.012 if sleeve != "defensive" else 0.0015
        rets = rng.normal(drift, vol, size=n_days)
        closes = 1.0 * np.cumprod(1.0 + rets)
        for dt, c in zip(dates, closes):
            px_rows.append(
                {
                    "trade_date": dt,
                    "security_code": code,
                    "open": float(c),
                    "close": float(c),
                    "amount": 50_000_000.0,
                }
            )

    macro_df = pd.DataFrame(
        {
            "trade_date": dates,
            "cn_10y": np.linspace(2.60, 2.10, n_days),
            "cn_2y": np.linspace(2.10, 1.50, n_days),
            "cn_10y_2y_spread": np.linspace(0.50, 0.60, n_days),
            "shibor_3m": np.linspace(2.30, 1.85, n_days),
            "us_10y": np.linspace(4.10, 4.45, n_days),
            "usd_cnh": np.linspace(7.10, 7.28, n_days),
        }
    )
    as_of_ts = pd.Timestamp(dates[-1])
    view = StrategyDataView(
        _price_frame=pd.DataFrame(px_rows),
        _instrument_frame=pd.DataFrame(inst_rows),
        as_of=as_of_ts,
        known_cutoff=as_of_ts + pd.Timedelta(hours=18),
        _dataset_frames={"macro_bond_yield": macro_df},
    )
    return view, as_of_ts.date()


@pytest.mark.parametrize("strategy_id,profile_id", NEW_STRATEGIES)
def test_new_pass_strategy_bundles_run_cleanly_and_sum_to_one(
    strategy_id: str,
    profile_id: str,
) -> None:
    root = Path(__file__).parents[2]
    bundle_dir = root / "strategies_candidates" / strategy_id
    card = load_card(bundle_dir / "strategy.yaml")
    prof_path = bundle_dir / "profiles" / f"{profile_id}.yaml"
    assert prof_path.is_file()
    assert (bundle_dir / "profiles" / "fixture_v1.yaml").is_file()

    profile = load_profile(
        prof_path,
        strategy_id=strategy_id,
        strategy_version="v1",
        profile_id=profile_id,
    )
    runtime = build_runtime_spec(
        card,
        allocation=1.0,
        profile=profile,
        profile_id=profile_id,
        mode="admission",
    )
    view, as_of = _make_synthetic_view(n_days=280)
    tz_sh = timezone(timedelta(hours=8))
    dec_at = datetime(as_of.year, as_of.month, as_of.day, 15, 0, tzinfo=tz_sh)
    ctx = DecisionContext(
        run_id="unit_test_run",
        as_of_date=as_of,
        known_cutoff=dec_at,
        decision_at=dec_at,
        effective_from=dec_at + timedelta(days=1),
        data_snapshot_id="unit_test_snap",
        mode="admission",
    )

    generate_intent = _load_candidate_entrypoint(bundle_dir, strategy_id)
    res = generate_intent(StrategyRequest(runtime=runtime, context=ctx, data=view))
    assert res.status == "READY"
    assert res.snapshot is not None
    w_sum = float(res.intents["target_weight"].sum()) + float(res.snapshot.cash_target_weight)
    assert abs(w_sum - 1.0) < 1e-6
    assert (res.intents["target_weight"] >= 0.0).all()


def test_pca_hysteresis_overlay_enters_and_exits_stress_deterministically() -> None:
    rng = np.random.default_rng(7)
    n_days = 360
    n_assets = 12
    dates = pd.bdate_range("2024-01-02", periods=n_days)
    data = rng.normal(0.0, 0.01, size=(n_days, n_assets))
    common = rng.normal(0.0, 0.04, size=(65, 1))
    data[-65:, :] = common + rng.normal(0.0, 0.002, size=(65, n_assets))
    df = pd.DataFrame(data, index=dates, columns=[f"51{i:04d}.SH" for i in range(n_assets)])

    res_enter = compute_pca_absorption_hysteresis_scale(df, prev_in_stress=False, n_eigs=3)
    assert res_enter.in_stress is True
    assert res_enter.exposure_scale == pytest.approx(0.50)
    assert res_enter.ar_zscore is not None and res_enter.ar_zscore > 1.5

    res_hold = compute_pca_absorption_hysteresis_scale(
        df.iloc[:320], prev_in_stress=True, enter_z=99.0, exit_z=-99.0
    )
    assert res_hold.in_stress is True
    assert res_hold.exposure_scale == pytest.approx(0.50)


def test_crowding_cap_and_qdii_premium_guard_overlays() -> None:
    w, cash = apply_crowding_cap_overlay(
        {"513100.SH": 0.45, "518880.SH": 0.40, "510300.SH": 0.15},
        max_tailwind_weight=0.65,
        cash_code="511880.SH",
    )
    assert abs(sum(w.values()) + cash - 1.0) < 1e-9
    assert w["513100.SH"] + w["518880.SH"] <= 0.65 + 1e-9
    assert w["511880.SH"] == pytest.approx(0.20, abs=1e-6)

    adj, blocked = apply_qdii_premium_guard_filter(
        {"513100.SH": 0.30, "510300.SH": 0.70},
        pit_premium_rates={"513100.SH": 0.045, "510300.SH": 0.002},
        current_weights={"513100.SH": 0.10, "510300.SH": 0.70},
        max_buy_premium=0.02,
        mode="skip",
        cash_code="511880.SH",
    )
    assert blocked == ["513100.SH"]
    assert adj["513100.SH"] == pytest.approx(0.10)
    assert adj["511880.SH"] == pytest.approx(0.20)
    assert abs(sum(adj.values()) - 1.0) < 1e-9


def test_capped_hrp_and_inv_corr_meta_weights_enforce_group_and_single_caps() -> None:
    rng = np.random.default_rng(123)
    dates = pd.bdate_range("2024-01-02", periods=160)
    rets = pd.DataFrame(
        {
            "S36": rng.normal(0.0002, 0.0012, len(dates)),
            "S26": rng.normal(0.0002, 0.0013, len(dates)),
            "S38b": rng.normal(0.0004, 0.0085, len(dates)),
            "S27a": rng.normal(0.0003, 0.0045, len(dates)),
            "S29": rng.normal(0.0003, 0.0055, len(dates)),
        },
        index=dates,
    )
    w_hrp = compute_capped_hrp_meta_weights(
        rets,
        method="hrp_dd",
        lookback=120,
        group_caps=[(("S36", "S26"), 0.30)],
    )
    assert abs(float(w_hrp.sum()) - 1.0) < 1e-6
    assert float(w_hrp["S36"] + w_hrp["S26"]) <= 0.30 + 1e-6

    w_icorr = compute_capped_hrp_meta_weights(
        rets,
        method="inv_corr",
        lookback=120,
        group_caps=[(("S36", "S26"), 0.15)],
    )
    assert abs(float(w_icorr.sum()) - 1.0) < 1e-6
    assert float(w_icorr["S36"] + w_icorr["S26"]) <= 0.15 + 1e-6
