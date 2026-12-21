"""Unit, PIT invariance, and E5 Absorption Ratio tests for Round 7 final ETF bundles."""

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
from etf_strategy_admission.portfolio.enhancements import compute_absorption_ratio_zscore
from etf_strategy_admission.profiles import load_profile
from etf_strategy_admission.registry import discover_strategy_registry
from etf_strategy_admission.runner_support import fixture_registry
from etf_strategy_admission.runtime_spec import build_runtime_spec
from etf_strategy_admission.strategy_api import StrategyRequest
from etf_strategy_admission.taxonomy import classify_card

REPO_ROOT = Path(__file__).resolve().parents[2]

ROUND7_STRATEGIES = [
    ("etf_vol_managed_mm", "vol_managed_mm_w20_monthly_v1", "diversifier"),
    ("etf_overnight_momentum", "overnight_mom_k3_monthly_v1", "trend_rotation"),
    ("etf_absorption_hrp", "absorption_hrp_10etf_v1", "diversifier"),
]

TEST_CODES = [
    "510300.SH",
    "510500.SH",
    "510880.SH",
    "159915.SZ",
    "510050.SH",
    "513100.SH",
    "513500.SH",
    "513030.SH",
    "513520.SH",
    "513050.SH",
    "518880.SH",
    "510170.SH",
    "159985.SZ",
    "159981.SZ",
    "159980.SZ",
    "511010.SH",
    "511260.SH",
]


def _build_synthetic_bundle(root: Path, *, codes: list[str], dates: pd.DatetimeIndex) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(20261217)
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
            drift, vol = 0.00012, 0.0011
        elif idx % 2 == 0:
            drift, vol = 0.0009, 0.010
        else:
            drift, vol = 0.0003, 0.014
        rets = drift + rng.normal(0.0, vol, size=len(dates))
        closes = 10.0 * np.cumprod(1.0 + rets)
        for j, dt in enumerate(dates):
            c = float(max(0.5, closes[j]))
            prev_c = float(max(0.5, closes[j - 1])) if j > 0 else c
            gap = 1.0012 if (idx % 2 == 0 and not code.startswith("511")) else 0.9998
            o = float(max(0.5, prev_c * gap))
            known_ts = pd.Timestamp(f"{dt.date().isoformat()} 16:00:00+08:00")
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
                    "known_at": known_ts,
                }
            )
    pd.DataFrame(mkt_rows).to_parquet(root / "etf_market_daily.parquet", index=False)
    write_bundle_manifest(root, bundle_id="synthetic_round7", price_basis="raw_with_adj_factor")
    return root


def _make_request(
    bundle_dir: Path,
    *,
    strategy_id: str,
    profile_id: str,
    decision_ts: pd.Timestamp,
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

    known_cutoff = pd.Timestamp(f"{decision_ts.date().isoformat()} 16:00:00+08:00")
    view = StrategyDataView(
        _price_frame=price_df,
        _instrument_frame=inst_df,
        as_of=decision_ts,
        known_cutoff=known_cutoff,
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
            data_snapshot_id="test_snap_r7",
        ),
        runtime=runtime,
        data=view,
    )
    return entry, req


@pytest.mark.parametrize("strategy_id,profile_id,expected_eval_profile", ROUND7_STRATEGIES)
def test_round7_cards_profiles_and_registry_discovery(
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


@pytest.mark.parametrize("strategy_id,profile_id,_", ROUND7_STRATEGIES)
def test_round7_stateless_intent_bounds_and_pit_invariance(
    tmp_path: Path,
    strategy_id: str,
    profile_id: str,
    _: str,
) -> None:
    dates_full = pd.bdate_range("2022-01-03", periods=320)
    cut_idx = 270
    decision_ts = dates_full[cut_idx]

    full_dir = _build_synthetic_bundle(
        tmp_path / f"{strategy_id}_full", codes=TEST_CODES, dates=dates_full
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
    write_bundle_manifest(
        trunc_dir, bundle_id="synthetic_round7_trunc", price_basis="raw_with_adj_factor"
    )

    entry_full, req_full = _make_request(
        full_dir, strategy_id=strategy_id, profile_id=profile_id, decision_ts=decision_ts
    )
    entry_trunc, req_trunc = _make_request(
        trunc_dir, strategy_id=strategy_id, profile_id=profile_id, decision_ts=decision_ts
    )

    res_full = entry_full.strategy(req_full)
    res_trunc = entry_trunc.strategy(req_trunc)

    assert res_full.status == "READY"
    assert res_trunc.status == "READY"
    assert not res_full.intents.empty
    cash_w = (
        float(res_full.snapshot.cash_target_weight or 0.0) if res_full.snapshot is not None else 0.0
    )
    assert abs(float(res_full.intents["target_weight"].sum()) + cash_w - 1.0) < 1e-6
    assert (
        res_full.intents["target_weight"] <= float(req_full.runtime.max_single_etf_weight) + 1e-12
    ).all()

    w_full = res_full.intents.set_index("security_code")["target_weight"].sort_index()
    w_trunc = res_trunc.intents.set_index("security_code")["target_weight"].sort_index()
    pd.testing.assert_series_equal(w_full, w_trunc, check_exact=False, atol=1e-12)


def test_e5_absorption_ratio_zscore_detects_coupling_spike_and_is_causal() -> None:
    rng = np.random.default_rng(777)
    n_normal = 180
    n_crisis = 30
    cols = [f"A{i}" for i in range(8)]

    normal_rets = rng.normal(0.0, 0.01, size=(n_normal, len(cols)))
    common = rng.normal(-0.02, 0.025, size=(n_crisis, 1))
    crisis_rets = common + rng.normal(0.0, 0.002, size=(n_crisis, len(cols)))

    df_normal = pd.DataFrame(normal_rets, columns=cols)
    df_all = pd.DataFrame(np.vstack([normal_rets, crisis_rets]), columns=cols)

    z_normal = compute_absorption_ratio_zscore(
        df_normal, corr_window=40, fast_window=10, slow_window=120, n_eigs=2
    )
    z_crisis = compute_absorption_ratio_zscore(
        df_all, corr_window=40, fast_window=10, slow_window=120, n_eigs=2
    )

    assert z_normal is not None
    assert z_crisis is not None
    assert z_crisis > 1.2
    assert z_crisis > z_normal + 1.0

    assert (
        compute_absorption_ratio_zscore(df_normal.iloc[:50], corr_window=40, slow_window=120)
        is None
    )
