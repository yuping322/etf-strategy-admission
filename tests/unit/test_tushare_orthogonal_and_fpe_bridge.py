"""Unit and integration tests for Tushare orthogonal datasets and FPE portfolio bridge."""

from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.data.bundle import (
    OPTIONAL_TABLES,
    verify_bundle_manifest,
    write_bundle_manifest,
)
from etf_strategy_admission.data.contracts import PLATFORM_OPTIONAL_DATASETS
from etf_strategy_admission.data.parquet_provider import ParquetETFProvider
from etf_strategy_admission.portfolio.fpe_bridge import (
    build_etf_fpe_descriptors,
    compute_lookthrough_asset_exposure,
    run_fpe_strategy_budget,
)
from etf_strategy_admission.runner_support import fixture_registry

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_orthogonal_optional_tables_registered_and_manifest_verified(tmp_path: Path) -> None:
    for table in ("etf_share_flow", "etf_nav_premium", "etf_option_iv_surface"):
        assert table in PLATFORM_OPTIONAL_DATASETS
        assert table in OPTIONAL_TABLES

    dates = pd.bdate_range("2026-11-01", periods=5)
    inst = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2015-01-01",
                "delisting_date": pd.NaT,
                "asset_type": "etf",
                "sleeve": "broad_style",
                "tracking_index_id": "000300.SH",
                "clone_group_id": "CG_300",
                "settlement_cycle": "T+1",
                "cross_border": False,
                "cash_equivalent": False,
                "product_type": "domestic_equity",
                "effective_from": pd.Timestamp("2015-01-01"),
                "effective_to": pd.Timestamp("2099-12-31"),
            }
        ]
    )
    inst.to_parquet(tmp_path / "instrument_master.parquet", index=False)
    pd.DataFrame(
        [
            {
                "trade_date": dt,
                "security_code": "510300.SH",
                "open": 4.0,
                "high": 4.1,
                "low": 3.9,
                "close": 4.05,
                "volume": 1e6,
                "amount": 4e6,
                "adj_factor": 1.0,
                "paused": False,
                "known_at": pd.Timestamp(f"{dt.date().isoformat()} 16:00:00+08:00"),
            }
            for dt in dates
        ]
    ).to_parquet(tmp_path / "etf_market_daily.parquet", index=False)

    pd.DataFrame(
        [
            {
                "trade_date": dt,
                "security_code": "510300.SH",
                "fd_share": 6_000_000.0 + i * 10_000.0,
                "net_share_change": 10_000.0,
                "net_share_chg_pct": 0.0016,
                "known_at": pd.Timestamp(f"{dt.date().isoformat()} 19:00:00+08:00"),
            }
            for i, dt in enumerate(dates)
        ]
    ).to_parquet(tmp_path / "etf_share_flow.parquet", index=False)

    pd.DataFrame(
        [
            {
                "trade_date": dt,
                "security_code": "510300.SH",
                "nav_date": dt,
                "ann_date": dt + pd.Timedelta(days=1),
                "unit_nav": 4.00,
                "adj_nav": 4.00,
                "close": 4.05,
                "premium_pct": 0.0125,
                "known_at": pd.Timestamp(
                    f"{(dt + pd.Timedelta(days=1)).date().isoformat()} 09:00:00+08:00"
                ),
            }
            for dt in dates
        ]
    ).to_parquet(tmp_path / "etf_nav_premium.parquet", index=False)

    pd.DataFrame(
        [
            {
                "trade_date": dt,
                "underlying_code": "510300.SH",
                "atm_iv_call": 0.21,
                "atm_iv_put": 0.22,
                "atm_iv": 0.215,
                "skew_25d": 0.03,
                "pcr_vol": 0.85,
                "pcr_oi": 0.92,
                "total_opt_oi": 1_500_000.0,
                "known_at": pd.Timestamp(f"{dt.date().isoformat()} 16:00:00+08:00"),
            }
            for dt in dates
        ]
    ).to_parquet(tmp_path / "etf_option_iv_surface.parquet", index=False)

    write_bundle_manifest(
        tmp_path, bundle_id="test_orthogonal_bundle", price_basis="raw_with_adj_factor"
    )
    receipt = verify_bundle_manifest(tmp_path)
    assert receipt["status"] == "PASS"

    provider = ParquetETFProvider(tmp_path)
    sf = provider.dataset("etf_share_flow", "2026-11-01", "2026-11-30")
    np_df = provider.dataset("etf_nav_premium", "2026-11-01", "2026-11-30")
    opt_df = provider.dataset("etf_option_iv_surface", "2026-11-01", "2026-11-30")
    assert sf is not None and len(sf) == 5
    assert np_df is not None and len(np_df) == 5
    assert opt_df is not None and len(opt_df) == 5


