"""Regression tests for Round 9 hardening fixes (R9-01..R9-47)."""

from __future__ import annotations

import importlib
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.accounting.target_weight import TargetWeightAccount
from etf_strategy_admission.cards import load_card
from etf_strategy_admission.daily_paper import _catalog_specs, _decision_timestamp
from etf_strategy_admission.data.bundle import (
    OPTIONAL_TABLES,
    verify_bundle_manifest,
    write_bundle_manifest,
)
from etf_strategy_admission.data.contracts import validate_corporate_actions
from etf_strategy_admission.data.parquet_provider import ParquetETFProvider
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.intent.validation import validate_intents
from etf_strategy_admission.models import DecisionContext
from etf_strategy_admission.portfolio.enhancements import (
    apply_vol_target_bond_overlay,
    compute_hrp_weights,
    compute_meta_strategy_weights,
)
from etf_strategy_admission.runtime_spec import build_runtime_spec
from etf_strategy_admission.strategy_api import StrategyRequest
from tests.strategy_lab_support import strategy_bundle_dir

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_r9_04_hrp_zero_cov_is_symmetric() -> None:
    cov = pd.DataFrame(np.zeros((2, 2)), index=["A", "B"], columns=["A", "B"])
    w = compute_hrp_weights(cov).to_dict()
    assert abs(w["A"] - 0.5) < 1e-12
    assert abs(w["B"] - 0.5) < 1e-12


def test_r9_17_meta_strategy_inf_return_does_not_get_full_weight() -> None:
    rng = np.random.default_rng(42)
    ret = pd.DataFrame(
        {
            "good_1": rng.normal(5e-4, 0.01, 30),
            "good_2": rng.normal(5e-4, 0.01, 30),
            "corrupt_inf": rng.normal(5e-4, 0.01, 30),
        }
    )
    ret.iloc[5, 2] = np.inf
    w = compute_meta_strategy_weights(ret, method="hrp", lookback=30).to_dict()
    assert w["corrupt_inf"] < 0.99
    assert w["good_1"] > 0.0 and w["good_2"] > 0.0


def test_r9_19_20_21_overlay_and_meta_bounds() -> None:
    # R9-19: preserve intentional cash when scale == 1.0
    w, scale = apply_vol_target_bond_overlay(
        {"510300.SH": 0.50}, realized_ann_vol=0.10, target_vol=0.10
    )
    assert scale == pytest.approx(1.0)
    assert w == {"510300.SH": 0.50}

    # R9-19: NaN vol still respects max_scale < 1.0
    w2, s2 = apply_vol_target_bond_overlay(
        {"510300.SH": 1.0}, realized_ann_vol=float("nan"), max_scale=0.5
    )
    assert s2 == pytest.approx(0.5)
    assert w2["510300.SH"] == pytest.approx(0.5)

    # R9-21: max_scale > 1.0 returns applied scale
    _, s3 = apply_vol_target_bond_overlay(
        {"510300.SH": 0.8, "511010.SH": 0.2},
        realized_ann_vol=0.05,
        target_vol=0.10,
        max_scale=1.5,
    )
    assert s3 < 1.5

    # R9-20: infeasible max_weight is not silently exceeded
    rng = np.random.default_rng(7)
    ret = pd.DataFrame({"S1": rng.normal(0, 0.01, 30), "S2": rng.normal(0, 0.01, 30)})
    wm = compute_meta_strategy_weights(ret, method="equal", max_weight=0.4)
    assert (wm <= 0.4 + 1e-12).all()


def test_r9_22_macro_tables_wired_in_optional_and_catalog() -> None:
    assert "macro_bond_yield" in OPTIONAL_TABLES
    assert "index_valuation" in OPTIONAL_TABLES
    spec_names = {s.logical_name for s in _catalog_specs()}
    assert "macro_bond_yield" in spec_names
    assert "index_valuation" in spec_names


