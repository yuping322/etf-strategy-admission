"""Unit, PIT, runner, and forward tests for the 6 newly admitted ETF strategies/profiles."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.cards import load_card
from etf_strategy_admission.config import AdmissionConfig, StrategyAllocation
from etf_strategy_admission.daily_paper import DailyPaperConfig, run_daily_paper
from etf_strategy_admission.data.bundle import write_bundle_manifest
from etf_strategy_admission.data.parquet_provider import ParquetETFProvider
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.models import DecisionContext, ExecutionScenario
from etf_strategy_admission.profiles import load_profile
from etf_strategy_admission.registry import discover_strategy_registry
from etf_strategy_admission.runner import evaluate_config
from etf_strategy_admission.runtime_spec import build_runtime_spec
from etf_strategy_admission.strategy_api import StrategyRequest
from etf_strategy_admission.taxonomy import classify_card

REPO_ROOT = Path(__file__).resolve().parents[2]


def _scenario() -> ExecutionScenario:
    return ExecutionScenario(
        scenario_id="std",
        execution_model="next_open",
        commission_rate=0.0003,
        exchange_fee_rate=0.0001,
        tax_rate=0.0,
        slippage_bps=1.0,
        participation_rate=0.05,
        min_trade_notional=100.0,
        lot_size=100,
        drift_threshold=0.0,
        auto_size_down_for_fees=True,
    )


def _build_rich_bundle(
    root: Path,
    *,
    codes: list[str],
    dates: pd.DatetimeIndex,
    price_overrides: dict[str, np.ndarray] | None = None,
    index_overrides: dict[str, np.ndarray] | None = None,
    listing_overrides: dict[str, str] | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(42)
    inst_rows = []
    for i, code in enumerate(codes):
        sleeve = (
            "defensive"
            if code.startswith("511")
            else ("commodity" if code.startswith(("518", "15998")) else "broad_style")
        )
        inst_rows.append(
            {
                "security_code": code,
                "listing_date": (listing_overrides or {}).get(code, "2015-01-01"),
                "delisting_date": pd.NaT,
                "asset_type": "etf",
                "sleeve": sleeve,
                "tracking_index_id": f"TIDX_{i}",
                "clone_group_id": f"CG_{code}",
                "settlement_cycle": (
                    "T+0" if code.startswith(("511", "518", "513", "15998")) else "T+1"
                ),
                "cross_border": code.startswith("513"),
                "cash_equivalent": code == "511880.SH",
                "product_type": (
                    "money"
                    if code == "511880.SH"
                    else (
                        "bond"
                        if code.startswith("511")
                        else (
                            "cross_border"
                            if code.startswith("513")
                            else (
                                "commodity"
                                if code.startswith(("518", "15998"))
                                else "domestic_equity"
                            )
                        )
                    )
                ),
            }
        )
    pd.DataFrame(inst_rows).to_parquet(root / "instrument_master.parquet", index=False)

    mkt_rows = []
    for i, code in enumerate(codes):
        if price_overrides and code in price_overrides:
            closes = price_overrides[code]
        else:
            vol = 0.002 if code.startswith("511") else (0.008 if code.startswith("518") else 0.014)
            drift = 0.0002 + 0.0001 * (i % 3)
            rets = rng.normal(drift, vol, size=len(dates))
            closes = 10.0 * np.cumprod(1.0 + rets)
        for j, dt in enumerate(dates):
            px = float(max(0.5, closes[j]))
            mkt_rows.append(
                {
                    "trade_date": dt,
                    "security_code": code,
                    "open": px,
                    "close": px,
                    "amount": 5e8,
                    "adj_factor": 1.0,
                    "known_at": pd.Timestamp(f"{dt.date().isoformat()} 16:00:00+08:00"),
                }
            )
    pd.DataFrame(mkt_rows).to_parquet(root / "etf_market_daily.parquet", index=False)

    if index_overrides:
        idx_rows = []
        for idx_code, vals in index_overrides.items():
            for j, dt in enumerate(dates):
                px = float(vals[j])
                idx_rows.append(
                    {
                        "trade_date": dt,
                        "security_code": idx_code,
                        "high": px * 1.005,
                        "low": px * 0.995,
                        "close": px,
                    }
                )
        pd.DataFrame(idx_rows).to_parquet(root / "index_market_daily.parquet", index=False)

    write_bundle_manifest(root, price_basis="raw_with_adj_factor")
    return root


def test_new_cards_taxonomy_and_profiles() -> None:
    expected = {
        "etf_fixed_income_plus": (
            "diversifier",
            ["fixed_income_static_v1", "vol_balance_etf_v1", "fixture_v1"],
        ),
        "etf_all_weather_es": (
            "diversifier",
            ["es4_monthly_cap60_v1", "es4_monthly_uncap_v1", "fixture_v1"],
        ),
        "etf_multi_sleeve_macd": ("diversifier", ["macd_monthly_v1", "fixture_v1"]),
        "etf_contrarian_fear_greed": ("timing_overlay", ["fear_greed_daily_v1", "fixture_v1"]),
        "etf_epo_lowcorr": ("diversifier", ["epo_250d_pure", "jk2bt_v1", "fixture_v1"]),
        "etf_momentum_r2": ("trend_rotation", ["core4_wls_v1", "jk2bt_v1", "fixture_v1"]),
    }
    registry = discover_strategy_registry(REPO_ROOT, pd.DataFrame())
    for sid, (eval_profile, profiles) in expected.items():
        reg = registry.resolve(sid, "v1")
        card = load_card(reg.card_path)
        assert classify_card(card.raw).profile_id == eval_profile
        for pid in profiles:
            p_path = reg.profile_path(pid)
            assert p_path is not None and p_path.exists()
            prof = load_profile(p_path, strategy_id=sid, strategy_version="v1", profile_id=pid)
            assert prof.profile_id == pid


def _admission_cfg(
    *,
    run_id: str,
    start: str,
    end: str,
    allocations: tuple[StrategyAllocation, ...],
    output_root: Path,
) -> AdmissionConfig:
    return AdmissionConfig(
        schema_version="admission_run_config/1.0",
        run_id=run_id,
        mode="research",
        as_of=end,
        start=start,
        end=end,
        strict=False,
        decision_rule_set="etf_decision_rules/1.0",
        fail_closed=False,
        allocations=allocations,
        scenarios=(_scenario(),),
        primary_scenario="std",
        output_root=output_root,
        benchmark_id="cash",
    )


def test_fixed_income_static_and_vol_balance_profiles(tmp_path: Path) -> None:
    dates = pd.bdate_range("2026-01-05", periods=70)
    codes = [
        "511010.SH", "518880.SH", "510880.SH", "513100.SH",
        "513500.SH", "159928.SZ", "512010.SH", "510300.SH", "510500.SH",
    ]
    bundle = _build_rich_bundle(tmp_path / "b", codes=codes, dates=dates)
    provider = ParquetETFProvider(bundle, require_manifest=True)
    registry = discover_strategy_registry(REPO_ROOT, pd.DataFrame())

    for pid in ("fixed_income_static_v1", "vol_balance_etf_v1"):
        cfg = _admission_cfg(
            run_id=f"run_{pid}",
            start=dates[0].date().isoformat(),
            end=dates[-1].date().isoformat(),
            allocations=(
                StrategyAllocation(
                    strategy_id="etf_fixed_income_plus",
                    version="v1",
                    allocation=1.0,
                    profile_id=pid,
                ),
            ),
            output_root=tmp_path / f"out_{pid}",
        )
        run_dir = evaluate_config(cfg, project_root=REPO_ROOT, provider=provider, registry=registry)
        daily = pd.read_parquet(
            run_dir / "strategies" / "etf_fixed_income_plus" / "daily_portfolio_pnl.parquet"
        )
        assert len(daily) > 0
        assert (daily["nav"] > 0).all()


def test_all_weather_es_cap60_vs_uncap(tmp_path: Path) -> None:
    dates = pd.bdate_range("2025-07-01", periods=150)
    codes = ["510300.SH", "518880.SH", "511010.SH", "513100.SH"]
    rng = np.random.default_rng(7)
    # Bond has tiny tail loss so uncapped ES gives > 0.60 weight to 511010.SH
    overrides = {
        "511010.SH": 100.0 * np.cumprod(1.0 + rng.normal(0.0001, 0.0005, len(dates))),
        "518880.SH": 5.0 * np.cumprod(1.0 + rng.normal(0.0002, 0.012, len(dates))),
        "510300.SH": 4.0 * np.cumprod(1.0 + rng.normal(0.0002, 0.018, len(dates))),
        "513100.SH": 2.0 * np.cumprod(1.0 + rng.normal(0.0003, 0.020, len(dates))),
    }
    bundle = _build_rich_bundle(tmp_path / "b", codes=codes, dates=dates, price_overrides=overrides)
    provider = ParquetETFProvider(bundle, require_manifest=True)
    registry = discover_strategy_registry(REPO_ROOT, pd.DataFrame())
    reg = registry.resolve("etf_all_weather_es", "v1")
    card = load_card(reg.card_path)

    as_of = dates[-1]
    ctx = DecisionContext(
        run_id="es_test",
        as_of_date=as_of.date(),
        known_cutoff=pd.Timestamp(f"{as_of.date().isoformat()} 16:00:00+08:00"),
        decision_at=pd.Timestamp(f"{as_of.date().isoformat()} 16:05:00+08:00"),
        effective_from=pd.Timestamp(f"{as_of.date().isoformat()} 09:30:00+08:00"),
        mode="research",
        data_snapshot_id="s",
    )
    view = StrategyDataView(
        provider.prices("2020-01-01", "2030-01-01"),
        provider.instrument_master(),
        as_of,
        pd.Timestamp(ctx.known_cutoff),
    )

    p_cap = load_profile(
        reg.profile_path("es4_monthly_cap60_v1"),
        strategy_id="etf_all_weather_es",
        strategy_version="v1",
        profile_id="es4_monthly_cap60_v1",
    )
    p_uncap = load_profile(
        reg.profile_path("es4_monthly_uncap_v1"),
        strategy_id="etf_all_weather_es",
        strategy_version="v1",
        profile_id="es4_monthly_uncap_v1",
    )
    res_cap = reg.strategy(
        StrategyRequest(
            runtime=build_runtime_spec(
                card,
                allocation=1.0,
                profile_id="es4_monthly_cap60_v1",
                mode="research",
                profile=p_cap,
            ),
            context=ctx,
            data=view,
        )
    )
    res_uncap = reg.strategy(
        StrategyRequest(
            runtime=build_runtime_spec(
                card,
                allocation=1.0,
                profile_id="es4_monthly_uncap_v1",
                mode="research",
                profile=p_uncap,
            ),
            context=ctx,
            data=view,
        )
    )
    w_cap = dict(
        zip(res_cap.intents["security_code"], res_cap.intents["target_weight"], strict=True)
    )
    w_uncap = dict(
        zip(res_uncap.intents["security_code"], res_uncap.intents["target_weight"], strict=True)
    )
    assert w_uncap["511010.SH"] > 0.60
    assert w_cap["511010.SH"] == pytest.approx(0.60, abs=1e-6)
    assert sum(w_cap.values()) == pytest.approx(1.0, abs=1e-6)


def test_multi_sleeve_macd_strict_pit_month_exclusion(tmp_path: Path) -> None:
    dates = pd.bdate_range("2024-01-02", periods=320)
    codes = ["159949.SZ", "513100.SH", "510880.SH", "518880.SH", "511010.SH", "511880.SH"]
    idx_vals = 3500.0 * np.cumprod(1.0 + np.full(len(dates), 0.0005))
    bundle = _build_rich_bundle(
        tmp_path / "b",
        codes=codes,
        dates=dates,
        index_overrides={"000300.XSHG": idx_vals},
    )
    provider = ParquetETFProvider(bundle, require_manifest=True)
    registry = discover_strategy_registry(REPO_ROOT, pd.DataFrame())
    reg = registry.resolve("etf_multi_sleeve_macd", "v1")
    card = load_card(reg.card_path)
    prof = load_profile(
        reg.profile_path("macd_monthly_v1"),
        strategy_id="etf_multi_sleeve_macd",
        strategy_version="v1",
        profile_id="macd_monthly_v1",
    )
    runtime = build_runtime_spec(
        card, allocation=1.0, profile_id="macd_monthly_v1", mode="research", profile=prof
    )

    as_of = dates[-1]
    prices = provider.prices("2020-01-01", as_of.date().isoformat())
    idx_df = provider.dataset("index_market_daily", "2020-01-01", as_of.date().isoformat())
    assert idx_df is not None

    ctx = DecisionContext(
        run_id="macd_pit",
        as_of_date=as_of.date(),
        known_cutoff=pd.Timestamp(f"{as_of.date().isoformat()} 16:00:00+08:00"),
        decision_at=pd.Timestamp(f"{as_of.date().isoformat()} 16:05:00+08:00"),
        effective_from=pd.Timestamp(f"{as_of.date().isoformat()} 09:30:00+08:00"),
        mode="research",
        data_snapshot_id="s",
    )
    view1 = StrategyDataView(
        prices,
        provider.instrument_master(),
        as_of,
        pd.Timestamp(ctx.known_cutoff),
        _dataset_frames={"index_market_daily": idx_df},
    )
    res1 = reg.strategy(StrategyRequest(runtime=runtime, context=ctx, data=view1))
    assert res1.status == "READY"
    assert float(res1.intents["target_weight"].sum()) == pytest.approx(1.0)
    assert float(res1.intents["target_weight"].max()) <= 0.50 + 1e-9

    # Mutate current-month non-dividend prices dramatically: completed-month MACD must not change!
    mutated_prices = prices.copy()
    in_cur_month = (
        (pd.to_datetime(mutated_prices["trade_date"]).dt.year == as_of.year)
        & (pd.to_datetime(mutated_prices["trade_date"]).dt.month == as_of.month)
        & (~mutated_prices["security_code"].eq("510880.SH"))
    )
    mutated_prices.loc[in_cur_month, "close"] *= 0.2
    view2 = StrategyDataView(
        mutated_prices,
        provider.instrument_master(),
        as_of,
        pd.Timestamp(ctx.known_cutoff),
        _dataset_frames={"index_market_daily": idx_df},
    )
    res2 = reg.strategy(StrategyRequest(runtime=runtime, context=ctx, data=view2))
    assert dict(zip(res1.intents["security_code"], res1.intents["target_weight"], strict=True)) == (
        dict(zip(res2.intents["security_code"], res2.intents["target_weight"], strict=True))
    )


def test_epo_250d_pure_and_core4_wls_v1(tmp_path: Path) -> None:
    dates = pd.bdate_range("2025-01-02", periods=160)
    epo_codes = [
        "510880.SH", "510230.SH", "513100.SH", "518800.SH", "159930.SZ",
        "513030.SH", "513000.SH", "159985.SZ", "159980.SZ", "159981.SZ",
    ]
    bundle_epo = _build_rich_bundle(
        tmp_path / "b_epo",
        codes=epo_codes,
        dates=dates,
        # Make 159981.SZ newly listed (<30d before end) -> excluded by min_listing_days
        listing_overrides={"159981.SZ": (dates[-1] - pd.Timedelta(days=10)).date().isoformat()},
    )
    registry = discover_strategy_registry(REPO_ROOT, pd.DataFrame())
    cfg_epo = _admission_cfg(
        run_id="run_epo_250d",
        start=dates[0].date().isoformat(),
        end=dates[-1].date().isoformat(),
        allocations=(
            StrategyAllocation(
                strategy_id="etf_epo_lowcorr",
                version="v1",
                allocation=1.0,
                profile_id="epo_250d_pure",
            ),
        ),
        output_root=tmp_path / "out_epo",
    )
    run_epo = evaluate_config(
        cfg_epo,
        project_root=REPO_ROOT,
        provider=ParquetETFProvider(bundle_epo, require_manifest=True),
        registry=registry,
    )
    intents_epo = pd.read_parquet(
        run_epo / "strategies" / "etf_epo_lowcorr" / "target_portfolio_intent.parquet"
    )
    assert not intents_epo.empty
    assert "159981.SZ" not in set(intents_epo["security_code"].astype(str))
    assert float(intents_epo["target_weight"].max()) <= 0.50 + 1e-6

    # Core-4 WLS R2: one clear uptrend ETF gets 100%, then all-down clears to cash
    core4 = ["518880.SH", "513100.SH", "159915.SZ", "510180.SH"]
    n = 60
    dates_wls = pd.bdate_range("2026-01-05", periods=n)
    up_then_down = np.concatenate(
        [10.0 * (1.01 ** np.arange(35)), 10.0 * (1.01**34) * (0.98 ** np.arange(1, 26))]
    )
    down = 10.0 * (0.995 ** np.arange(n))
    bundle_wls = _build_rich_bundle(
        tmp_path / "b_wls",
        codes=core4,
        dates=dates_wls,
        price_overrides={
            "518880.SH": up_then_down,
            "513100.SH": down,
            "159915.SZ": down * 0.99,
            "510180.SH": down * 0.98,
        },
    )
    cfg_wls = _admission_cfg(
        run_id="run_wls",
        start=dates_wls[0].date().isoformat(),
        end=dates_wls[-1].date().isoformat(),
        allocations=(
            StrategyAllocation(
                strategy_id="etf_momentum_r2",
                version="v1",
                allocation=1.0,
                profile_id="core4_wls_v1",
            ),
        ),
        output_root=tmp_path / "out_wls",
    )
    run_wls = evaluate_config(
        cfg_wls,
        project_root=REPO_ROOT,
        provider=ParquetETFProvider(bundle_wls, require_manifest=True),
        registry=registry,
    )
    holdings_wls = pd.read_parquet(run_wls / "strategies" / "etf_momentum_r2" / "holdings.parquet")
    daily_wls = pd.read_parquet(
        run_wls / "strategies" / "etf_momentum_r2" / "daily_portfolio_pnl.parquet"
    )
    assert "518880.SH" in set(
        holdings_wls.loc[holdings_wls["shares"] > 0, "security_code"].astype(str)
    )
    assert float(daily_wls.iloc[-1]["capital_usage"]) < 0.05


def test_contrarian_fear_greed_runner_and_forward_holding_counter(tmp_path: Path) -> None:
    """#57 switches to 512100.SH on 2-day panic drop, holds N sessions, exits to 511010.SH."""
    dates = pd.bdate_range("2026-07-01", periods=15)
    # Panic on index 4 (-2%) and index 5 (-2%); fixture_v1 has hold_sessions=5
    idx = np.full(len(dates), 3000.0)
    idx[4] = idx[3] * 0.98
    idx[5] = idx[4] * 0.98
    idx[6:] = idx[5] * 1.01
    codes = ["511010.SH", "512100.SH"]
    bundle = _build_rich_bundle(
        tmp_path / "b_fg",
        codes=codes,
        dates=dates,
        price_overrides={
            "511010.SH": np.full(len(dates), 100.0),
            "512100.SH": np.full(len(dates), 2.5),
        },
        index_overrides={"000001.XSHG": idx},
    )
    provider = ParquetETFProvider(bundle, require_manifest=True)
    registry = discover_strategy_registry(REPO_ROOT, pd.DataFrame())

    cfg = _admission_cfg(
        run_id="run_fg",
        start=dates[0].date().isoformat(),
        end=dates[-1].date().isoformat(),
        allocations=(
            StrategyAllocation(
                strategy_id="etf_contrarian_fear_greed",
                version="v1",
                allocation=1.0,
                profile_id="fixture_v1",
            ),
        ),
        output_root=tmp_path / "out_fg",
    )
    run_dir = evaluate_config(cfg, project_root=REPO_ROOT, provider=provider, registry=registry)
    holdings = pd.read_parquet(
        run_dir / "strategies" / "etf_contrarian_fear_greed" / "holdings.parquet"
    )
    eq_dates = sorted(
        pd.to_datetime(
            holdings.loc[
                holdings["security_code"].eq("512100.SH") & (holdings["shares"] > 0),
                "trade_date",
            ]
        ).unique()
    )
    assert len(eq_dates) == 5
    assert eq_dates[0] == dates[6]
    assert eq_dates[-1] == dates[10]

    # Verify the EXACT SAME 5-session hold-and-exit works through daily_paper forward replay!
    dp_cfg = DailyPaperConfig(
        schema_version="daily_paper_config/1.0",
        book_id="fg_forward_test",
        mode="paper",
        timezone="Asia/Shanghai",
        evidence_mode="engineering",
        initial_capital=1_000_000.0,
        strategies=(
            StrategyAllocation(
                strategy_id="etf_contrarian_fear_greed",
                version="v1",
                allocation=1.0,
                profile_id="fixture_v1",
            ),
        ),
        scenario=_scenario(),
        state_dir=tmp_path / "dp_state",
        report_dir=tmp_path / "dp_reports",
        universe_memberships=REPO_ROOT / "config" / "universe_memberships.yaml",
    )
    actions_by_date: dict[str, tuple[str, str]] = {}
    for k in range(3, 13):
        sub_bundle = _build_rich_bundle(
            tmp_path / f"dp_b_{k}",
            codes=codes,
            dates=dates[: k + 1],
            price_overrides={
                "511010.SH": np.full(k + 1, 100.0),
                "512100.SH": np.full(k + 1, 2.5),
            },
            index_overrides={"000001.XSHG": idx[: k + 1]},
        )
        m = run_daily_paper(
            dp_cfg,
            provider=ParquetETFProvider(sub_bundle, require_manifest=True),
            registry=registry,
            target_date=dates[k].date().isoformat(),
        )
        st = m["strategies"][0]
        actions_by_date[dates[k].date().isoformat()] = (st["action"], st["health"]["plan_status"])

    assert actions_by_date[dates[5].date().isoformat()] == ("REBALANCE", "READY")
    for hold_k in (6, 7, 8, 9):
        assert actions_by_date[dates[hold_k].date().isoformat()] == (
            "HOLD_LAST_TARGET",
            "NO_REBALANCE_HOLD",
        )
    assert actions_by_date[dates[10].date().isoformat()] == ("REBALANCE", "READY")