@pytest.mark.requires_strategy_lab
def test_fpe_descriptors_and_lookthrough_risk_caps_and_qdii_circuit_breaker() -> None:
    reg = fixture_registry(REPO_ROOT)
    descs = build_etf_fpe_descriptors(reg)
    assert len(descs) >= 24
    assert "etf_vol_managed_mm" in descs
    assert "etf_absorption_hrp" in descs

    budgets = {"s1": 0.50, "s2": 0.50}
    targets = {
        "s1": {"513100.SH": 0.60, "510300.SH": 0.40},
        "s2": {"513100.SH": 0.40, "510300.SH": 0.40, "518880.SH": 0.20},
    }
    res = compute_lookthrough_asset_exposure(
        budgets,
        targets,
        sleeve_by_code={
            "513100.SH": "diversifier",
            "510300.SH": "broad_style",
            "518880.SH": "commodity",
            "511010.SH": "defensive",
        },
        max_single_etf_weight=0.30,
        max_sleeve_weights={"broad_style": 0.25},
        nav_premium_by_code={"513100.SH": 0.048},
        max_qdii_premium_pct=0.03,
        cross_border_codes={"513100.SH"},
        defensive_overflow_code="511010.SH",
    )
    # 513100.SH blocked due to 4.8% > 3.0% QDII premium
    assert "513100.SH" in res["blocked_high_premium"]
    assert "513100.SH" not in res["etf_weights"]
    # 510300.SH capped by broad_style sleeve limit (0.25)
    assert res["etf_weights"]["510300.SH"] <= 0.25 + 1e-6
    assert res["etf_weights"]["511010.SH"] <= 0.30 + 1e-6
    assert abs(res["gross_invested"] + res["cash_weight"] - 1.0) < 1e-6


def test_budget_does_not_manufacture_eligibility() -> None:
    with pytest.raises(ValueError, match="role_evidence"):
        run_fpe_strategy_budget(strategy_returns=pd.DataFrame(), descriptors={})
    with pytest.raises(ValueError, match="max_strategy_weight"):
        run_fpe_strategy_budget(
            strategy_returns=pd.DataFrame(),
            descriptors={},
            role_evidence={"x": object()},
            max_strategy_weight=True,
        )
    with pytest.raises(ValueError, match="max_strategy_weight"):
        run_fpe_strategy_budget(
            strategy_returns=pd.DataFrame(),
            descriptors={},
            role_evidence={"x": object()},
            max_strategy_weight=1.5,
        )



@pytest.mark.requires_strategy_lab
def test_fpe_strategy_budget_end_to_end_when_fpe_installed() -> None:
    if importlib.util.find_spec("fpe") is None:
        pytest.skip("factor-portfolio-engine (fpe) not installed in current environment")

    reg = fixture_registry(REPO_ROOT)
    sids = [
        "etf_hrp_global",
        "etf_vol_managed_mm",
        "etf_overnight_momentum",
        "etf_absorption_hrp",
        "etf_macro_rate_timing",
        "etf_erp_risk_parity",
    ]
    descs = build_etf_fpe_descriptors(reg, strategy_ids=sids)
    rng = np.random.default_rng(20261218)
    dates = pd.bdate_range("2025-01-02", periods=220)
    strat_rets = pd.DataFrame(
        {
            sid: 0.0004 + rng.normal(0.0, 0.007 + 0.001 * i, size=len(dates))
            for i, sid in enumerate(sids)
        },
        index=dates,
    )
    bench = pd.Series(0.0002 + rng.normal(0.0, 0.011, size=len(dates)), index=dates)
    asset_rets = pd.DataFrame(
        rng.normal(0.0002, 0.01, size=(len(dates), 6)),
        index=dates,
        columns=[f"ETF{i}" for i in range(6)],
    )

    from fpe.paper.types import RoleEvidence

    evidence = {
        sid: RoleEvidence(
            strategy_id=sid,
            evidence_id=f"test-{sid}",
            eligibility_state="ELIGIBLE",
            intended_functions=desc.qualified_functions,
            qualified_functions=desc.qualified_functions,
            implementation_form="STANDALONE",
            return_sources=(sid,),
            logic_status="PASS",
            empirical_status="PASS",
            limits={"max_weight": 0.35},
        )
        for sid, desc in descs.items()
    }
    with pytest.raises(ValueError, match="role_evidence"):
        run_fpe_strategy_budget(
            strategy_returns=strat_rets,
            descriptors=descs,
            role_evidence={sids[0]: evidence[sids[0]]},
        )
    out = run_fpe_strategy_budget(
        role_evidence=evidence,
        strategy_returns=strat_rets,
        descriptors=descs,
        benchmark_returns=bench,
        asset_returns_for_e5=asset_rets,
        as_of=datetime(2025, 11, 15, 15, 0, tzinfo=timezone.utc),
    )
    assert out["research_only"] is True
    assert out["status"] in {"OPTIMAL", "FALLBACK_SUCCEEDED", "SUCCEEDED", "PASS"}
    assert sum(out["allocations"].values()) > 0.0
    assert abs(sum(out["allocations"].values()) + out["cash_weight"] - 1.0) < 1e-4
    assert out["e5_absorption_zscore"] is not None
    assert "regime_label" in out["macro_regime"]

    from dataclasses import replace

    evidence[sids[0]] = replace(
        evidence[sids[0]], limits={"max_role_budget": .01, "max_weight": .35}
    )
    results = [
        run_fpe_strategy_budget(
            role_evidence=evidence,
            strategy_returns=strat_rets.iloc[:n],
            descriptors=descs,
            benchmark_returns=bench.iloc[:n],
            asset_returns_for_e5=asset_rets.iloc[:n],
            as_of=dates[199].tz_localize("Asia/Shanghai").to_pydatetime(),
        )
        for n in (200, len(dates))
    ]
    assert results[0]["allocations"].get(sids[0], 0.) <= .01000001
    for key in ("allocations", "macro_regime", "e5_absorption_zscore"):
        assert results[0][key] == results[1][key]


