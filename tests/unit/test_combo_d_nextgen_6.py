"""Config, workflow, and end-to-end daily paper execution tests for COMBO D (combo_d_nextgen_6)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from etf_strategy_admission.daily_paper import load_daily_config, run_daily_paper
from etf_strategy_admission.data.bundle import write_bundle_manifest
from etf_strategy_admission.data.fetchers.base import (
    load_instrument_catalog,
    resolve_universe_symbols,
)
from etf_strategy_admission.data.parquet_provider import ParquetETFProvider
from etf_strategy_admission.portfolio.aggregator import load_portfolio_policy
from etf_strategy_admission.runner_support import fixture_registry

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.requires_strategy_lab
def test_combo_d_config_policy_and_orthogonality_with_combos_a_b_c() -> None:
    daily_path = REPO_ROOT / "config" / "daily_paper_combo_d.yaml"
    policy_path = REPO_ROOT / "config" / "portfolio_policy_combo_d.yaml"
    assert daily_path.exists()
    assert policy_path.exists()

    cfg = load_daily_config(daily_path)
    policy = load_portfolio_policy(policy_path)
    registry = fixture_registry(REPO_ROOT)

    assert cfg.book_id == "combo_d_nextgen_6_paper_v1"
    assert policy.portfolio_id == "combo_d_nextgen_6_v1"
    assert len(cfg.strategies) == 6
    assert sum(s.allocation for s in cfg.strategies) == pytest.approx(1.0, abs=1e-9)
    assert sum(w.weight for w in policy.strategy_weights) == pytest.approx(1.0, abs=1e-9)

    combo_d_ids = {s.strategy_id for s in cfg.strategies}
    policy_ids = {w.strategy_id for w in policy.strategy_weights}
    assert combo_d_ids == policy_ids

    # Every strategy & profile in COMBO D must resolve cleanly in the formal registry
    for s in cfg.strategies:
        entry = registry.resolve(s.strategy_id, s.version)
        p_path = entry.profile_path(s.profile_id)
        assert p_path is not None and p_path.exists()

    # Zero strategy overlap with legacy COMBO A/B/C
    legacy_ids: set[str] = set()
    for legacy_name in (
        "daily_paper_combo_a.yaml",
        "daily_paper_combo_b.yaml",
        "daily_paper_combo_c.yaml",
    ):
        legacy_cfg = load_daily_config(REPO_ROOT / "config" / legacy_name)
        legacy_ids.update(s.strategy_id for s in legacy_cfg.strategies)
    assert combo_d_ids.isdisjoint(legacy_ids)


def test_combo_d_workflow_staggered_cron_and_secrets() -> None:
    wf_dir = REPO_ROOT / ".github" / "workflows"
    wf_d = wf_dir / "paper-combo-d-nextgen-6.yml"
    assert wf_d.exists()
    raw = wf_d.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    on_block = doc.get("on") or doc.get(True)
    assert isinstance(on_block, dict)
    assert "push" not in on_block
    cron_d = on_block["schedule"][0]["cron"]
    assert cron_d == "58 9 * * 1-5"

    # Verify distinct minute from A/B/C
    all_crons = {cron_d}
    for name in (
        "paper-combo-a-core-def.yml",
        "paper-combo-b-balanced-6.yml",
        "paper-combo-c-alpha-div.yml",
    ):
        other = yaml.safe_load((wf_dir / name).read_text(encoding="utf-8"))
        other_on = other.get("on") or other.get(True)
        all_crons.add(other_on["schedule"][0]["cron"])
    assert len(all_crons) == 4

    env = doc["env"]
    assert env["COMBO_NAME"] == "combo_d_nextgen_6"
    assert env["CONFIG_REL"] == "config/daily_paper_combo_d.yaml"
    assert env["STATE_BRANCH"] == "paper-state/combo-d-nextgen-6"
    assert "secrets.ETF_ADMISSION_DINGTALK_SECRET" in raw
    assert "secrets.ETF_ADMISSION_TELEGRAM_CHAT_ID" in raw
    assert "if: failure()" in raw


@pytest.mark.requires_strategy_lab
def test_combo_d_end_to_end_daily_paper_run_on_synthetic_pit_bundle(tmp_path: Path) -> None:
    """Run all 6 COMBO D strategies + portfolio aggregation end-to-end through run_daily_paper."""
    plan = resolve_universe_symbols(REPO_ROOT / "config" / "universe_memberships.yaml")
    catalog = load_instrument_catalog(REPO_ROOT / "config" / "instrument_catalog.yaml")
    codes = sorted(plan.tradable_codes)
    dates = pd.bdate_range("2025-07-01", periods=160)

    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(202612)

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
    for idx, code in enumerate(codes):
        if code.startswith("511"):
            drift, vol = 0.00012, 0.0010
        elif idx % 3 == 0:
            drift, vol = 0.0009, 0.009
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
    pd.DataFrame(mkt_rows).to_parquet(bundle_dir / "etf_market_daily.parquet", index=False)
    write_bundle_manifest(
        bundle_dir, bundle_id="combo_d_e2e_bundle", price_basis="raw_with_adj_factor"
    )

    # Point state/reports to tmp_path while loading the real COMBO D config & policy
    raw_cfg = yaml.safe_load(
        (REPO_ROOT / "config" / "daily_paper_combo_d.yaml").read_text(encoding="utf-8")
    )
    raw_cfg["paths"]["state"] = str(tmp_path / "combo_d_state")
    raw_cfg["paths"]["reports"] = str(tmp_path / "combo_d_reports")
    raw_cfg["paths"]["universe_memberships"] = str(
        REPO_ROOT / "config" / "universe_memberships.yaml"
    )
    raw_cfg["portfolio_policy"] = str(REPO_ROOT / "config" / "portfolio_policy_combo_d.yaml")
    tmp_cfg_path = tmp_path / "daily_paper_combo_d_tmp.yaml"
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
    assert len(result["strategies"]) == 6
    for strat_res in result["strategies"]:
        assert strat_res["phase"] == "T_PLANNED"
        assert strat_res["status"] == "PASS"
