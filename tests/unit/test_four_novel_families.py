"""Unit, PIT invariance, and native runner tests for the 4 new orthogonal ETF strategy families."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.cards import load_card
from etf_strategy_admission.data.bundle import write_bundle_manifest
from etf_strategy_admission.data.parquet_provider import ParquetETFProvider
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.models import DecisionContext
from etf_strategy_admission.profiles import load_profile
from etf_strategy_admission.registry import discover_strategy_registry
from etf_strategy_admission.runner_support import fixture_registry
from etf_strategy_admission.runtime_spec import build_runtime_spec
from etf_strategy_admission.strategy_api import StrategyRequest
from etf_strategy_admission.taxonomy import classify_card

REPO_ROOT = Path(__file__).resolve().parents[2]

NEW_STRATEGIES = [
    ("etf_cta_donchian", "cta_dual_speed_v1", "trend_rotation"),
    ("etf_qdii_premium_guard", "qdii_prem_guard_v1", "relative_value"),
    ("etf_trend_risk_parity", "trp_7asset_monthly_v1", "diversifier"),
    ("etf_vol_target_tsmom", "tsmom_vol85_v1", "trend_rotation"),
]


def _build_synthetic_bundle(
    root: Path,
    *,
    codes: list[str],
    dates: pd.DatetimeIndex,
    include_nav: bool = False,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(123)
    inst_rows = []
    for i, code in enumerate(codes):
        sleeve = (
            "defensive"
            if code.startswith("511")
            else ("commodity" if code.startswith(("518", "51017", "15998")) else ("diversifier" if code.startswith("513") else "broad_style"))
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
    nav_rows = []
    for idx, code in enumerate(codes):
        if code == "511010.SH":
            drift, vol = 0.00012, 0.001
        elif idx % 2 == 0:
            drift, vol = 0.0012, 0.008
        else:
            drift, vol = -0.0006, 0.010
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
                    "high": c * 1.006,
                    "low": c * 0.994,
                    "close": c,
                    "volume": 1_000_000.0,
                    "amount": 100_000_000.0,
                    "adj_factor": 1.0,
                    "paused": False,
                    "known_at": known_ts,
                }
            )
            if include_nav:
                prem = -0.015 if (idx % 2 == 0 and j >= len(dates) - 8) else (0.005 + float(rng.normal(0, 0.003)))
                nav_rows.append(
                    {
                        "trade_date": dt,
                        "security_code": code,
                        "nav": c / (1.0 + prem),
                        "iopv": c / (1.0 + prem),
                        "known_at": known_ts,
                    }
                )

    pd.DataFrame(mkt_rows).to_parquet(root / "etf_market_daily.parquet", index=False)
    if include_nav:
        pd.DataFrame(nav_rows).to_parquet(root / "etf_nav_iopv.parquet", index=False)

    write_bundle_manifest(root, bundle_id="novel_test_bundle", price_basis="raw_with_adj_factor")
    return root


def _make_request(
    bundle_dir: Path,
    *,
    strategy_id: str,
    decision_ts: pd.Timestamp,
    include_nav: bool = False,
) -> tuple[object, StrategyRequest]:
    reg = fixture_registry(REPO_ROOT)
    entry = reg.resolve(strategy_id, "v1")
    card = load_card(entry.card_path)
    profile = load_profile(
        entry.profile_path("fixture_v1"),
        strategy_id=strategy_id,
        strategy_version="v1",
        profile_id="fixture_v1",
    )
    runtime = build_runtime_spec(
        card,
        allocation=1.0,
        profile_id="fixture_v1",
        mode="backtest",
        profile=profile,
    )
    price_df = pd.read_parquet(bundle_dir / "etf_market_daily.parquet")
    price_df = price_df.loc[pd.to_datetime(price_df["trade_date"]) <= decision_ts].copy()
    inst_df = pd.read_parquet(bundle_dir / "instrument_master.parquet")
    datasets: dict[str, pd.DataFrame] = {}
    if include_nav and (bundle_dir / "etf_nav_iopv.parquet").exists():
        ndf = pd.read_parquet(bundle_dir / "etf_nav_iopv.parquet")
        datasets["etf_nav_iopv"] = ndf.loc[pd.to_datetime(ndf["trade_date"]) <= decision_ts].copy()
    else:
        datasets["etf_nav_iopv"] = pd.DataFrame()

    known_cutoff = pd.Timestamp(f"{decision_ts.date().isoformat()} 16:00:00+08:00")
    view = StrategyDataView(
        _price_frame=price_df,
        _instrument_frame=inst_df,
        as_of=decision_ts,
        known_cutoff=known_cutoff,
        _dataset_frames=datasets,
    )
    decision_dt = datetime(decision_ts.year, decision_ts.month, decision_ts.day, 15, 0, tzinfo=timezone.utc)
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


@pytest.mark.parametrize("strategy_id,profile_id,expected_eval_profile", NEW_STRATEGIES)
def test_cards_profiles_and_registry_discovery(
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
        profile = load_profile(p_path, strategy_id=strategy_id, strategy_version="v1", profile_id=pid)
        assert profile.profile_id == pid


@pytest.mark.parametrize("strategy_id,profile_id,_", NEW_STRATEGIES)
def test_stateless_intent_generation_and_pit_invariance(
    tmp_path: Path,
    strategy_id: str,
    profile_id: str,
    _: str,
) -> None:
    codes = ["510300.SH", "510880.SH", "513100.SH", "518880.SH", "511010.SH"]
    dates_full = pd.bdate_range("2022-01-03", periods=180)
    cut_idx = 140
    decision_ts = dates_full[cut_idx]

    include_nav = strategy_id == "etf_qdii_premium_guard"
    full_dir = _build_synthetic_bundle(tmp_path / "full", codes=codes, dates=dates_full, include_nav=include_nav)
    # Build trunc_dir by physically slicing full_dir at <= decision_ts (exact same history, zero future rows)
    trunc_dir = tmp_path / "trunc"
    trunc_dir.mkdir(parents=True, exist_ok=True)
    pd.read_parquet(full_dir / "instrument_master.parquet").to_parquet(trunc_dir / "instrument_master.parquet", index=False)
    mkt_full = pd.read_parquet(full_dir / "etf_market_daily.parquet")
    mkt_full.loc[pd.to_datetime(mkt_full["trade_date"]) <= decision_ts].to_parquet(trunc_dir / "etf_market_daily.parquet", index=False)
    if include_nav:
        nav_full = pd.read_parquet(full_dir / "etf_nav_iopv.parquet")
        nav_full.loc[pd.to_datetime(nav_full["trade_date"]) <= decision_ts].to_parquet(trunc_dir / "etf_nav_iopv.parquet", index=False)
    write_bundle_manifest(trunc_dir, bundle_id="novel_test_bundle_trunc", price_basis="raw_with_adj_factor")

    entry_f, req_f = _make_request(full_dir, strategy_id=strategy_id, decision_ts=decision_ts, include_nav=include_nav)
    entry_t, req_t = _make_request(trunc_dir, strategy_id=strategy_id, decision_ts=decision_ts, include_nav=include_nav)

    res_full = entry_f.strategy(req_f)
    res_trunc = entry_t.strategy(req_t)

    assert res_full.status == "READY"
    assert not res_full.intents.empty
    cash_w = float(res_full.snapshot.cash_target_weight or 0.0) if res_full.snapshot is not None else 0.0
    assert abs(float(res_full.intents["target_weight"].sum()) + cash_w - 1.0) < 1e-6
    assert (res_full.intents["target_weight"] <= float(req_f.runtime.max_single_etf_weight) + 1e-12).all()

    # Strict PIT invariance: full vs truncated-at-decision_date must yield bit-identical weights
    w_full = res_full.intents.set_index("security_code")["target_weight"].sort_index()
    w_trunc = res_trunc.intents.set_index("security_code")["target_weight"].sort_index()
    pd.testing.assert_series_equal(w_full, w_trunc, check_exact=False, atol=1e-12)


def test_qdii_premium_guard_returns_data_blocked_without_nav(tmp_path: Path) -> None:
    codes = ["513100.SH", "513500.SH", "511010.SH"]
    dates = pd.bdate_range("2022-01-03", periods=80)
    bundle_dir = _build_synthetic_bundle(tmp_path / "no_nav", codes=codes, dates=dates, include_nav=False)

    entry, req = _make_request(
        bundle_dir,
        strategy_id="etf_qdii_premium_guard",
        decision_ts=dates[-2],
        include_nav=False,
    )
    res = entry.strategy(req)
    assert res.status == "DATA_BLOCKED"
    assert "NAV_IOPV_UNAVAILABLE" in res.reason_codes