def test_provider_nav_iopv_filename_fallback(tmp_path: Path) -> None:
    """ParquetETFProvider resolves etf_nav_iopv.parquet when nav_iopv.parquet is absent."""
    dates = pd.bdate_range("2026-11-02", periods=3)
    pd.DataFrame(
        [
            {
                "security_code": "513100.SH",
                "listing_date": "2013-05-15",
                "delisting_date": "",
                "asset_type": "etf",
                "sleeve": "diversifier",
                "tracking_index_id": "NDX",
                "clone_group_id": "513100.SH",
                "settlement_cycle": "T+0",
                "cross_border": True,
                "cash_equivalent": False,
                "product_type": "qdii_etf",
                "underlying_market_id": "US",
                "currency": "CNY",
                "tracking_index_status": "verified",
                "effective_from": "2013-05-15",
                "effective_to": "",
            }
        ]
    ).to_parquet(tmp_path / "instrument_master.parquet", index=False)
    pd.DataFrame(
        [
            {
                "trade_date": dt,
                "security_code": "513100.SH",
                "open": 1.5,
                "high": 1.55,
                "low": 1.48,
                "close": 1.52,
                "volume": 100000.0,
                "amount": 152000.0,
                "adj_factor": 1.0,
                "paused": False,
                "known_at": pd.Timestamp(f"{dt.date().isoformat()} 15:00:00+08:00"),
            }
            for dt in dates
        ]
    ).to_parquet(tmp_path / "etf_market_daily.parquet", index=False)
    pd.DataFrame(
        [
            {
                "trade_date": dt,
                "security_code": "513100.SH",
                "nav": 1.50,
                "iopv": 1.50,
                "known_at": pd.Timestamp(f"{dt.date().isoformat()} 20:00:00+08:00"),
            }
            for dt in dates
        ]
    ).to_parquet(tmp_path / "etf_nav_iopv.parquet", index=False)
    write_bundle_manifest(
        tmp_path, bundle_id="test_nav_iopv_fallback", price_basis="raw_with_adj_factor"
    )
    provider = ParquetETFProvider(tmp_path)
    df = provider.dataset("etf_nav_iopv", "2026-11-01", "2026-11-30")
    assert df is not None and len(df) == 3


def test_fpe_policy_builder_daily_turnover_penalty_and_solver() -> None:
    """Verify daily weight_change_penalty (5e-5), risk/tail params, and solver config."""
    from etf_strategy_admission.portfolio.fpe_bridge import (
        build_fpe_strategy_budget_policy_dict,
    )

    pol = build_fpe_strategy_budget_policy_dict(
        max_total_allocation=0.85,
        risk_aversion=2.5,
        tail_aversion=0.15,
        uncertainty_penalty=1.0,
        weight_change_penalty=0.00005,
        solver_method="CLARABEL",
    )
    obj = pol["objective"]
    assert abs(float(obj["weight_change_penalty"]) - 0.00005) < 1e-12
    assert abs(float(obj["risk_aversion"]) - 2.5) < 1e-12
    assert abs(float(obj["tail_aversion"]) - 0.15) < 1e-12
    assert abs(float(obj["uncertainty_penalty"]) - 1.0) < 1e-12
    assert pol["solver"]["method"] == "CLARABEL"
    assert float(pol["selection_epsilon"]) == 1e-9


def test_defensive_overflow_also_checks_premium():
    result = compute_lookthrough_asset_exposure(
        {"A": 1.}, {"A": {"510300.SH": 1.}}, defensive_overflow_code="513100.SH",
        nav_premium_by_code={"513100.SH": .10}, cross_border_codes={"513100.SH"},
    )
    assert "513100.SH" not in result["etf_weights"]
    assert result["blocked_high_premium"] == {"513100.SH": .10}
    assert result["cash_weight"] == pytest.approx(.70)