def test_r9_22_parquet_provider_reads_macro_tables(tmp_path: Path) -> None:
    bdir = tmp_path / "bundle"
    bdir.mkdir()
    pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "name": ["HS300"],
            "asset_type": ["etf"],
            "sleeve": ["broad_style"],
            "tracking_index_id": ["000300.SH"],
            "clone_group_id": ["hs300"],
            "listing_date": [pd.Timestamp("2015-01-01")],
            "is_cross_border": [False],
            "price_limit_pct": [0.10],
            "settlement_cycle": ["T+1"],
            "lot_size": [100],
            "active_flag": [True],
        }
    ).to_parquet(bdir / "instrument_master.parquet", index=False)
    pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "trade_date": [pd.Timestamp("2026-01-05")],
            "open": [4.0],
            "high": [4.1],
            "low": [3.9],
            "close": [4.05],
            "volume": [1000.0],
            "amount": [4050.0],
        }
    ).to_parquet(bdir / "etf_market_daily.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-01-05")],
            "is_open": [True],
        }
    ).to_parquet(bdir / "trading_calendar.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-01-05")],
            "cn_10y": [2.15],
            "us_10y": [4.25],
            "known_at": [pd.Timestamp("2026-01-06T08:00:00+08:00")],
        }
    ).to_parquet(bdir / "macro_bond_yield.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-01-05")],
            "index_code": ["000300.SH"],
            "pe_ttm": [12.5],
            "known_at": [pd.Timestamp("2026-01-05T18:00:00+08:00")],
        }
    ).to_parquet(bdir / "index_valuation.parquet", index=False)
    prov = ParquetETFProvider(bdir, require_manifest=False)
    out_m = prov.dataset("macro_bond_yield", "2026-01-01", "2026-01-10")
    out_v = prov.dataset("index_valuation", "2026-01-01", "2026-01-10")
    assert out_m is not None and len(out_m) == 1
    assert out_v is not None and len(out_v) == 1


def test_r9_23_bundle_rejects_partitioned_symlink_escape(tmp_path: Path) -> None:
    outside = tmp_path / "outside.parquet"
    pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "trade_date": [pd.Timestamp("2026-01-05")],
            "open": [4.0],
            "high": [4.1],
            "low": [3.9],
            "close": [4.05],
            "volume": [1000.0],
            "amount": [4050.0],
        }
    ).to_parquet(outside, index=False)

    bdir = tmp_path / "bundle"
    part_dir = bdir / "etf_market_daily"
    part_dir.mkdir(parents=True)
    pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "name": ["HS300"],
            "asset_type": ["etf"],
            "sleeve": ["broad_style"],
            "tracking_index_id": ["000300.SH"],
            "clone_group_id": ["hs300"],
            "listing_date": [pd.Timestamp("2015-01-01")],
            "is_cross_border": [False],
            "price_limit_pct": [0.10],
            "settlement_cycle": ["T+1"],
            "lot_size": [100],
            "active_flag": [True],
        }
    ).to_parquet(bdir / "instrument_master.parquet", index=False)
    pd.DataFrame({"trade_date": [pd.Timestamp("2026-01-05")], "is_open": [True]}).to_parquet(
        bdir / "trading_calendar.parquet", index=False
    )
    local_part = part_dir / "part-0.parquet"
    pd.read_parquet(outside).to_parquet(local_part, index=False)
    write_bundle_manifest(bdir, price_basis="raw_with_adj_factor")
    local_part.unlink()
    local_part.symlink_to(outside)

    report = verify_bundle_manifest(bdir)
    assert report["status"] == "BLOCK"
    assert any("bundle_symlink_escape" in msg for msg in report["issues"])

    with pytest.raises(ValueError, match="bundle_symlink_escape"):
        write_bundle_manifest(bdir, price_basis="raw_with_adj_factor")


