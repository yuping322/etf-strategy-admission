"""Unit tests for v2.5.1 hardening, Tier-2 COMBO H, and Tier-3 COMBO I."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from etf_strategy_admission.accounting.target_weight import assert_accounting_invariants
from etf_strategy_admission.portfolio.aggregator import (
    PortfolioAllocator,
    PortfolioPolicy,
    PortfolioRiskLimits,
    StrategyWeightSpec,
    load_portfolio_policy,
)
from etf_strategy_admission.runner import synthesize_missing_corporate_actions_from_adj_factor

ROOT = Path(__file__).resolve().parents[2]


def test_float64_ulp_scaled_cash_conservation_at_high_nav() -> None:
    """High-NAV float64 2-ULP drift (~1.86e-9 at 6.5M) must not false-positive."""
    daily = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2025-01-02"),
                "nav": 6_499_900.0,
                "nav_close": 6_499_900.0,
                "capital_usage": 0.99986,
                "fill_ratio": 1.0,
                "cash_before": 6_500_000.0,
                "sell_notional": 0.0,
                "buy_notional": 6_499_000.0,
                "explicit_fees": 100.0,
                "dividends": 0.0,
                "other_cash_flow": 0.0,
                "cash_after": 900.0 + 1.86e-9,
            }
        ]
    )
    assert_accounting_invariants(daily=daily, tolerance=1e-9)

    bad_daily = daily.copy()
    bad_daily["cash_after"] = 901.0
    with pytest.raises(ValueError, match="cash conservation invariant violated"):
        assert_accounting_invariants(daily=bad_daily, tolerance=1e-9)


def test_synthesize_missing_corporate_actions_from_adj_factor_split_and_no_double_count() -> None:
    prices = pd.DataFrame(
        [
            {
                "security_code": "513100.SH",
                "trade_date": "2022-01-13",
                "close": 5.0,
                "adj_factor": 1.0,
            },
            {
                "security_code": "513100.SH",
                "trade_date": "2022-01-14",
                "close": 1.0,
                "adj_factor": 5.0,
            },
            {
                "security_code": "510880.SH",
                "trade_date": "2022-01-13",
                "close": 3.0,
                "adj_factor": 1.0,
            },
            {
                "security_code": "510880.SH",
                "trade_date": "2022-01-14",
                "close": 2.9,
                "adj_factor": 1.0344827586,
            },
        ]
    )
    synth = synthesize_missing_corporate_actions_from_adj_factor(prices, None)
    assert synth is not None and len(synth) == 2
    split_row = synth[synth["security_code"] == "513100.SH"].iloc[0]
    assert split_row["action_type"] == "split"
    assert abs(float(split_row["split_ratio"]) - 5.0) < 1e-6

    div_row = synth[synth["security_code"] == "510880.SH"].iloc[0]
    assert div_row["action_type"] == "cash_dividend"
    assert abs(float(div_row["cash_per_share"]) - 0.1) < 1e-3

    # Passing already-present rows must not double-count
    again = synthesize_missing_corporate_actions_from_adj_factor(prices, synth)
    assert again is not None and len(again) == 2


def test_exempt_defensive_from_concentration_caps_preserves_risky_caps() -> None:
    instruments = pd.DataFrame(
        [
            {
                "security_code": "511010.SH",
                "product_type": "bond",
                "sleeve": "defensive",
                "sector": "government_bond",
                "clone_group_id": "TREASURY_5Y",
                "cash_equivalent": False,
                "cross_border": False,
            },
            {
                "security_code": "511260.SH",
                "product_type": "bond",
                "sleeve": "defensive",
                "sector": "government_bond",
                "clone_group_id": "TREASURY_10Y",
                "cash_equivalent": False,
                "cross_border": False,
            },
            {
                "security_code": "513100.SH",
                "product_type": "cross_border",
                "sleeve": "diversifier",
                "sector": "us_tech",
                "clone_group_id": "NASDAQ100",
                "cash_equivalent": False,
                "cross_border": True,
            },
        ]
    )
    targets = {("s1", "v1"): {"511010.SH": 0.65, "511260.SH": 0.25, "513100.SH": 0.10}}

    legacy = PortfolioPolicy(
        schema_version="portfolio_policy/1.0",
        portfolio_id="legacy_test",
        allocation_mode="static_weight",
        strategy_weights=(StrategyWeightSpec("s1", "v1", 1.0),),
        risk_limits=PortfolioRiskLimits(
            max_gross_exposure=1.0,
            max_single_instrument_weight=0.45,
            max_sector_weight=0.65,
            max_clone_group_weight=0.50,
            min_cash_buffer=0.0,
            exempt_defensive_from_concentration_caps=False,
        ),
    )
    assert PortfolioAllocator(legacy).aggregate(targets, instruments).status == "CAPPED"

    exempt = PortfolioPolicy(
        schema_version="portfolio_policy/1.0",
        portfolio_id="exempt_test",
        allocation_mode="static_weight",
        strategy_weights=(StrategyWeightSpec("s1", "v1", 1.0),),
        risk_limits=PortfolioRiskLimits(
            max_gross_exposure=1.0,
            max_single_instrument_weight=0.45,
            max_sector_weight=0.65,
            max_clone_group_weight=0.50,
            min_cash_buffer=0.0,
            exempt_defensive_from_concentration_caps=True,
        ),
    )
    res_ok = PortfolioAllocator(exempt).aggregate(targets, instruments)
    assert res_ok.status == "READY"
    assert len(res_ok.breaches) == 0
    assert abs(res_ok.target_weights["511010.SH"] - 0.65) < 1e-9

    res_risky = PortfolioAllocator(exempt).aggregate(
        {("s1", "v1"): {"513100.SH": 0.60, "511010.SH": 0.40}}, instruments
    )
    assert res_risky.status == "CAPPED"
    assert abs(res_risky.target_weights["513100.SH"] - 0.45) < 1e-9


def test_combo_f_g_h_i_configs_and_workflows_valid() -> None:
    for letter in ("f", "g", "h", "i"):
        pol = load_portfolio_policy(ROOT / "config" / f"portfolio_policy_combo_{letter}.yaml")
        assert pol.risk_limits.exempt_defensive_from_concentration_caps is True
        cfg_text = (ROOT / "config" / f"daily_paper_combo_{letter}.yaml").read_text(
            encoding="utf-8"
        )
        paper = yaml.safe_load(cfg_text)
        assert np.isclose(sum(s["allocation"] for s in paper["strategies"]), 1.0)
    assert (ROOT / ".github/workflows/paper-combo-h-growth-all-weather-3.yml").is_file()
    assert (ROOT / ".github/workflows/paper-combo-i-global-offensive-2.yml").is_file()


def test_v2_bond_duration_gate_and_qdii_raw_premium_gate() -> None:
    """Verify bond-duration MMF switch, inv_vol_power, and raw-price QDII premium gate."""
    from datetime import datetime, timezone

    from etf_strategy_admission.cards import load_card
    from etf_strategy_admission.data.fetchers.base import resolve_universe_symbols
    from etf_strategy_admission.data.views import StrategyDataView
    from etf_strategy_admission.models import DecisionContext
    from etf_strategy_admission.profiles import load_profile
    from etf_strategy_admission.runner_support import fixture_registry
    from etf_strategy_admission.runtime_spec import build_runtime_spec
    from etf_strategy_admission.strategy_api import StrategyRequest

    # 1. Liquidity-hardened CTA pool must exclude illiquid 510170.SH
    cta_liq = resolve_universe_symbols(
        ROOT / "config" / "universe_memberships.yaml", ["cta_cross_asset_liquid_11_pool"]
    )
    assert "510170.SH" not in cta_liq.tradable_codes
    assert "513100.SH" in cta_liq.tradable_codes

    # 2. Global offensive v2 raw QDII premium gate (5:1 split adj_factor=5.0)
    reg = fixture_registry(ROOT)
    entry = reg.resolve("etf_global_offensive_trend", "v1")
    card = load_card(entry.card_path)
    p_path = entry.card_path.parent / "profiles" / "global_off_4etf_ma200_v2.yaml"
    prof = load_profile(
        p_path,
        strategy_id="etf_global_offensive_trend",
        strategy_version="v1",
        profile_id="global_off_4etf_ma200_v2",
    )
    runtime = build_runtime_spec(
        card, allocation=1.0, profile_id="global_off_4etf_ma200_v2", mode="backtest", profile=prof
    )
    dates = pd.bdate_range("2025-01-02", periods=220)
    rows = []
    for i, dt in enumerate(dates):
        # 513100.SH trending up with adj_factor=5.0, raw close=2.0 (hfq=10.0)
        rows.append(
            {
                "trade_date": dt,
                "security_code": "513100.SH",
                "open": 1.5 + 0.002 * i,
                "high": 1.5 + 0.002 * i,
                "low": 1.5 + 0.002 * i,
                "close": 1.5 + 0.002 * i,
                "adj_factor": 5.0,
                "amount": 5e8,
                "volume": 1e7,
            }
        )
        # 511010.SH trending down (bond bear -> should switch park to 511880.SH)
        rows.append(
            {
                "trade_date": dt,
                "security_code": "511010.SH",
                "open": 145.0 - 0.05 * i,
                "high": 145.0 - 0.05 * i,
                "low": 145.0 - 0.05 * i,
                "close": 145.0 - 0.05 * i,
                "adj_factor": 1.0,
                "amount": 3e9,
                "volume": 1e7,
            }
        )
        rows.append(
            {
                "trade_date": dt,
                "security_code": "511880.SH",
                "open": 100.0 + 0.005 * i,
                "high": 100.0 + 0.005 * i,
                "low": 100.0 + 0.005 * i,
                "close": 100.0 + 0.005 * i,
                "adj_factor": 1.0,
                "amount": 1e10,
                "volume": 1e7,
            }
        )
    px_df = pd.DataFrame(rows)
    inst_df = pd.DataFrame(
        [
            {
                "security_code": "513100.SH",
                "listing_date": "2013-01-01",
                "delisting_date": None,
                "asset_type": "etf",
                "product_type": "cross_border",
                "sleeve": "diversifier",
                "tracking_index_id": "NDX",
                "clone_group_id": "NASDAQ100",
                "cross_border": True,
            },
            {
                "security_code": "511010.SH",
                "listing_date": "2013-01-01",
                "delisting_date": None,
                "asset_type": "etf",
                "product_type": "bond",
                "sleeve": "defensive",
                "tracking_index_id": "CGB5Y",
                "clone_group_id": "TREASURY_5Y",
                "cross_border": False,
            },
            {
                "security_code": "511880.SH",
                "listing_date": "2013-01-01",
                "delisting_date": None,
                "asset_type": "etf",
                "product_type": "money_market",
                "sleeve": "defensive",
                "tracking_index_id": "MMF",
                "clone_group_id": "MMF",
                "cross_border": False,
            },
        ]
    )
    last_dt = dates[-1]
    raw_last = 1.5 + 0.002 * (len(dates) - 1)
    # High raw premium (+15% > 8%) must block 513100.SH and park 100% in 511880.SH (bond bear)
    nav_high = pd.DataFrame(
        [
            {
                "trade_date": last_dt,
                "security_code": "513100.SH",
                "nav": raw_last / 1.15,
                "iopv": np.nan,
            }
        ]
    )
    # Normal raw premium (+3% <= 8%) must allow 513100.SH despite adj_factor=5.0
    nav_ok = pd.DataFrame(
        [
            {
                "trade_date": last_dt,
                "security_code": "513100.SH",
                "nav": raw_last / 1.03,
                "iopv": np.nan,
            }
        ]
    )
    ctx = DecisionContext(
        run_id="test_v2_gate",
        as_of_date=last_dt.date(),
        known_cutoff=datetime(last_dt.year, last_dt.month, last_dt.day, 15, 0, tzinfo=timezone.utc),
        decision_at=datetime(last_dt.year, last_dt.month, last_dt.day, 15, 0, tzinfo=timezone.utc),
        effective_from=datetime(
            last_dt.year, last_dt.month, last_dt.day, 15, 0, tzinfo=timezone.utc
        ),
        mode="backtest",
        data_snapshot_id="snap",
    )
    view_hi = StrategyDataView(
        _price_frame=px_df,
        _instrument_frame=inst_df,
        as_of=last_dt,
        known_cutoff=pd.Timestamp(f"{last_dt.date()} 23:59:59+08:00"),
        _dataset_frames={"etf_nav_iopv": nav_high},
    )
    res_hi = entry.strategy(StrategyRequest(context=ctx, runtime=runtime, data=view_hi))
    w_hi = dict(zip(res_hi.intents["security_code"], res_hi.intents["target_weight"]))
    assert "513100.SH" not in w_hi
    assert abs(w_hi.get("511880.SH", 0.0) - 1.0) < 1e-9

    view_ok = StrategyDataView(
        _price_frame=px_df,
        _instrument_frame=inst_df,
        as_of=last_dt,
        known_cutoff=pd.Timestamp(f"{last_dt.date()} 23:59:59+08:00"),
        _dataset_frames={"etf_nav_iopv": nav_ok},
    )
    res_ok = entry.strategy(StrategyRequest(context=ctx, runtime=runtime, data=view_ok))
    w_ok = dict(zip(res_ok.intents["security_code"], res_ok.intents["target_weight"]))
    assert abs(w_ok.get("513100.SH", 0.0) - 0.45) < 1e-9
    assert abs(w_ok.get("511880.SH", 0.0) - 0.55) < 1e-9


def test_v254_qfq_legacy_never_synthesizes_corporate_actions() -> None:
    """qfq_legacy bundles must never synthesize corporate actions from adj_factor jumps."""
    from etf_strategy_admission.runner import synthesize_missing_corporate_actions_from_adj_factor

    prices = pd.DataFrame(
        {
            "security_code": ["513100.SH", "513100.SH"],
            "trade_date": pd.to_datetime(["2021-01-04", "2021-01-05"]),
            "close": [5.0, 1.0],
            "adj_factor": [1.0, 5.0],
        }
    )
    assert (
        synthesize_missing_corporate_actions_from_adj_factor(prices, None, price_basis="qfq_legacy")
        is None
    )
    synth = synthesize_missing_corporate_actions_from_adj_factor(
        prices, None, price_basis="raw_with_adj_factor"
    )
    assert synth is not None and len(synth) == 1
    assert synth.iloc[0]["action_type"] == "split"
    assert abs(float(synth.iloc[0]["split_ratio"]) - 5.0) < 1e-9


def test_v254_global_offensive_edge_cases_bool_tz_and_no_hfq_fallback() -> None:
    """Verify safe cross_border coercion, tz-aware NAV handling, and future-date rejection."""
    from strategies.etf_global_offensive_trend.etf_global_offensive_trend import (
        _coerce_bool,
        _latest_qdii_premium,
    )

    assert _coerce_bool(float("nan")) is False
    assert _coerce_bool("false") is False
    assert _coerce_bool("False") is False
    assert _coerce_bool("0") is False
    assert _coerce_bool("true") is True
    assert _coerce_bool(True) is True
    assert _coerce_bool(1) is True

    nav_tz = pd.DataFrame(
        {
            "security_code": ["513100.SH"],
            "trade_date": [pd.Timestamp("2026-12-10", tz="Asia/Shanghai")],
            "nav": [1.50],
            "iopv": [float("nan")],
        }
    )
    prem = _latest_qdii_premium(nav_tz, "513100.SH", 1.65, pd.Timestamp("2026-12-11"))
    assert prem is not None and abs(prem - 0.10) < 1e-9
    # Future NAV relative to as_of must be rejected
    assert _latest_qdii_premium(nav_tz, "513100.SH", 1.65, pd.Timestamp("2026-12-09")) is None


def test_v254_zero_eq_defensive_excludes_mmf_when_anchor_healthy_without_asset_codes() -> None:
    """When asset_codes is omitted and anchor > MA120, MMF fallback must not leak in."""
    from etf_strategy_admission.strategy_api import StrategyRequest
    from strategies.etf_zero_eq_defensive_parity.etf_zero_eq_defensive_parity import (
        generate_intent,
    )

    dates = pd.bdate_range("2025-01-02", periods=140)
    rows = []
    for i, dt in enumerate(dates):
        rows.append({"security_code": "511010.SH", "trade_date": dt, "close": 100.0 + 0.05 * i})
        rows.append({"security_code": "518880.SH", "trade_date": dt, "close": 5.0 + 0.01 * i})
        rows.append({"security_code": "511880.SH", "trade_date": dt, "close": 100.0 + 0.002 * i})
    px_df = pd.DataFrame(rows)
    univ_df = pd.DataFrame(
        [
            {
                "security_code": "511010.SH",
                "sleeve": "defensive",
                "tracking_index_id": "CGB5",
                "clone_group_id": "CGB5",
            },
            {
                "security_code": "518880.SH",
                "sleeve": "commodity",
                "tracking_index_id": "AU",
                "clone_group_id": "AU",
            },
            {
                "security_code": "511880.SH",
                "sleeve": "defensive",
                "tracking_index_id": "MMF",
                "clone_group_id": "MMF",
            },
        ]
    )

    class _StubData:
        def universe(self) -> pd.DataFrame:
            return univ_df

        def history(
            self, codes: list[str], fields: list[str], price_mode: str = "hfq"
        ) -> pd.DataFrame:
            return px_df[px_df["security_code"].isin(codes)].copy()

    class _StubRuntime:
        strategy_id = "etf_zero_eq_defensive_parity"
        strategy_version = "v1"
        profile_id = "test_no_asset_codes"
        policy_id = "etf_execution_policy"
        policy_version = "1.0"
        max_single_etf_weight = 1.0
        max_total_exposure = 1.0
        runtime_spec_hash = "hash_v254"
        signal_config = {
            "trend_window": 60,
            "vol_window": 60,
            "vol_floor": 0.03,
            "anchor_security_code": "511010.SH",
            "gate_anchor_by_trend": True,
            "anchor_trend_window": 120,
            "cash_fallback_code": "511880.SH",
        }

    class _StubContext:
        run_id = "run_v254"
        as_of_date = dates[-1].date()
        known_cutoff = pd.Timestamp(dates[-1]).tz_localize("Asia/Shanghai")
        decision_at = pd.Timestamp(dates[-1]).tz_localize("Asia/Shanghai")
        effective_from = (dates[-1] + pd.Timedelta(days=1)).date()
        data_snapshot_id = "snap_v254"

    req = StrategyRequest(context=_StubContext(), runtime=_StubRuntime(), data=_StubData())  # type: ignore[arg-type]
    res = generate_intent(req)
    assert res.status == "READY"
    codes_out = set(res.intents["security_code"].astype(str))
    assert "511010.SH" in codes_out
    assert "511880.SH" not in codes_out


def test_all_combo_configs_have_unique_staggered_gha_workflows_and_sync_flags() -> None:
    """Every COMBO A-L config must have a unique-cron workflow with required macro/nav sync."""
    import yaml

    repo_root = Path(__file__).resolve().parents[2]
    cfg_rels = {
        f"config/{p.name}" for p in sorted((repo_root / "config").glob("daily_paper_combo_*.yaml"))
    }
    wf_configs: set[str] = set()
    crons: dict[str, str] = {}
    for wf in sorted((repo_root / ".github" / "workflows").glob("paper-combo-*.yml")):
        raw = yaml.safe_load(wf.read_text(encoding="utf-8"))
        on_block = raw.get("on") or raw.get(True) or {}
        sched = on_block.get("schedule") or []
        assert sched, f"missing schedule in {wf.name}"
        cron = str(sched[0]["cron"])
        assert cron not in crons, f"duplicate cron {cron} in {wf.name} and {crons[cron]}"
        crons[cron] = wf.name
        cfg_rel = str((raw.get("env") or {}).get("CONFIG_REL") or "")
        assert cfg_rel in cfg_rels, f"unknown CONFIG_REL {cfg_rel} in {wf.name}"
        wf_configs.add(cfg_rel)
        pin = raw["env"]["CODE_VERSION_TAG"]
        assert pin.startswith(wf.stem + "-r") and pin in raw["name"]
        assert len(raw["env"]["CODE_VERSION_SHA"]) == 40
        assert on_block["workflow_dispatch"]["inputs"]["code_ref"]["default"] == pin
        assert raw["env"]["STATE_BRANCH"] == "paper-state/" + wf.stem.removeprefix("paper-")
        assert raw["concurrency"]["group"] == wf.stem
        assert not raw["concurrency"]["cancel-in-progress"]
        text = wf.read_text()
        assert 'test "$(git -C app rev-parse HEAD)" = "$CODE_VERSION_SHA"' in text
        assert "steps.receipts.outputs.published != 'true'" in text
        assert 'verify_paper_day.py" verify' in text

    # COMBO Q is staged for local verification prior to manual GitHub Actions wiring.
    pending_wf_cfgs = {"config/daily_paper_combo_q.yaml", "config/daily_paper_combo_r.yaml"}
    expected_cfgs = cfg_rels - pending_wf_cfgs
    assert wf_configs == expected_cfgs, (
        f"combos missing workflow: {sorted(expected_cfgs - wf_configs)}"
    )

    wf_i_txt = (
        repo_root / ".github" / "workflows" / "paper-combo-i-global-offensive-2.yml"
    ).read_text(encoding="utf-8")
    assert "--sync-nav" in wf_i_txt
    wf_k_txt = (
        repo_root / ".github" / "workflows" / "paper-combo-k-g55-exfi20-gates25.yml"
    ).read_text(encoding="utf-8")
    assert "--sync-macro" in wf_k_txt
    sh_txt = (repo_root / "tools" / "run_gha_combo_paper.sh").read_text(encoding="utf-8")
    assert "macro_fx_usdcny.parquet" in sh_txt


def test_summarize_combo_horse_race_cli_end_to_end(tmp_path: Path, monkeypatch: object) -> None:
    """Horse-race CLI reads paper_session/4.0 layout and skips sub-strategies and late runs."""
    import importlib.util
    import json
    import sys

    import pandas as pd

    repo_root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "summarize_combo_horse_race",
        repo_root / "tools" / "summarize_combo_horse_race.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)  # type: ignore[attr-defined]
    spec.loader.exec_module(mod)

    dates = pd.bdate_range("2026-09-01", periods=25)
    for combo_id, daily_step in (("combo_g_state", 0.0005), ("combo_i_state", 0.0012)):
        combo_dir = tmp_path / combo_id
        jobs_dir = combo_dir / "state" / "jobs"
        nav = 1_000_000.0
        for idx, dt in enumerate(dates):
            ds = dt.date().isoformat()
            # Real daily_paper.py job manifest path.
            jdir = jobs_dir / f"job_id=daily_paper_{ds}_001"
            jdir.mkdir(parents=True, exist_ok=True)
            (jdir / "manifest.json").write_text(
                json.dumps({"status": "PASS"}),
                encoding="utf-8",
            )
            # Real portfolio session layout.
            sdir = (
                combo_dir / "state" / "portfolio" / f"strategy_id={combo_id}" / f"trade_date={ds}"
            )
            sdir.mkdir(parents=True, exist_ok=True)
            nav *= 1.0 + daily_step * (1.0 if idx % 3 != 0 else -0.2)
            (sdir / "settlement_manifest.json").write_text(
                json.dumps(
                    {
                        "settlement_date": ds,
                        "settlement_status": "T1_SETTLED",
                        "accounting_status": "PASS",
                        "operational_timeliness": "ON_TIME",
                    }
                ),
                encoding="utf-8",
            )
            pd.DataFrame(
                {
                    "trade_date": [ds],
                    "nav": [nav],
                    "explicit_fees": [8.0],
                    "filled_notional": [10_000.0],
                }
            ).to_parquet(sdir / "daily_portfolio_pnl.parquet", index=False)

            # Decoy sub-strategy under state/paper/ (sorts before portfolio/!) must be ignored.
            pdir = (
                combo_dir / "state" / "paper" / "strategy_id=sub_strat" / f"trade_date={ds}"
            )
            pdir.mkdir(parents=True, exist_ok=True)
            pd.DataFrame({"trade_date": [ds], "nav": [999.0]}).to_parquet(
                pdir / "daily_portfolio_pnl.parquet",
                index=False,
            )

        # Add 1 ADR-019 LATE_SETTLEMENT session; must NOT count toward valid_sessions.
        late_ds = (dates[-1] + pd.offsets.BDay(1)).date().isoformat()
        ldir = (
            combo_dir / "state" / "portfolio" / f"strategy_id={combo_id}" / f"trade_date={late_ds}"
        )
        ldir.mkdir(parents=True, exist_ok=True)
        (ldir / "settlement_manifest.json").write_text(
            json.dumps(
                {
                    "settlement_date": late_ds,
                    "settlement_status": "T1_SETTLED",
                    "accounting_status": "PASS",
                    "operational_timeliness": "LATE_SETTLEMENT",
                }
            ),
            encoding="utf-8",
        )
        pd.DataFrame({"trade_date": [late_ds], "nav": [500_000.0]}).to_parquet(
            ldir / "daily_portfolio_pnl.parquet",
            index=False,
        )

    out_md = tmp_path / "horse_race.md"
    assert mod.main(["--state-root", str(tmp_path), "--output", str(out_md)]) == 0
    txt = out_md.read_text(encoding="utf-8")
    assert "`combo_g_state`" in txt
    assert "`combo_i_state`" in txt
    assert "| 25 | WARN_20D |" in txt
    assert "8.0 bps" in txt
    assert "100.0%" in txt
    assert "Pairwise Daily Return Correlations" in txt

