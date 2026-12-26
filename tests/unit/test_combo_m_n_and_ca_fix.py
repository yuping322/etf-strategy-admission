"""Regression tests for additive-HFQ synthetic CA fix and COMBO M / N configs."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.daily_paper import load_daily_config
from etf_strategy_admission.portfolio.aggregator import load_portfolio_policy
from etf_strategy_admission.registry import discover_installed_strategy_registry
from etf_strategy_admission.runner import synthesize_missing_corporate_actions_from_adj_factor

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_synthetic_ca_skips_additive_hfq_drift_when_existing_ca_present() -> None:
    """With authoritative existing_ca, only missing major splits may be synthesized."""
    prices = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "trade_date": "2024-01-02",
                "close": 3.5,
                "adj_factor": 1.0,
            },
            {
                "security_code": "510300.SH",
                "trade_date": "2024-01-03",
                "close": 3.4,
                "adj_factor": 1.0005,
            },
            {
                "security_code": "510300.SH",
                "trade_date": "2024-01-04",
                "close": 3.6,
                "adj_factor": 1.0,
            },
            {
                "security_code": "510300.SH",
                "trade_date": "2024-01-05",
                "close": 3.2,
                "adj_factor": 1.012,
            },
            {
                "security_code": "510300.SH",
                "trade_date": "2024-01-08",
                "close": 3.5,
                "adj_factor": 0.99988,
            },
            {
                "security_code": "513100.SH",
                "trade_date": "2024-01-02",
                "close": 5.0,
                "adj_factor": 1.0,
            },
            {
                "security_code": "513100.SH",
                "trade_date": "2024-01-03",
                "close": 1.0,
                "adj_factor": 5.0,
            },
        ]
    )
    existing_ca = pd.DataFrame(
        [
            {
                "ex_date": pd.Timestamp("2024-01-02"),
                "security_code": "510880.SH",
                "action_type": "cash_dividend",
                "cash_per_share": 0.1,
                "split_ratio": 1.0,
            }
        ]
    )
    out = synthesize_missing_corporate_actions_from_adj_factor(
        prices, existing_ca, price_basis="raw_with_adj_factor"
    )
    assert out is not None
    assert len(out) == 2
    synth_row = out.iloc[1]
    assert synth_row["security_code"] == "513100.SH"
    assert synth_row["action_type"] == "split"
    assert abs(float(synth_row["split_ratio"]) - 5.0) < 1e-9


def test_synthetic_ca_fallback_when_existing_ca_empty() -> None:
    """When existing_ca is absent, ignore sub-1.5% drift and sub-20% downward jitter."""
    prices = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "trade_date": "2024-01-02",
                "close": 4.0,
                "adj_factor": 1.0,
            },
            # Small upward jitter (0.8%) -> ignored
            {
                "security_code": "510300.SH",
                "trade_date": "2024-01-03",
                "close": 3.9,
                "adj_factor": 1.008,
            },
            # Small downward jitter (-1.5%) -> never reverse_split
            {
                "security_code": "510300.SH",
                "trade_date": "2024-01-04",
                "close": 4.0,
                "adj_factor": 0.9929,
            },
            # Real dividend (+3.5% jump) -> synthesized as cash_dividend
            {
                "security_code": "510880.SH",
                "trade_date": "2024-01-02",
                "close": 3.0,
                "adj_factor": 1.0,
            },
            {
                "security_code": "510880.SH",
                "trade_date": "2024-01-03",
                "close": 2.9,
                "adj_factor": 1.035,
            },
            # Real split (5:1) -> synthesized as split
            {
                "security_code": "513100.SH",
                "trade_date": "2024-01-02",
                "close": 5.0,
                "adj_factor": 1.0,
            },
            {
                "security_code": "513100.SH",
                "trade_date": "2024-01-03",
                "close": 1.0,
                "adj_factor": 5.0,
            },
        ]
    )
    out = synthesize_missing_corporate_actions_from_adj_factor(
        prices, None, price_basis="raw_with_adj_factor"
    )
    assert out is not None and len(out) == 2
    by_code = {str(r["security_code"]): r for _, r in out.iterrows()}
    assert by_code["510880.SH"]["action_type"] == "cash_dividend"
    assert abs(float(by_code["510880.SH"]["cash_per_share"]) - 3.0 * (1.0 - 1.0 / 1.035)) < 1e-6
    assert by_code["513100.SH"]["action_type"] == "split"
    assert abs(float(by_code["513100.SH"]["split_ratio"]) - 5.0) < 1e-9


@pytest.mark.requires_strategy_lab
def test_combo_m_and_n_configs_and_profiles_valid() -> None:
    """COMBO M/N/O/P must load cleanly, exclude fear_greed, sum to 1.0, and resolve profiles."""
    registry = discover_installed_strategy_registry(pd.DataFrame())
    specs = [
        ("m", "combo_m_core_steady_4_v1", "combo_m_core_steady_4_paper_v1"),
        ("n", "combo_n_core_growth_4_v1", "combo_n_core_growth_4_paper_v1"),
        ("o", "combo_o_core_steady_macd_4_v1", "combo_o_core_steady_macd_4_paper_v1"),
        ("p", "combo_p_core_growth_pure3_v1", "combo_p_core_growth_pure3_paper_v1"),
    ]
    for letter, expected_pid, expected_bid in specs:
        policy = load_portfolio_policy(REPO_ROOT / f"config/portfolio_policy_combo_{letter}.yaml")
        cfg = load_daily_config(REPO_ROOT / f"config/daily_paper_combo_{letter}.yaml")
        assert policy.portfolio_id == expected_pid
        assert cfg.book_id == expected_bid
        assert policy.risk_limits.exempt_defensive_from_concentration_caps is True
        assert abs(sum(s.weight for s in policy.strategy_weights) - 1.0) < 1e-9
        assert abs(sum(s.allocation for s in cfg.strategies) - 1.0) < 1e-9
        strategy_ids = {s.strategy_id for s in cfg.strategies}
        assert "etf_contrarian_fear_greed" not in strategy_ids
        assert strategy_ids == {s.strategy_id for s in policy.strategy_weights}
        for s in cfg.strategies:
            assert s.enabled and s.required
            entry = registry.resolve(s.strategy_id, s.version)
            assert s.profile_id in (entry.profile_paths or {})


def test_combo_m_and_n_workflows_pinned_and_staggered() -> None:
    """COMBO M and N workflows must pin release tags/SHAs, sync NAV, and keep unique crons."""
    import yaml

    wf_specs = [
        (
            "paper-combo-m-core-steady-4.yml",
            "paper-combo-m-core-steady-4-r1",
            "config/daily_paper_combo_m.yaml",
            "paper-state/combo-m-core-steady-4",
            "44 10 * * 1-5",
        ),
        (
            "paper-combo-n-core-growth-4.yml",
            "paper-combo-n-core-growth-4-r1",
            "config/daily_paper_combo_n.yaml",
            "paper-state/combo-n-core-growth-4",
            "49 10 * * 1-5",
        ),
        (
            "paper-combo-o-core-steady-macd-4.yml",
            "paper-combo-o-core-steady-macd-4-r1",
            "config/daily_paper_combo_o.yaml",
            "paper-state/combo-o-core-steady-macd-4",
            "54 10 * * 1-5",
        ),
        (
            "paper-combo-p-core-growth-pure3.yml",
            "paper-combo-p-core-growth-pure3-r1",
            "config/daily_paper_combo_p.yaml",
            "paper-state/combo-p-core-growth-pure3",
            "59 10 * * 1-5",
        ),
        (
            "paper-combo-q-ortho-def30.yml",
            "paper-combo-q-ortho-def30-r1",
            "config/daily_paper_combo_q.yaml",
            "paper-state/combo-q-ortho-def30",
            "4 11 * * 1-5",
        ),
        (
            "paper-combo-r-ortho-def30-vcap.yml",
            "paper-combo-r-ortho-def30-vcap-r1",
            "config/daily_paper_combo_r.yaml",
            "paper-state/combo-r-ortho-def30-vcap",
            "9 11 * * 1-5",
        ),
    ]
    for fname, tag, cfg_rel, branch, cron in wf_specs:
        path = REPO_ROOT / ".github" / "workflows" / fname
        assert path.exists(), f"missing workflow {fname}"
        text = path.read_text(encoding="utf-8")
        doc = yaml.safe_load(text)
        on_block = doc.get("on") or doc.get(True)
        assert on_block["schedule"][0]["cron"] == cron
        assert doc["env"]["CODE_VERSION_TAG"] == tag
        assert len(doc["env"]["CODE_VERSION_SHA"]) == 40
        assert doc["env"]["CONFIG_REL"] == cfg_rel
        assert doc["env"]["STATE_BRANCH"] == branch
        assert "--sync-nav" in text
        assert "ETF_ADMISSION_NAV_UNIVERSE: global_offensive_4etf_pool" in text

    all_wfs = sorted((REPO_ROOT / ".github" / "workflows").glob("paper-combo-*.yml"))
    all_cfgs = {f"config/{p.name}" for p in (REPO_ROOT / "config").glob("daily_paper_combo_*.yaml")}
    wf_cfgs = {yaml.safe_load(p.read_text(encoding="utf-8"))["env"]["CONFIG_REL"] for p in all_wfs}
    assert wf_cfgs == all_cfgs
    minutes = [
        int(
            (
                yaml.safe_load(p.read_text(encoding="utf-8")).get("on")
                or yaml.safe_load(p.read_text(encoding="utf-8"))[True]
            )["schedule"][0]["cron"].split()[0]
        )
        for p in all_wfs
    ]
    assert len(set(minutes)) == len(minutes)