def test_r9_24_corporate_action_duplicate_rejected_and_deduped() -> None:
    dup = pd.DataFrame(
        {
            "security_code": ["510300.SH", "510300.SH"],
            "ex_date": [pd.Timestamp("2026-01-05"), pd.Timestamp("2026-01-05")],
            "action_type": ["cash_dividend", "cash_dividend"],
            "cash_per_share": [0.1, 0.1],
            "split_ratio": [np.nan, np.nan],
        }
    )
    with pytest.raises(ValueError, match="duplicate"):
        validate_corporate_actions(dup)

    acct = TargetWeightAccount(
        capital_base=1000.0,
        cash=0.0,
        holdings={"510300.SH": 100.0},
        avg_costs={"510300.SH": 4.0},
    )
    acct.apply_corporate_actions(pd.Timestamp("2026-01-05"), dup)
    # Must pay dividend once (10.0), not twice (20.0)
    assert acct.cash == pytest.approx(10.0)


@pytest.mark.requires_strategy_lab
def test_r9_12_lowvol_max_quality_caps_custom_defensive() -> None:
    dates = pd.bdate_range("2024-01-01", periods=160)
    codes = ["510300.SH", "511090.SH", "518880.SH"]
    rng = np.random.default_rng(1)
    rows = []
    for c, vol in zip(codes, [0.012, 0.002, 0.008], strict=True):
        px = 10.0 * np.exp(np.cumsum(rng.normal(0.0005, vol, len(dates))))
        for d, p in zip(dates, px, strict=True):
            rows.append(
                {
                    "security_code": c,
                    "trade_date": d,
                    "open": p,
                    "high": p * 1.01,
                    "low": p * 0.99,
                    "close": p,
                    "volume": 1e6,
                    "amount": 1e7,
                }
            )
    px_df = pd.DataFrame(rows)
    inst = pd.DataFrame(
        [
            {
                "security_code": c,
                "name": c,
                "asset_type": "etf",
                "sleeve": "defensive" if c == "511090.SH" else "broad_style",
                "tracking_index_id": c,
                "clone_group_id": c,
                "listing_date": dates[0],
                "is_cross_border": False,
                "price_limit_pct": 0.10,
                "settlement_cycle": "T+1",
                "lot_size": 100,
                "active_flag": True,
            }
            for c in codes
        ]
    )
    as_of = dates[-1]
    ctx = DecisionContext(
        run_id="r9_test",
        as_of_date=as_of.date(),
        known_cutoff=(as_of + pd.Timedelta(hours=16)).to_pydatetime(),
        decision_at=(as_of + pd.Timedelta(hours=16)).to_pydatetime(),
        effective_from=(as_of + pd.Timedelta(days=1, hours=9, minutes=30)).to_pydatetime(),
        mode="admission",
        data_snapshot_id="r9_snap",
    )
    card = load_card(strategy_bundle_dir("etf_lowvol_max_quality") / "strategy.yaml")
    rt = build_runtime_spec(card, allocation=1.0, profile_id="default", mode="admission")
    rt = replace(
        rt,
        max_single_etf_weight=0.40,
        signal_config={**rt.signal_config, "defensive_security_code": "511090.SH"},
    )
    mod = importlib.import_module(
        "etf_strategy_lab.strategies.etf_lowvol_max_quality.etf_lowvol_max_quality"
    )
    res = mod.generate_intent(
        StrategyRequest(
            runtime=rt, context=ctx, data=StrategyDataView(px_df, inst, as_of, ctx.known_cutoff)
        )
    )
    assert res.status == "READY"
    if not res.intents.empty:
        assert float(res.intents["target_weight"].max()) <= 0.40 + 1e-12


