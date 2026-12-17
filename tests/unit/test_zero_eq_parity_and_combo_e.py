"""Unit tests for etf_zero_eq_defensive_parity strategy and COMBO E institutionalization."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import yaml

from etf_strategy_admission.daily_paper import load_daily_config
from etf_strategy_admission.strategy_api import StrategyRequest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_strategy_module():
    path = (
        REPO_ROOT
        / "strategies/etf_zero_eq_defensive_parity/etf_zero_eq_defensive_parity.py"
    )
    spec = importlib.util.spec_from_file_location("etf_zero_eq_defensive_parity", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_mock_request(
    prices_df: pd.DataFrame,
    universe_df: pd.DataFrame,
    signal_config: dict[str, object],
) -> StrategyRequest:
    data = SimpleNamespace(
        universe=lambda: universe_df.copy(),
        history=lambda codes, fields=None: prices_df[
            prices_df["security_code"].isin(codes)
        ].copy(),
    )
    runtime = SimpleNamespace(
        strategy_id="etf_zero_eq_defensive_parity",
        strategy_version="v1",
        profile_id="zero_eq_def_5etf_v1",
        runtime_spec_hash="test_hash",
        max_single_etf_weight=1.0,
        signal_config=signal_config,
        risk_budget={},
        rebalance_config={"frequency": "monthly"},
    )
    context = SimpleNamespace(
        as_of_date=pd.Timestamp("2025-06-30").date(),
        effective_from=pd.Timestamp("2025-07-01").date(),
        known_cutoff=pd.Timestamp("2025-06-30 15:00:00+08:00"),
        decision_at=pd.Timestamp("2025-06-30 15:05:00+08:00"),
        data_snapshot_id="test_snap",
        decision_time="T_close",
        run_id="test_run",
        mode="backtest",
    )
    return SimpleNamespace(
        data=data,
        runtime=runtime,
        context=context,
    )  # type: ignore[return-value]


def test_zero_eq_defensive_parity_filters_assets_and_weights_inverse_vol() -> None:
    mod = _load_strategy_module()
    dates = pd.bdate_range("2025-01-02", periods=70)
    rng = np.random.default_rng(7)
    rows: list[dict[str, object]] = []
    # 511010.SH: low vol, slightly below MA (should STILL be active as anchor)
    p_anchor = np.linspace(105.0, 100.0, len(dates)) + rng.normal(0, 0.05, len(dates))
    # 518880.SH: uptrend above MA, moderate vol -> active
    p_gold = np.linspace(4.0, 5.2, len(dates)) + rng.normal(0, 0.03, len(dates))
    # 159985.SZ: downtrend below MA -> excluded
    p_soy = np.linspace(2.2, 1.5, len(dates)) + rng.normal(0, 0.02, len(dates))
    # 510300.SH: equity ETF NOT in asset_codes -> excluded even if uptrend
    p_eq = np.linspace(3.0, 4.5, len(dates))

    for code, arr in [
        ("511010.SH", p_anchor),
        ("518880.SH", p_gold),
        ("159985.SZ", p_soy),
        ("510300.SH", p_eq),
    ]:
        for dt, c in zip(dates, arr, strict=True):
            rows.append({"trade_date": dt, "security_code": code, "close": float(c)})

    universe = pd.DataFrame(
        [
            {
                "security_code": "511010.SH",
                "sleeve": "defensive",
                "tracking_index_id": "IDX_5Y_CGB",
                "clone_group_id": "CG_5Y_CGB",
            },
            {
                "security_code": "518880.SH",
                "sleeve": "commodity",
                "tracking_index_id": "IDX_GOLD",
                "clone_group_id": "CG_GOLD",
            },
            {
                "security_code": "159985.SZ",
                "sleeve": "commodity",
                "tracking_index_id": "IDX_SOY",
                "clone_group_id": "CG_SOY",
            },
            {
                "security_code": "510300.SH",
                "sleeve": "core_equity",
                "tracking_index_id": "IDX_CSI300",
                "clone_group_id": "CG_CSI300",
            },
        ]
    )
    req = _make_mock_request(
        pd.DataFrame(rows),
        universe,
        {
            "trend_window": 40,
            "vol_window": 40,
            "vol_floor": 0.03,
            "anchor_security_code": "511010.SH",
            "asset_codes": ["511010.SH", "518880.SH", "159985.SZ"],
        },
    )
    res = mod.generate_intent(req)
    assert res.status == "READY"
    df = res.intents
    selected = set(df["security_code"].tolist())
    assert selected == {"511010.SH", "518880.SH"}
    assert "510300.SH" not in selected
    assert "159985.SZ" not in selected
    assert abs(float(df["target_weight"].sum()) - 1.0) < 1e-9
    # Lower-vol anchor should get higher weight than higher-vol gold
    w_map = dict(zip(df["security_code"], df["target_weight"], strict=True))
    assert w_map["511010.SH"] > w_map["518880.SH"]


def test_combo_e_configs_universe_workflow_and_release_integrity() -> None:
    # 1. Daily paper config & portfolio policy
    cfg = load_daily_config(REPO_ROOT / "config/daily_paper_combo_g.yaml")
    assert cfg.book_id == "combo_g_zero_eq_all_weather_4_paper_v1"
    assert abs(sum(s.allocation for s in cfg.strategies) - 1.0) < 1e-9
    strategy_ids = [s.strategy_id for s in cfg.strategies]
    assert "etf_zero_eq_defensive_parity" in strategy_ids

    pol = yaml.safe_load(
        (REPO_ROOT / "config/portfolio_policy_combo_g.yaml").read_text(encoding="utf-8")
    )
    assert pol["portfolio_id"] == "combo_g_zero_eq_all_weather_4_v1"
    assert abs(sum(float(item["weight"]) for item in pol["strategy_weights"]) - 1.0) < 1e-9

    # 2. Universe membership registration
    uni = yaml.safe_load(
        (REPO_ROOT / "config/universe_memberships.yaml").read_text(encoding="utf-8")
    )
    assert "zero_eq_defensive_pool" in uni["universes"]
    assert set(uni["universes"]["zero_eq_defensive_pool"]["tradable_codes"]) == {
        "511010.SH",
        "511260.SH",
        "518880.SH",
        "159985.SZ",
        "159980.SZ",
    }

    # 3. Workflow staggered cron & isolated state branch
    wf_e = yaml.safe_load(
        (
            REPO_ROOT / ".github/workflows/paper-combo-g-zero-eq-all-weather-4.yml"
        ).read_text(encoding="utf-8")
    )
    wf_d = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/paper-combo-f-all-weather-5.yml").read_text(
            encoding="utf-8"
        )
    )
    on_e = wf_e.get("on", wf_e.get(True))
    on_d = wf_d.get("on", wf_d.get(True))
    cron_e = on_e["schedule"][0]["cron"]
    cron_d = on_d["schedule"][0]["cron"]
    assert cron_e != cron_d
    assert wf_e["env"]["STATE_BRANCH"] == "paper-state/combo-g-zero-eq-all-weather-4"
    assert wf_e["env"]["CONFIG_REL"] == "config/daily_paper_combo_g.yaml"

    # 4. Registered in release_integrity.py
    ri_path = REPO_ROOT / "tools/release_integrity.py"
    spec = importlib.util.spec_from_file_location("release_integrity", ri_path)
    assert spec is not None and spec.loader is not None
    ri_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ri_mod)
    cfg_names = [row[0] for row in ri_mod.CONFIG_SCHEMA_SPECS]
    assert "portfolio_policy_combo_g.yaml" in cfg_names
