"""Unit, PIT invariance, DATA_BLOCKED, and enhancement tests for Round 3-6 ETF bundles."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.cards import load_card
from etf_strategy_admission.data.bundle import write_bundle_manifest
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.models import DecisionContext
from etf_strategy_admission.portfolio.enhancements import (
    apply_rank_hysteresis,
    apply_vol_target_bond_overlay,
    compute_hrp_weights,
    compute_meta_strategy_weights,
)
from etf_strategy_admission.profiles import load_profile
from etf_strategy_admission.registry import discover_strategy_registry
from etf_strategy_admission.runner_support import fixture_registry
from etf_strategy_admission.runtime_spec import build_runtime_spec
from etf_strategy_admission.strategy_api import StrategyRequest
from etf_strategy_admission.taxonomy import classify_card

REPO_ROOT = Path(__file__).resolve().parents[2]

ROUND3_6_STRATEGIES = [
    ("etf_hrp_global", "hrp_global_10etf_v1", "diversifier"),
    ("etf_commodity_cta", "commodity_cta_5etf_v1", "trend_rotation"),
    ("etf_lowvol_max_quality", "lowvol_max_k4_monthly_v1", "trend_rotation"),
    ("etf_macro_rate_timing", "macro_rate_cn_us10y_v1", "diversifier"),
    ("etf_erp_risk_parity", "erp_rp_tilt_monthly_v1", "diversifier"),
]


def _build_synthetic_bundle(
    root: Path,
    *,
    codes: list[str],
    dates: pd.DatetimeIndex,
    include_macro_bond_yield: bool = False,
    include_index_valuation: bool = False,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(2026)
    inst_rows = []
    for i, code in enumerate(codes):
        sleeve = (
            "defensive"
            if code.startswith("511")
            else (
                "commodity"
                if code.startswith(("518", "51017", "15998"))
                else ("diversifier" if code.startswith("513") else "broad_style")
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
                "cross_border": code.startswith("513"),
                "cash_equivalent": False,
                "product_type": "bond" if code.startswith("511") else "domestic_equity",
                "effective_from": pd.Timestamp("2015-01-01"),
                "effective_to": pd.Timestamp("2099-12-31"),
            }
        )
    pd.DataFrame(inst_rows).to_parquet(root / "instrument_master.parquet", index=False)

    mkt_rows = []
    for idx, code in enumerate(codes):
        if code.startswith("511"):
            drift, vol = 0.00015, 0.0012
        elif idx % 2 == 0:
            drift, vol = 0.0010, 0.009
        else:
            drift, vol = -0.0002, 0.015
        rets = drift + rng.normal(0.0, vol, size=len(dates))
        closes = 10.0 * np.cumprod(1.0 + rets)
        for j, dt in enumerate(dates):
            c = float(max(0.5, closes[j]))
            known_ts = pd.Timestamp(f"{dt.date().isoformat()} 16:00:00+08:00")
            mkt_rows.append(
                {
                    "trade_date": dt,
                    "security_code": code,
                    "open": c * 0.999,
                    "high": c * 1.008,
                    "low": c * 0.992,
                    "close": c,
                    "volume": 1_000_000.0,
                    "amount": 100_000_000.0,
                    "adj_factor": 1.0,
                    "paused": False,
                    "known_at": known_ts,
                }
            )
    pd.DataFrame(mkt_rows).to_parquet(root / "etf_market_daily.parquet", index=False)

    if include_macro_bond_yield:
        y_rows = []
        cn_base, us_base = 2.6, 4.1
        for j, dt in enumerate(dates):
            cn = cn_base - 0.002 * j + float(rng.normal(0.0, 0.02))
            us = us_base - 0.0015 * j + float(rng.normal(0.0, 0.03))
            known_ts = pd.Timestamp(f"{dt.date().isoformat()} 16:00:00+08:00")
            y_rows.append(
                {
                    "trade_date": dt,
                    "cn_10y": cn,
                    "us_10y": us,
                    "known_at": known_ts,
                }
            )
        pd.DataFrame(y_rows).to_parquet(root / "macro_bond_yield.parquet", index=False)

    if include_index_valuation:
        v_rows = []
        for j, dt in enumerate(dates):
            pe = 12.5 + 0.5 * np.sin(j / 20.0) + float(rng.normal(0.0, 0.25))
            known_ts = pd.Timestamp(f"{dt.date().isoformat()} 16:00:00+08:00")
            v_rows.append(
                {
                    "trade_date": dt,
                    "index_code": "000300.SH",
                    "pe_ttm": float(max(6.0, pe)),
                    "known_at": known_ts,
                }
            )
        pd.DataFrame(v_rows).to_parquet(root / "index_valuation.parquet", index=False)

    write_bundle_manifest(
        root,
        bundle_id="synthetic_round3_6",
        price_basis="raw_with_adj_factor",
    )
    return root


def _make_request(
    bundle_dir: Path,
    *,
    strategy_id: str,
    profile_id: str,
    decision_ts: pd.Timestamp,
    include_macro_bond_yield: bool = False,
    include_index_valuation: bool = False,
):
    registry = fixture_registry(REPO_ROOT)
    entry = registry.resolve(strategy_id, "v1")
    card = load_card(entry.card_path)
    p_path = entry.profile_path(profile_id)
    assert p_path is not None and p_path.exists()
    profile = load_profile(
        p_path,
        strategy_id=strategy_id,
        strategy_version="v1",
        profile_id=profile_id,
    )
    runtime = build_runtime_spec(
        card,
        allocation=1.0,
        profile_id=profile_id,
        mode="backtest",
        profile=profile,
    )

    price_df = pd.read_parquet(bundle_dir / "etf_market_daily.parquet")
    price_df = price_df.loc[pd.to_datetime(price_df["trade_date"]) <= decision_ts].copy()
    inst_df = pd.read_parquet(bundle_dir / "instrument_master.parquet")

    datasets: dict[str, pd.DataFrame] = {}
    if include_macro_bond_yield and (bundle_dir / "macro_bond_yield.parquet").exists():
        ydf = pd.read_parquet(bundle_dir / "macro_bond_yield.parquet")
        datasets["macro_bond_yield"] = ydf.loc[
            pd.to_datetime(ydf["trade_date"]) <= decision_ts
        ].copy()
    if include_index_valuation and (bundle_dir / "index_valuation.parquet").exists():
        vdf = pd.read_parquet(bundle_dir / "index_valuation.parquet")
        datasets["index_valuation"] = vdf.loc[
            pd.to_datetime(vdf["trade_date"]) <= decision_ts
        ].copy()

    known_cutoff = pd.Timestamp(f"{decision_ts.date().isoformat()} 16:00:00+08:00")
    view = StrategyDataView(
        _price_frame=price_df,
        _instrument_frame=inst_df,
        as_of=decision_ts,
        known_cutoff=known_cutoff,
        _dataset_frames=datasets,
    )
    decision_dt = datetime(
        decision_ts.year, decision_ts.month, decision_ts.day, 15, 0, tzinfo=timezone.utc
    )
    req = StrategyRequest(
        context=DecisionContext(
            run_id=f"test_{strategy_id}",
            as_of_date=decision_ts.date(),
            known_cutoff=decision_dt,
            decision_at=decision_dt,
            effective_from=decision_dt,
            mode="backtest",
            data_snapshot_id="test_snap",
        ),
        runtime=runtime,
        data=view,
    )
    return entry, req


@pytest.mark.parametrize("strategy_id,profile_id,expected_eval_profile", ROUND3_6_STRATEGIES)
def test_round3_6_cards_profiles_and_registry_discovery(
    strategy_id: str,
    profile_id: str,
    expected_eval_profile: str,
) -> None:
    registry = discover_strategy_registry(REPO_ROOT, pd.DataFrame())
    reg = registry.resolve(strategy_id, "v1")
    card = load_card(reg.card_path)
    assert card.strategy_id == strategy_id
    contract = classify_card(card.raw)
    assert contract.profile_id == expected_eval_profile

    for pid in (profile_id, "fixture_v1"):
        p_path = reg.profile_path(pid)
        assert p_path is not None and p_path.exists()
        profile = load_profile(
            p_path, strategy_id=strategy_id, strategy_version="v1", profile_id=pid
        )
        assert profile.profile_id == pid


@pytest.mark.parametrize("strategy_id,profile_id,_", ROUND3_6_STRATEGIES)
def test_round3_6_stateless_intent_and_pit_invariance(
    tmp_path: Path,
    strategy_id: str,
    profile_id: str,
    _: str,
) -> None:
    codes = [
        "510300.SH",
        "510500.SH",
        "510880.SH",
        "159915.SZ",
        "510050.SH",
        "513100.SH",
        "513500.SH",
        "513030.SH",
        "513520.SH",
        "518880.SH",
        "510170.SH",
        "159985.SZ",
        "159981.SZ",
        "159980.SZ",
        "511010.SH",
        "511260.SH",
    ]
    dates_full = pd.bdate_range("2022-01-03", periods=280)
    cut_idx = 240
    decision_ts = dates_full[cut_idx]

    need_yield = strategy_id in {"etf_macro_rate_timing", "etf_erp_risk_parity"}
    need_val = strategy_id == "etf_erp_risk_parity"

    full_dir = _build_synthetic_bundle(
        tmp_path / f"{strategy_id}_full",
        codes=codes,
        dates=dates_full,
        include_macro_bond_yield=need_yield,
        include_index_valuation=need_val,
    )
    trunc_dir = tmp_path / f"{strategy_id}_trunc"
    trunc_dir.mkdir(parents=True, exist_ok=True)
    pd.read_parquet(full_dir / "instrument_master.parquet").to_parquet(
        trunc_dir / "instrument_master.parquet", index=False
    )
    mkt_full = pd.read_parquet(full_dir / "etf_market_daily.parquet")
    mkt_full.loc[pd.to_datetime(mkt_full["trade_date"]) <= decision_ts].to_parquet(
        trunc_dir / "etf_market_daily.parquet", index=False
    )
    if need_yield:
        y_full = pd.read_parquet(full_dir / "macro_bond_yield.parquet")
        y_full.loc[pd.to_datetime(y_full["trade_date"]) <= decision_ts].to_parquet(
            trunc_dir / "macro_bond_yield.parquet", index=False
        )
    if need_val:
        v_full = pd.read_parquet(full_dir / "index_valuation.parquet")
        v_full.loc[pd.to_datetime(v_full["trade_date"]) <= decision_ts].to_parquet(
            trunc_dir / "index_valuation.parquet", index=False
        )
    write_bundle_manifest(
        trunc_dir, bundle_id="synthetic_round3_6_trunc", price_basis="raw_with_adj_factor"
    )

    entry_f, req_f = _make_request(
        full_dir,
        strategy_id=strategy_id,
        profile_id=profile_id,
        decision_ts=decision_ts,
        include_macro_bond_yield=need_yield,
        include_index_valuation=need_val,
    )
    entry_t, req_t = _make_request(
        trunc_dir,
        strategy_id=strategy_id,
        profile_id=profile_id,
        decision_ts=decision_ts,
        include_macro_bond_yield=need_yield,
        include_index_valuation=need_val,
    )

    res_full = entry_f.strategy(req_f)
    res_trunc = entry_t.strategy(req_t)

    assert res_full.status == "READY"
    assert not res_full.intents.empty
    cash_w = (
        float(res_full.snapshot.cash_target_weight or 0.0) if res_full.snapshot is not None else 0.0
    )
    assert abs(float(res_full.intents["target_weight"].sum()) + cash_w - 1.0) < 1e-6
    assert (
        res_full.intents["target_weight"] <= float(req_f.runtime.max_single_etf_weight) + 1e-12
    ).all()

    w_full = res_full.intents.set_index("security_code")["target_weight"].sort_index()
    w_trunc = res_trunc.intents.set_index("security_code")["target_weight"].sort_index()
    pd.testing.assert_series_equal(w_full, w_trunc, check_exact=False, atol=1e-12)


@pytest.mark.parametrize(
    "strategy_id,profile_id",
    [
        ("etf_macro_rate_timing", "macro_rate_cn_us10y_v1"),
        ("etf_erp_risk_parity", "erp_rp_tilt_monthly_v1"),
    ],
)
def test_macro_strategies_return_data_blocked_without_macro_datasets(
    tmp_path: Path,
    strategy_id: str,
    profile_id: str,
) -> None:
    codes = ["510300.SH", "510880.SH", "513100.SH", "518880.SH", "511010.SH", "511260.SH"]
    dates = pd.bdate_range("2022-01-03", periods=260)
    bundle_dir = _build_synthetic_bundle(
        tmp_path / f"{strategy_id}_no_macro",
        codes=codes,
        dates=dates,
        include_macro_bond_yield=False,
        include_index_valuation=False,
    )
    entry, req = _make_request(
        bundle_dir,
        strategy_id=strategy_id,
        profile_id=profile_id,
        decision_ts=dates[240],
        include_macro_bond_yield=False,
        include_index_valuation=False,
    )
    res = entry.strategy(req)
    assert res.status == "DATA_BLOCKED"


def test_enhancement_rank_hysteresis_retains_incumbents_within_buffer() -> None:
    scores = {"A": 0.90, "B": 0.80, "C": 0.70, "D": 0.60, "E": 0.50}
    selected = apply_rank_hysteresis(
        scores,
        prev_holdings=["D"],
        top_k=2,
        buffer_rank=4,
        min_score=0.0,
    )
    assert selected == ["D", "A"]

    scores_neg = dict(scores, D=-0.10)
    selected_neg = apply_rank_hysteresis(
        scores_neg,
        prev_holdings=["D"],
        top_k=2,
        buffer_rank=4,
        min_score=0.0,
    )
    assert selected_neg == ["A", "B"]


def test_enhancement_vol_target_bond_overlay_scales_down_and_routes_to_bond() -> None:
    raw_weights = {"510300.SH": 0.5, "159915.SZ": 0.5}
    adjusted, scale = apply_vol_target_bond_overlay(
        raw_weights,
        realized_ann_vol=0.25,
        target_vol=0.10,
        vol_floor=0.05,
        max_scale=1.0,
        defensive_code="511010.SH",
        max_single_weight=1.0,
    )
    assert scale == pytest.approx(0.4, abs=1e-9)
    assert adjusted["510300.SH"] == pytest.approx(0.2, abs=1e-9)
    assert adjusted["159915.SZ"] == pytest.approx(0.2, abs=1e-9)
    assert adjusted["511010.SH"] == pytest.approx(0.6, abs=1e-9)
    assert sum(adjusted.values()) == pytest.approx(1.0, abs=1e-9)


def test_enhancement_hrp_weights_diversify_low_vol_and_uncorrelated_clusters() -> None:
    rng = np.random.default_rng(7)
    n = 200
    f1 = rng.normal(0.0, 0.020, size=n)
    f2 = rng.normal(0.0, 0.008, size=n)
    # High-vol correlated cluster (A1, A2) vs low-vol orthogonal cluster (B1, B2)
    rets = pd.DataFrame(
        {
            "A1": f1 + rng.normal(0.0, 0.001, size=n),
            "A2": f1 + rng.normal(0.0, 0.001, size=n),
            "B1": f2 + rng.normal(0.0, 0.001, size=n),
            "B2": f2 + rng.normal(0.0, 0.001, size=n),
        }
    )
    cov_df = rets.cov() * 243.0
    w = compute_hrp_weights(cov_df)
    assert float(w.sum()) == pytest.approx(1.0, abs=1e-9)
    assert (w > 0.0).all()
    # Low-vol cluster (B1 + B2) should dominate high-vol cluster (A1 + A2)
    assert float(w["B1"] + w["B2"]) > 0.70
    assert float(w["A1"] + w["A2"]) < 0.30


def test_enhancement_meta_strategy_weights_respects_bounds_and_sums_to_one() -> None:
    rng = np.random.default_rng(99)
    strat_rets = pd.DataFrame(
        {
            "S1": rng.normal(0.0004, 0.008, size=80),
            "S2": rng.normal(0.0003, 0.005, size=80),
            "S3": rng.normal(0.0005, 0.012, size=80),
            "S4": rng.normal(0.0002, 0.004, size=80),
        }
    )
    w = compute_meta_strategy_weights(
        strat_rets,
        method="hrp",
        lookback=60,
        min_weight=0.05,
        max_weight=0.45,
    )
    assert float(w.sum()) == pytest.approx(1.0, abs=1e-9)
    for val in w.values:
        assert 0.05 - 1e-9 <= float(val) <= 0.45 + 1e-9