@pytest.mark.requires_strategy_lab
def test_r9_44_45_delayed_decision_clamp_avoids_pit_leak() -> None:
    as_of = pd.Timestamp("2026-12-16")
    next_sess = pd.Timestamp("2026-12-17")
    known_at = pd.Timestamp("2026-12-17T10:00:00+08:00")
    decision_at = _decision_timestamp(
        as_of,
        next_sess,
        known_at=known_at,
        timing_version="post_bundle_known_at/v1",
    )
    known_cutoff = min(known_at, decision_at)
    card = load_card(strategy_bundle_dir("etf_hrp_global") / "strategy.yaml")
    rt = build_runtime_spec(card, allocation=1.0, profile_id="default", mode="paper")
    ctx = DecisionContext(
        run_id="r9_pit",
        as_of_date=as_of.date(),
        known_cutoff=known_cutoff,
        decision_at=decision_at,
        effective_from=pd.Timestamp("2026-12-17T09:30:00+08:00").to_pydatetime(),
        mode="paper",
        data_snapshot_id="r9_snap",
    )
    inst = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "name": "HS300",
                "asset_type": "etf",
                "sleeve": "broad_style",
                "tracking_index_id": "000300.SH",
                "clone_group_id": "hs300",
                "listing_date": pd.Timestamp("2015-01-01"),
                "is_cross_border": False,
                "price_limit_pct": 0.10,
                "settlement_cycle": "T+1",
                "lot_size": 100,
                "active_flag": True,
            }
        ]
    )
    from etf_strategy_admission.strategy_api import make_target_portfolio

    req = StrategyRequest(
        runtime=rt,
        context=ctx,
        data=StrategyDataView(
            pd.DataFrame(
                [
                    {
                        "security_code": "510300.SH",
                        "trade_date": as_of,
                        "open": 4.0,
                        "high": 4.1,
                        "low": 3.9,
                        "close": 4.0,
                        "volume": 1e6,
                        "amount": 4e6,
                    }
                ]
            ),
            inst,
            as_of,
            known_cutoff,
        ),
    )
    res = make_target_portfolio(
        req,
        pd.DataFrame(
            [
                {
                    "security_code": "510300.SH",
                    "sleeve": "broad_style",
                    "tracking_index_id": "000300.SH",
                    "clone_group_id": "hs300",
                    "score_raw": 1.0,
                    "target_weight": 0.40,
                }
            ]
        ),
        status="READY",
        rebalance_reason="test",
        cash_target_weight=0.60,
    )
    out = validate_intents(
        res.intents,
        runtime=rt,
        context=ctx,
        instruments=inst,
        cash_target_weight=0.60,
    )
    assert len(out.valid) == 1
    assert out.rejected.empty


def test_r9_38_39_workflows_safe_env_and_ls_remote() -> None:
    for name in (
        "paper-combo-a-core-def.yml",
        "paper-combo-b-balanced-6.yml",
        "paper-combo-c-alpha-div.yml",
    ):
        text = (REPO_ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
        assert "INPUT_TARGET_DATE" in text
        assert "INPUT_CODE_REF" in text
        assert '"$rc" -eq 2' in text


def test_r9_18_portfolio_allocator_wires_hrp_and_vol_overlay() -> None:
    from etf_strategy_admission.portfolio.aggregator import (
        PortfolioAllocator,
        PortfolioPolicy,
        PortfolioRiskLimits,
        StrategyWeightSpec,
    )

    policy = PortfolioPolicy(
        schema_version="portfolio_policy/1.0",
        portfolio_id="test_r9_18",
        allocation_mode="hrp",
        strategy_weights=(
            StrategyWeightSpec("s1", "v1", 0.5),
            StrategyWeightSpec("s2", "v1", 0.5),
        ),
        risk_limits=PortfolioRiskLimits(max_single_instrument_weight=0.60),
        vol_target_overlay={
            "enabled": True,
            "target_vol": 0.10,
            "defensive_code": "511010.SH",
            "max_single_weight": 0.60,
        },
    )
    rng = np.random.default_rng(123)
    strat_ret = pd.DataFrame(
        {
            "s1/v1": rng.normal(0.0, 0.005, 40),
            "s2/v1": rng.normal(0.0, 0.025, 40),
        }
    )
    allocator = PortfolioAllocator(policy)
    res = allocator.aggregate(
        {("s1", "v1"): {"510300.SH": 1.0}, ("s2", "v1"): {"510500.SH": 1.0}},
        strategy_returns_pit=strat_ret,
        realized_ann_vol=0.20,
    )
    # Lower-vol s1 should outweigh higher-vol s2, and vol overlay scales risky down by 0.5
    assert res.target_weights["510300.SH"] > res.target_weights["510500.SH"]
    assert res.target_weights["511010.SH"] > 0.0
    assert max(res.target_weights.values()) <= 0.60 + 1e-12


def test_r9_28_verify_manifest_catches_tampered_columns(tmp_path: Path) -> None:
    import yaml

    bdir = tmp_path / "bundle_cols"
    bdir.mkdir()
    pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "name": ["HS300"],
            "asset_type": ["etf"],
            "sleeve": ["broad_style"],
            "tracking_index_id": ["000300.SH"],
            "clone_group_id": ["hs300"],
            "listing_date": [pd.Timestamp("2015-01-01")],
            "is_cross_border": [False],
            "price_limit_pct": [0.10],
            "settlement_cycle": ["T+1"],
            "lot_size": [100],
            "active_flag": [True],
        }
    ).to_parquet(bdir / "instrument_master.parquet", index=False)
    pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "trade_date": [pd.Timestamp("2026-01-05")],
            "open": [4.0],
            "high": [4.1],
            "low": [3.9],
            "close": [4.05],
            "volume": [1000.0],
            "amount": [4050.0],
        }
    ).to_parquet(bdir / "etf_market_daily.parquet", index=False)
    pd.DataFrame({"trade_date": [pd.Timestamp("2026-01-05")], "is_open": [True]}).to_parquet(
        bdir / "trading_calendar.parquet", index=False
    )

    manifest_path = write_bundle_manifest(bdir, price_basis="raw_with_adj_factor")
    raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    for entry in raw["tables"]:
        if entry["logical_name"] == "etf_market_daily":
            entry["columns"] = ["security_code", "trade_date"]
    manifest_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

    report = verify_bundle_manifest(bdir)
    assert report["status"] == "BLOCK"
    assert any("columns" in msg for msg in report["issues"])


