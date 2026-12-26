"""Config, workflow, manifest-refresh, and E2E daily paper tests for COMBO E."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from etf_strategy_admission.daily_paper import load_daily_config, run_daily_paper
from etf_strategy_admission.data.bundle import verify_bundle_manifest, write_bundle_manifest
from etf_strategy_admission.data.fetchers.base import (
    load_instrument_catalog,
    resolve_universe_symbols,
)
from etf_strategy_admission.data.parquet_provider import ParquetETFProvider
from etf_strategy_admission.portfolio.aggregator import load_portfolio_policy
from etf_strategy_admission.runner_support import fixture_registry

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.requires_strategy_lab
def test_combo_e_config_policy_and_registry_resolution() -> None:
    daily_path = REPO_ROOT / "config" / "daily_paper_combo_e.yaml"
    policy_path = REPO_ROOT / "config" / "portfolio_policy_combo_e.yaml"
    assert daily_path.exists()
    assert policy_path.exists()

    cfg = load_daily_config(daily_path)
    policy = load_portfolio_policy(policy_path)
    registry = fixture_registry(REPO_ROOT)

    assert cfg.book_id == "combo_e_macro_qdii_5_paper_v1"
    assert policy.portfolio_id == "combo_e_macro_qdii_5_v1"
    assert len(cfg.strategies) == 5
    assert sum(s.allocation for s in cfg.strategies) == pytest.approx(1.0, abs=1e-9)
    assert sum(w.weight for w in policy.strategy_weights) == pytest.approx(1.0, abs=1e-9)

    ids = {s.strategy_id for s in cfg.strategies}
    assert ids == {w.strategy_id for w in policy.strategy_weights}
    assert {
        "etf_macro_rate_timing",
        "etf_erp_risk_parity",
        "etf_qdii_premium_guard",
        "etf_hrp_global",
        "etf_commodity_cta",
    } == ids

    for s in cfg.strategies:
        entry = registry.resolve(s.strategy_id, s.version)
        p_path = entry.profile_path(s.profile_id)
        assert p_path is not None and p_path.exists()


def test_combo_e_workflow_staggered_cron_and_sync_flags() -> None:
    wf_dir = REPO_ROOT / ".github" / "workflows"
    wf_e = wf_dir / "paper-combo-e-macro-qdii-5.yml"
    assert wf_e.exists()
    raw = wf_e.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    on_block = doc.get("on") or doc.get(True)
    assert isinstance(on_block, dict)
    assert "push" not in on_block
    cron_e = on_block["schedule"][0]["cron"]
    assert cron_e == "3 10 * * 1-5"

    # All 5 combos (A, B, C, D, E) must run on distinct cron schedules
    all_crons = {cron_e}
    for name in (
        "paper-combo-a-core-def.yml",
        "paper-combo-b-balanced-6.yml",
        "paper-combo-c-alpha-div.yml",
        "paper-combo-d-nextgen-6.yml",
    ):
        other = yaml.safe_load((wf_dir / name).read_text(encoding="utf-8"))
        other_on = other.get("on") or other.get(True)
        all_crons.add(other_on["schedule"][0]["cron"])
    assert len(all_crons) == 5

    env = doc["env"]
    assert env["COMBO_NAME"] == "combo_e_macro_qdii_5"
    assert env["CONFIG_REL"] == "config/daily_paper_combo_e.yaml"
    assert env["STATE_BRANCH"] == "paper-state/combo-e-macro-qdii-5"
    assert "--sync-macro" in raw
    assert "--sync-nav" in raw
    assert "secrets.ETF_ADMISSION_DINGTALK_SECRET" in raw
    assert "secrets.ETF_ADMISSION_TELEGRAM_CHAT_ID" in raw
    assert "if: failure()" in raw


@pytest.mark.requires_strategy_lab
def test_combo_e_end_to_end_daily_paper_run_with_macro_and_nav_datasets(tmp_path: Path) -> None:
    """Run all 5 COMBO E strategies (Macro Rate, ERP, QDII, HRP, Commodity CTA) end-to-end."""
    plan = resolve_universe_symbols(REPO_ROOT / "config" / "universe_memberships.yaml")
    catalog = load_instrument_catalog(REPO_ROOT / "config" / "instrument_catalog.yaml")
    codes = sorted(plan.tradable_codes)
    # 270 sessions satisfy ERP's 241-session valuation and QDII's 65-session NAV windows
    dates = pd.bdate_range("2025-01-02", periods=270)

    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(20261217)

    inst_rows = []
    for idx, code in enumerate(codes):
        meta = catalog.entries[code]
        inst_rows.append(
            {
                "security_code": code,
                "listing_date": meta.listing_date or "2015-01-01",
                "delisting_date": pd.NaT,
                "asset_type": meta.asset_type,
                "sleeve": meta.sleeve,
                "tracking_index_id": meta.underlying_market_id or f"IDX_{idx}",
                "clone_group_id": meta.clone_group_id,
                "settlement_cycle": meta.settlement_cycle,
                "cross_border": meta.cross_border,
                "cash_equivalent": meta.cash_equivalent,
                "product_type": meta.product_type,
                "sector": meta.sector,
                "effective_from": pd.Timestamp("2015-01-01"),
                "effective_to": pd.Timestamp("2099-12-31"),
            }
        )
    pd.DataFrame(inst_rows).to_parquet(bundle_dir / "instrument_master.parquet", index=False)

    mkt_rows = []
    nav_rows = []
    for idx, code in enumerate(codes):
        if code.startswith("511"):
            drift, vol = 0.00012, 0.0010
        elif idx % 3 == 0:
            drift, vol = 0.0008, 0.009
        else:
            drift, vol = 0.0003, 0.012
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
                    "high": c * 1.007,
                    "low": c * 0.993,
                    "close": c,
                    "volume": 2_000_000.0,
                    "amount": 200_000_000.0,
                    "adj_factor": 1.0,
                    "paused": False,
                    "known_at": known_ts,
                }
            )
            if code.startswith("513"):
                prem = (
                    -0.012
                    if (idx % 2 == 0 and j >= len(dates) - 10)
                    else (0.004 + float(rng.normal(0.0, 0.003)))
                )
                nav_rows.append(
                    {
                        "trade_date": dt,
                        "security_code": code,
                        "nav": c / (1.0 + prem),
                        "iopv": c / (1.0 + prem),
                        "known_at": known_ts,
                    }
                )
    pd.DataFrame(mkt_rows).to_parquet(bundle_dir / "etf_market_daily.parquet", index=False)
    pd.DataFrame(nav_rows).to_parquet(bundle_dir / "nav_iopv.parquet", index=False)

    # Write macro_bond_yield & index_valuation tables and verify manifest integrity
    y_rows = []
    v_rows = []
    for j, dt in enumerate(dates):
        known_ts = pd.Timestamp(f"{dt.date().isoformat()} 16:00:00+08:00")
        y_rows.append(
            {
                "trade_date": dt,
                "cn_10y": 2.45 - 0.0012 * j + float(rng.normal(0.0, 0.02)),
                "us_10y": 4.25 - 0.0008 * j + float(rng.normal(0.0, 0.03)),
                "known_at": known_ts,
            }
        )
        v_rows.append(
            {
                "trade_date": dt,
                "index_code": "000300.SH",
                "pe_ttm": float(
                    max(7.0, 12.2 + 0.6 * np.sin(j / 25.0) + float(rng.normal(0.0, 0.2)))
                ),
                "known_at": known_ts,
            }
        )
    pd.DataFrame(y_rows).to_parquet(bundle_dir / "macro_bond_yield.parquet", index=False)
    pd.DataFrame(v_rows).to_parquet(bundle_dir / "index_valuation.parquet", index=False)

    write_bundle_manifest(
        bundle_dir, bundle_id="combo_e_e2e_bundle", price_basis="raw_with_adj_factor"
    )
    manifest_receipt = verify_bundle_manifest(bundle_dir)
    assert manifest_receipt["status"] == "PASS"
    manifest_raw = yaml.safe_load((bundle_dir / "bundle_manifest.yaml").read_text(encoding="utf-8"))
    table_names = {entry["logical_name"] for entry in manifest_raw["tables"]}
    assert {"macro_bond_yield", "index_valuation", "nav_iopv"}.issubset(table_names)

    raw_cfg = yaml.safe_load(
        (REPO_ROOT / "config" / "daily_paper_combo_e.yaml").read_text(encoding="utf-8")
    )
    raw_cfg["paths"]["state"] = str(tmp_path / "combo_e_state")
    raw_cfg["paths"]["reports"] = str(tmp_path / "combo_e_reports")
    raw_cfg["paths"]["universe_memberships"] = str(
        REPO_ROOT / "config" / "universe_memberships.yaml"
    )
    raw_cfg["portfolio_policy"] = str(REPO_ROOT / "config" / "portfolio_policy_combo_e.yaml")
    tmp_cfg_path = tmp_path / "daily_paper_combo_e_tmp.yaml"
    tmp_cfg_path.write_text(yaml.safe_dump(raw_cfg, sort_keys=False), encoding="utf-8")

    cfg = load_daily_config(tmp_cfg_path)
    provider = ParquetETFProvider(bundle_dir)
    from etf_strategy_admission.registry import discover_installed_strategy_registry

    registry = discover_installed_strategy_registry(provider.instrument_master())

    target_date = dates[-1].date().isoformat()
    result = run_daily_paper(
        cfg,
        provider=provider,
        registry=registry,
        target_date=target_date,
    )
    assert result["status"] == "PASS"
    assert len(result["strategies"]) == 5
    for strat_res in result["strategies"]:
        assert strat_res["phase"] == "T_PLANNED"
        assert strat_res["status"] == "PASS"