def test_r9_29_anchor_adj_factor_strict_raises_on_no_overlap() -> None:
    from etf_strategy_admission.data.fetchers.failover import anchor_adj_factor

    prev_f = pd.DataFrame(
        {"trade_date": [pd.Timestamp("2025-01-02")], "close": [4.0], "adj_factor": [2.0]}
    )
    new_f = pd.DataFrame(
        {"trade_date": [pd.Timestamp("2025-02-10")], "close": [4.0], "adj_factor": [1.0]}
    )
    with pytest.raises(ValueError, match="anchor_adj_factor_no_overlap"):
        anchor_adj_factor(prev_f, new_f, strict=True)


def test_r9_40_workflows_conditional_bundle_staging_and_push_retry() -> None:
    for name in (
        "paper-combo-a-core-def.yml",
        "paper-combo-b-balanced-6.yml",
        "paper-combo-c-alpha-div.yml",
    ):
        text = (REPO_ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
        assert "PAPER_OUTCOME" in text
        assert "git rebase" in text


def test_r9_pass2_zero_vol_inv_vol_gets_zero_weight() -> None:
    from etf_strategy_admission.portfolio.enhancements import compute_meta_strategy_weights

    ret = pd.DataFrame(
        {
            "cash_strat": [0.0] * 25,
            "active_strat": np.linspace(-0.01, 0.015, 25),
        }
    )
    w = compute_meta_strategy_weights(
        ret, method="inv_vol", lookback=20, min_weight=0.0, max_weight=1.0
    )
    assert w["cash_strat"] == 0.0
    assert abs(w["active_strat"] - 1.0) < 1e-12


def test_r9_pass2_vol_overlay_drops_missing_defensive_code_to_cash() -> None:
    from etf_strategy_admission.portfolio.aggregator import (
        SCHEMA_VERSION,
        PortfolioAllocator,
        PortfolioPolicy,
        PortfolioRiskLimits,
        StrategyWeightSpec,
    )

    policy = PortfolioPolicy(
        schema_version=SCHEMA_VERSION,
        portfolio_id="test_missing_def",
        allocation_mode="static_weight",
        strategy_weights=(StrategyWeightSpec("s1", "v1", 1.0),),
        risk_limits=PortfolioRiskLimits(max_single_instrument_weight=1.0),
        vol_target_overlay={
            "enabled": True,
            "target_vol": 0.10,
            "defensive_code": "511010.SH",
        },
    )
    inst = pd.DataFrame({"security_code": ["510300.SH"], "delisting_date": [pd.NaT]})
    res = PortfolioAllocator(policy).aggregate(
        {("s1", "v1"): {"510300.SH": 1.0}},
        instrument_master=inst,
        realized_ann_vol=0.20,
        as_of_date=pd.Timestamp("2026-06-01"),
    )
    assert "511010.SH" not in res.target_weights
    assert abs(res.target_weights["510300.SH"] - 0.5) < 1e-9
    assert abs(res.cash_weight - 0.5) < 1e-9


def test_r9_pass2_meta_weights_preserve_max_weight_cap() -> None:
    from etf_strategy_admission.portfolio.aggregator import (
        SCHEMA_VERSION,
        PortfolioAllocator,
        PortfolioPolicy,
        PortfolioRiskLimits,
        StrategyWeightSpec,
    )

    policy = PortfolioPolicy(
        schema_version=SCHEMA_VERSION,
        portfolio_id="test_cap_preserve",
        allocation_mode="inv_vol",
        strategy_weights=(
            StrategyWeightSpec("s1", "v1", 0.5),
            StrategyWeightSpec("s2", "v1", 0.5),
        ),
        risk_limits=PortfolioRiskLimits(max_single_instrument_weight=1.0),
        meta_weighting={"lookback": 20, "min_history": 10, "min_weight": 0.1, "max_weight": 0.4},
    )
    rng = np.random.default_rng(7)
    strat_ret = pd.DataFrame(
        {
            "s1/v1": rng.normal(0.0, 0.005, 30),
            "s2/v1": rng.normal(0.0, 0.015, 30),
        }
    )
    res = PortfolioAllocator(policy).aggregate(
        {("s1", "v1"): {"510300.SH": 1.0}, ("s2", "v1"): {"510500.SH": 1.0}},
        strategy_returns_pit=strat_ret,
    )
    assert res.target_weights["510300.SH"] <= 0.4 + 1e-12
    assert res.target_weights["510500.SH"] <= 0.4 + 1e-12


def test_r9_pass2_accounting_invariants_reject_nan_and_dup_index_ca() -> None:
    from etf_strategy_admission.accounting.target_weight import (
        TargetWeightAccount,
        assert_accounting_invariants,
    )

    bad_daily = pd.DataFrame(
        {
            "nav": [float("nan")],
            "nav_open": [float("nan")],
            "nav_close": [float("nan")],
            "capital_usage": [float("nan")],
            "fill_ratio": [float("nan")],
            "cash_weight": [float("nan")],
            "cash_after": [float("nan")],
            "cash_before": [float("nan")],
        }
    )
    with pytest.raises(ValueError, match="non-finite"):
        assert_accounting_invariants(bad_daily)

    acc = TargetWeightAccount(capital_base=100_000.0)
    acc.holdings["510300.SH"] = 1000.0
    acc.last_prices["510300.SH"] = 4.0
    ca = pd.DataFrame(
        {
            "security_code": ["510300.SH", "510300.SH"],
            "ex_date": [pd.Timestamp("2026-05-05"), pd.Timestamp("2026-05-05")],
            "action_type": ["cash_dividend", "cash_dividend"],
            "cash_per_share": [0.10, 0.10],
            "split_ratio": [1.0, 1.0],
        },
        index=[0, 0],
    )
    div_cash = acc.apply_corporate_actions(pd.Timestamp("2026-05-05"), ca)
    assert abs(div_cash - 100.0) < 1e-9
    assert abs(acc.cash - (100_000.0 + 100.0)) < 1e-9


def test_r9_pass2_verify_manifest_rejects_null_columns_and_dates(tmp_path: Path) -> None:
    import yaml

    bdir = tmp_path / "bundle_null"
    bdir.mkdir()
    pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "name": ["HS300"],
            "asset_type": ["etf"],
            "sleeve": ["broad_style"],
            "tracking_index_id": ["000300.SH"],
            "clone_group_id": ["hs300"],
            "listing_date": [pd.Timestamp("2015-01-01")],
            "is_cross_border": [False],
            "price_limit_pct": [0.10],
            "settlement_cycle": ["T+1"],
            "lot_size": [100],
            "active_flag": [True],
        }
    ).to_parquet(bdir / "instrument_master.parquet", index=False)
    pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "trade_date": [pd.Timestamp("2026-01-05")],
            "open": [4.0],
            "high": [4.1],
            "low": [3.9],
            "close": [4.05],
            "volume": [1000.0],
            "amount": [4050.0],
        }
    ).to_parquet(bdir / "etf_market_daily.parquet", index=False)
    pd.DataFrame({"trade_date": [pd.Timestamp("2026-01-05")], "is_open": [True]}).to_parquet(
        bdir / "trading_calendar.parquet", index=False
    )

    manifest_path = write_bundle_manifest(bdir, price_basis="raw_with_adj_factor")
    raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    for entry in raw["tables"]:
        if entry["logical_name"] == "etf_market_daily":
            entry["columns"] = None
            entry["date_min"] = None
            entry["date_max"] = None
    manifest_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

    report = verify_bundle_manifest(bdir)
    assert report["status"] == "BLOCK"
    assert any("columns" in msg for msg in report["issues"])
    assert any("date_min" in msg for msg in report["issues"])


def test_r9_pass2_multiplicative_adj_handles_suspended_ex_date_and_strict_ca() -> None:
    from etf_strategy_admission.data.fetchers.failover import (
        compute_multiplicative_adj_factor,
        fetch_dual_basis_daily,
    )

    df = pd.DataFrame(
        {
            "security_code": ["510300.SH", "510300.SH", "510300.SH"],
            "trade_date": [
                pd.Timestamp("2026-01-05"),
                pd.Timestamp("2026-01-08"),  # suspended on 2026-01-06 & 07
                pd.Timestamp("2026-01-09"),
            ],
            "close": [4.0, 2.0, 2.02],
        }
    )
    ca = pd.DataFrame(
        {
            "security_code": ["510300.sh"],
            "ex_date": [pd.Timestamp("2026-01-06")],
            "action_type": ["split"],
            "split_ratio": [2.0],
            "cash_dividend_per_share": [0.0],
        }
    )
    out = compute_multiplicative_adj_factor(df, ca)
    assert abs(float(out["adj_factor"].iloc[0]) - 1.0) < 1e-9
    assert abs(float(out["adj_factor"].iloc[1]) - 2.0) < 1e-9
    assert abs(float(out["adj_factor"].iloc[2]) - 2.0) < 1e-9

    class _StubFailover:
        def fetch_etf_daily(
            self, security_code: str, start: str, end: str, *, adj: str = "raw", **kwargs: object
        ) -> object:
            from etf_strategy_admission.data.fetchers.base import FetchResult

            return FetchResult(
                frame=pd.DataFrame(
                    {
                        "security_code": [security_code, security_code],
                        "trade_date": [pd.Timestamp("2026-01-05"), pd.Timestamp("2026-01-06")],
                        "close": [4.0, 4.1],
                    }
                ),
                source="stub",
            )

    with pytest.raises(
        ValueError, match="use_multiplicative_adj requires explicit corporate_actions"
    ):
        fetch_dual_basis_daily(
            _StubFailover(),  # type: ignore[arg-type]
            "510300.SH",
            "2026-01-05",
            "2026-01-06",
            use_multiplicative_adj=True,
            corporate_actions=None,
        )


def test_r9_pass2_workflows_do_not_stage_dangling_pointer_on_failure() -> None:
    for name in (
        "paper-combo-a-core-def.yml",
        "paper-combo-b-balanced-6.yml",
        "paper-combo-c-alpha-div.yml",
    ):
        text = (REPO_ROOT / ".github/workflows" / name).read_text(encoding="utf-8")
        assert "git rebase --autostash" in text
        assert "git rebase --abort" in text
        assert "for p in reports state/jobs;" in text
        assert "for p in reports jobs books current_bundle.txt;" not in text
