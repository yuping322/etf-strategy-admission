"""
Unit tests for C4 fixes: 12 ETF strategies, strategy API, RuntimeSpec, profiles, cards, and YAML
contracts.
"""

from __future__ import annotations

import importlib
import warnings
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from etf_strategy_admission.cards import load_card, validate_card
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.models import DecisionContext, PortfolioStateView, PositionSnapshot
from etf_strategy_admission.profiles import StrategyProfile, load_profile
from etf_strategy_admission.runtime_spec import RuntimeSpec, build_runtime_spec
from etf_strategy_admission.strategy_api import (
    StrategyRequest,
    cap_weights_with_cash,
    make_target_portfolio,
)
from etf_strategy_admission.taxonomy import classify_card, contract_to_row
from tests.strategy_lab_support import strategy_bundle_dir

REPO_ROOT = Path(__file__).resolve().parents[2]


def _ctx(as_of: str = "2026-06-30") -> DecisionContext:
    dt = pd.Timestamp(as_of)
    return DecisionContext(
        run_id="c4_test",
        as_of_date=dt.date(),
        known_cutoff=datetime(dt.year, dt.month, dt.day, 15, 0),
        decision_at=datetime(dt.year, dt.month, dt.day, 15, 30),
        effective_from=datetime(dt.year, dt.month, dt.day, 16, 0),
        mode="research",
        data_snapshot_id="snap_c4",
    )


def _pstate(as_of_date, code: str, price: float, holding_sessions: int) -> PortfolioStateView:
    return PortfolioStateView(
        as_of_date=as_of_date,
        nav=100000.0,
        cash=0.0,
        peak_nav=100000.0,
        current_drawdown=0.0,
        positions={
            code: PositionSnapshot(
                code=code,
                shares=1000.0,
                avg_cost=price,
                market_value=100000.0,
                weight=1.0,
                holding_sessions=holding_sessions,
                peak_price_since_entry=price,
                unrealized_return=0.0,
            )
        },
    )


def _universe(codes: list[str], *, sleeve: str = "broad_style") -> pd.DataFrame:
    return pd.DataFrame(
        {
            "security_code": codes,
            "listing_date": [pd.Timestamp("2018-01-01")] * len(codes),
            "delisting_date": [pd.NaT] * len(codes),
            "asset_type": ["etf"] * len(codes),
            "sleeve": [sleeve] * len(codes),
            "tracking_index_id": [f"IDX_{i}" for i in range(len(codes))],
            "clone_group_id": [f"CG_{c}" for c in codes],
        }
    )


def _runtime(
    *,
    strategy_id: str = "test_strat",
    strategy_version: str = "v1",
    profile_id: str = "prof_a",
    signal_config: dict | None = None,
    max_single_etf_weight: float | None = 1.0,
) -> RuntimeSpec:
    return RuntimeSpec(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        card_sha256="c" * 64,
        family="momentum",
        role="Core",
        allocation=1.0,
        profile_id=profile_id,
        primary_execution_model="next_open",
        allowed_execution_models=frozenset({"next_open"}),
        max_portfolio_weight=1.0,
        max_single_etf_weight=max_single_etf_weight,
        max_sleeve_weight=1.0,
        max_underlying_weight=1.0,
        risk_budget_hash="r" * 64,
        mode="research",
        signal_config=signal_config or {},
        universe_config={"pool": "test"},
    )


# ---------------------------------------------------------------------------
# 1. Strategy API, RuntimeSpec, Profiles, Cards, Taxonomy
# ---------------------------------------------------------------------------


def test_cap_weights_with_cash_normal_and_overflow_to_cash() -> None:
    w, cash = cap_weights_with_cash({"A": 0.8, "B": 0.1, "C": 0.1}, 0.5)
    assert cash == pytest.approx(0.0)
    assert w["A"] == pytest.approx(0.5)
    assert w["B"] == pytest.approx(0.25)
    assert w["C"] == pytest.approx(0.25)
    assert sum(w.values()) + cash == pytest.approx(1.0)

    # Infeasible cap: 2 assets with cap=0.4 -> 0.4 each + 0.2 cash
    w2, cash2 = cap_weights_with_cash({"A": 0.9, "B": 0.1}, 0.4)
    assert w2 == {"A": pytest.approx(0.4), "B": pytest.approx(0.4)}
    assert cash2 == pytest.approx(0.2)
    assert sum(w2.values()) + cash2 == pytest.approx(1.0)

    # Dirty values are ignored; all-invalid returns empty + 100% cash
    w3, cash3 = cap_weights_with_cash({"A": float("nan"), "B": -1.0, "C": float("inf")}, 0.5)
    assert w3 == {}
    assert cash3 == pytest.approx(1.0)


def test_intent_id_includes_version_and_profile_and_distinguishes_liquidation_from_no_signal() -> (
    None
):
    ctx = _ctx("2026-06-30")
    u = _universe(["510300.SH"])
    prices = pd.DataFrame(
        {"trade_date": [pd.Timestamp("2026-06-30")], "security_code": ["510300.SH"], "close": [4.0]}
    )
    view = StrategyDataView(prices, u, pd.Timestamp("2026-06-30"), pd.Timestamp(ctx.known_cutoff))

    rt1 = _runtime(strategy_id="s1", strategy_version="v1", profile_id="p1")
    rt2 = _runtime(strategy_id="s1", strategy_version="v2", profile_id="p2")
    ranked = u.assign(score_raw=1.0)

    r1 = make_target_portfolio(StrategyRequest(rt1, ctx, view), ranked)
    r2 = make_target_portfolio(StrategyRequest(rt2, ctx, view), ranked)
    assert r1.snapshot is not None and r2.snapshot is not None
    assert "v1" in r1.snapshot.intent_id and "p1" in r1.snapshot.intent_id
    assert "v2" in r2.snapshot.intent_id and "p2" in r2.snapshot.intent_id
    assert r1.snapshot.intent_id != r2.snapshot.intent_id

    # Active liquidation: READY + cash_target_weight=1.0 -> snapshot with 100% cash
    liq = make_target_portfolio(
        StrategyRequest(rt1, ctx, view),
        pd.DataFrame(),
        status="READY",
        cash_target_weight=1.0,
    )
    assert liq.status == "READY"
    assert liq.intents.empty
    assert liq.snapshot is not None
    assert liq.snapshot.cash_target_weight == pytest.approx(1.0)
    assert liq.snapshot.total_risk_target == pytest.approx(0.0)

    # NO_SIGNAL: normalized to NO_REBALANCE with snapshot=None
    nosig = make_target_portfolio(
        StrategyRequest(rt1, ctx, view), pd.DataFrame(), status="NO_SIGNAL"
    )
    assert nosig.status == "NO_REBALANCE"
    assert nosig.snapshot is None


@pytest.mark.requires_strategy_lab
def test_runtime_spec_freezes_nested_configs_and_blocks_profile_relaxation() -> None:
    rt = _runtime(signal_config={"nested": {"a": 1}, "windows": [5, 10]})
    assert isinstance(rt.signal_config, dict)
    assert isinstance(rt.signal_config["nested"], dict)
    assert isinstance(rt.signal_config["windows"], tuple)
    with pytest.raises(TypeError, match="immutable"):
        rt.signal_config["injected"] = 123
    with pytest.raises(TypeError, match="immutable"):
        rt.signal_config["nested"]["a"] = 999
    with pytest.raises(TypeError, match="immutable"):
        rt.universe_config["pool"] = "hacked"

    card = load_card(strategy_bundle_dir("etf_epo_lowcorr") / "strategy.yaml")
    relaxed_profile = StrategyProfile(
        strategy_id=card.strategy_id,
        strategy_version=card.version,
        profile_id="relaxed_bad",
        raw={"risk_budget": {"max_single_etf_weight": 0.90}, "signal": {}},
        sha256="x",
    )
    with pytest.raises(ValueError, match="cannot relax card risk_budget.max_single_etf_weight"):
        build_runtime_spec(
            card,
            allocation=1.0,
            profile_id="relaxed_bad",
            mode="admission",
            profile=relaxed_profile,
        )


@pytest.mark.requires_strategy_lab
def test_taxonomy_evidence_status_and_strict_unknown_field_validation(tmp_path: Path) -> None:
    card = load_card(strategy_bundle_dir("etf_momentum_classic") / "strategy.yaml")
    row = contract_to_row(
        strategy_id=card.strategy_id,
        strategy_version=card.version,
        contract=classify_card(card.raw),
        strategy_family=card.family,
    )
    assert row["evidence_status"] == "ok"

    bad_card = dict(card.raw)
    bad_card["unknown_top_level_key"] = True
    with pytest.raises(ValueError, match="unknown fields"):
        validate_card(bad_card)

    bad_profile_path = tmp_path / "bad_profile.yaml"
    bad_profile_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "etf_strategy_profile/1.0",
                "strategy_id": "etf_momentum_classic",
                "strategy_version": "v1",
                "profile_id": "bad_p",
                "universe": "u",
                "signal": {},
                "rebalance": {},
                "risk_budget": {"max_single_etf_weight": 0.5},
                "execution_policy": {},
                "typo_param": 42,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unknown fields"):
        load_profile(
            bad_profile_path,
            strategy_id="etf_momentum_classic",
            strategy_version="v1",
            profile_id="bad_p",
        )


# ---------------------------------------------------------------------------
# 2. Strategy-specific math, boundary, and contract fixes
# ---------------------------------------------------------------------------


@pytest.mark.requires_strategy_lab
def test_etf_momentum_rsrs_f2_7_and_zero_variance_and_truncation() -> None:
    rsrs = importlib.import_module(
        "etf_strategy_lab.strategies.etf_momentum_rsrs.etf_momentum_rsrs"
    )
    dates = pd.bdate_range("2025-01-02", periods=30)
    u = _universe(["510300.SH", "510500.SH"])
    # Mid-window zero price in 510300.SH (F2-7), clean uptrend in 510500.SH
    c1 = np.linspace(10.0, 12.0, len(dates))
    c1[15] = 0.0
    c2 = np.linspace(10.0, 11.5, len(dates))
    prices = pd.DataFrame(
        {
            "trade_date": list(dates) * 2,
            "security_code": ["510300.SH"] * len(dates) + ["510500.SH"] * len(dates),
            "close": np.concatenate([c1, c2]),
        }
    )
    ranked = rsrs.get_rank(prices, u, lookback=20, min_slope=0.0, neutral_multiplier=0.0)
    assert list(ranked["security_code"]) == ["510500.SH"]

    # Zero-variance index must not crash rsrs_gate
    idx_dates = pd.bdate_range("2020-01-02", periods=1500)
    flat_idx = pd.DataFrame(
        {
            "trade_date": idx_dates,
            "security_code": "000300.SH",
            "high": 3000.0,
            "low": 3000.0,
            "close": 3000.0,
        }
    )
    gate = rsrs.rsrs_gate(flat_idx, window=18, zscore_window=100, threshold=0.7)
    assert gate["risk_on"] is False
    assert np.isfinite(gate["rsrs_score"])

    # get_jk2bt_rank guards len(bias) < 2 and non-positive values
    bad_rank = rsrs.get_jk2bt_rank(prices, u, momentum_days=1, bias_window=5)
    assert bad_rank.empty


@pytest.mark.requires_strategy_lab
def test_industry_rotation_and_bbi_broad_fixed_window_and_finite_guard() -> None:
    ind = importlib.import_module(
        "etf_strategy_lab.strategies.etf_industry_rotation.etf_industry_rotation"
    )
    bbi = importlib.import_module("etf_strategy_lab.strategies.etf_bbi_broad.etf_bbi_broad")

    # Full history is up (+50%), but last 20 sessions are down (-10%) -> fixed gate_window must be
    # RISK_OFF
    dates = pd.bdate_range("2025-01-02", periods=60)
    closes = np.concatenate([np.linspace(100.0, 160.0, 40), np.linspace(160.0, 140.0, 20)])
    idx = pd.DataFrame({"trade_date": dates, "security_code": "000300.SH", "close": closes})
    assert ind.broad_market_gate(idx, gate_window=20)["risk_on"] is False
    assert bbi.broad_market_gate(idx, gate_window=20)["risk_on"] is False

    # Zero initial close producing +inf must not pass pd.notna -> risk_on must be False
    bad_idx = pd.DataFrame(
        {"trade_date": dates[:5], "security_code": "000300.SH", "close": [0.0, 1.0, 2.0, 3.0, 4.0]}
    )
    assert ind.broad_market_gate(bad_idx, gate_window=5)["risk_on"] is False

    # 30m intraday stable sorting preserves bar_time ordering within same trade_date
    u = _universe(["510300.SH"])
    same_day = pd.Timestamp("2026-06-30")
    bars = pd.DataFrame(
        {
            "trade_date": [same_day] * 10,
            "bar_time": [f"10:{i:02d}" for i in range(10)],
            "security_code": ["510300.SH"] * 10,
            "close": np.linspace(10.0, 12.0, 10),
            "frequency": "30m",
        }
    )
    shuffled = bars.iloc[::-1].reset_index(drop=True)
    r_orig = bbi.get_intraday_rank(bars, u, (2, 4), "30m")
    r_shuf = bbi.get_intraday_rank(shuffled, u, (2, 4), "30m")
    assert r_orig.iloc[0]["score_raw"] == pytest.approx(r_shuf.iloc[0]["score_raw"])


@pytest.mark.requires_strategy_lab
def test_etf_momentum_r2_exp_clip_strict_bool_and_tiebreak() -> None:
    r2 = importlib.import_module("etf_strategy_lab.strategies.etf_momentum_r2.etf_momentum_r2")
    dates = pd.bdate_range("2026-01-05", periods=30)
    u = _universe(["510500.SH", "510300.SH"])
    # Identical explosive prices -> no exp overflow, deterministic tie-break picks 510300.SH
    explosive = 1.0 * (2.5 ** np.arange(len(dates)))
    prices = pd.DataFrame(
        {
            "trade_date": list(dates) * 2,
            "security_code": ["510500.SH"] * len(dates) + ["510300.SH"] * len(dates),
            "close": np.concatenate([explosive, explosive]),
        }
    )
    ranked = r2.get_wls_rank(prices, u, lookback=25, annualization_sessions=250.0)
    assert len(ranked) == 2
    assert np.all(np.isfinite(ranked["score_raw"]))

    ctx = _ctx(dates[-1].date().isoformat())
    view = StrategyDataView(prices, u, dates[-1], pd.Timestamp(ctx.known_cutoff))
    # F1-5: "false" must parse as False (not bool("false") == True), so holding 510300.SH still
    # rebalances
    rt_false = _runtime(
        strategy_id="etf_momentum_r2",
        signal_config={
            "implementation": "wls_r2_v1",
            "lookback_days": 25,
            "top_n": 1,
            "skip_if_same_holding": "false",
        },
    )
    p_state = _pstate(ctx.as_of_date, "510300.SH", 100.0, 3)
    res = r2.generate_intent(StrategyRequest(rt_false, ctx, view, portfolio_state=p_state))
    assert res.status == "READY"
    assert list(res.intents["security_code"]) == ["510300.SH"]

    rt_bad = _runtime(
        strategy_id="etf_momentum_r2",
        signal_config={"implementation": "wls_r2_v1", "skip_if_same_holding": "not_a_bool"},
    )
    with pytest.raises(ValueError, match="invalid boolean"):
        r2.generate_intent(StrategyRequest(rt_bad, ctx, view))


@pytest.mark.requires_strategy_lab
def test_etf_momentum_classic_window_alignment_and_exit_threshold() -> None:
    classic = importlib.import_module(
        "etf_strategy_lab.strategies.etf_momentum_classic.etf_momentum_classic"
    )
    # Exact 24 sessions = lookback(21) + reference_days(3)
    dates = pd.bdate_range("2026-01-05", periods=24)
    u = _universe(["510300.SH"])
    closes = np.full(24, 10.0)
    closes[-1] = 9.5  # score = -0.05 < exit_threshold (-0.001)
    prices = pd.DataFrame({"trade_date": dates, "security_code": "510300.SH", "close": closes})
    ranked = classic.get_jk2bt_rank(prices, u, lookback=21, reference_days=3)
    assert len(ranked) == 1
    assert ranked.iloc[0]["score_raw"] == pytest.approx(-0.05)

    ctx = _ctx(dates[-1].date().isoformat())
    view = StrategyDataView(prices, u, dates[-1], pd.Timestamp(ctx.known_cutoff))
    rt = _runtime(
        strategy_id="etf_momentum_classic",
        signal_config={
            "implementation": "jk2bt_classic_v1",
            "lookback_days": 21,
            "reference_average_days": 3,
            "entry_threshold": 0.01,
            "exit_threshold": -0.01,
        },
    )
    p_state = _pstate(ctx.as_of_date, "510300.SH", 10.0, 5)
    # Below exit_threshold -> active liquidation to 100% cash
    res_exit = classic.generate_intent(StrategyRequest(rt, ctx, view, portfolio_state=p_state))
    assert res_exit.status == "READY"
    assert res_exit.intents.empty
    assert res_exit.snapshot is not None
    assert res_exit.snapshot.cash_target_weight == pytest.approx(1.0)

    # Inside hysteresis band (exit_threshold < score <= entry_threshold) -> NO_REBALANCE hold
    closes_mid = np.full(24, 10.0)
    closes_mid[-1] = 10.005  # +0.0005 in (-0.01, 0.01]
    prices_mid = pd.DataFrame(
        {"trade_date": dates, "security_code": "510300.SH", "close": closes_mid}
    )
    view_mid = StrategyDataView(prices_mid, u, dates[-1], pd.Timestamp(ctx.known_cutoff))
    res_hold = classic.generate_intent(StrategyRequest(rt, ctx, view_mid, portfolio_state=p_state))
    assert res_hold.status == "NO_REBALANCE"
    assert "WITHIN_EXIT_HYSTERESIS_BAND" in res_hold.reason_codes


@pytest.mark.requires_strategy_lab
def test_etf_momentum_return_max_weight_no_warning_and_profiles() -> None:
    ret_mod = importlib.import_module(
        "etf_strategy_lab.strategies.etf_momentum_return.etf_momentum_return"
    )
    card = load_card(strategy_bundle_dir("etf_momentum_return") / "strategy.yaml")
    for prof_file in sorted(
        (strategy_bundle_dir("etf_momentum_return") / "profiles").glob("*.yaml")
    ):
        prof = load_profile(
            prof_file,
            strategy_id="etf_momentum_return",
            strategy_version="v2",
            profile_id=prof_file.stem,
        )
        rt = build_runtime_spec(
            card, allocation=1.0, profile_id=prof.profile_id, mode="research", profile=prof
        )
        assert rt.strategy_version == "v2"

    dates = pd.bdate_range("2026-01-05", periods=70)
    u = _universe(["510300.SH", "510500.SH"])
    rng = np.random.default_rng(1)
    prices = pd.DataFrame(
        {
            "trade_date": list(dates) * 2,
            "security_code": ["510300.SH"] * len(dates) + ["510500.SH"] * len(dates),
            "close": np.concatenate(
                [
                    10.0 * np.cumprod(1.0 + rng.normal(0.001, 0.002, len(dates))),
                    10.0 * np.cumprod(1.0 + rng.normal(0.001, 0.02, len(dates))),
                ]
            ),
        }
    )
    ctx = _ctx(dates[-1].date().isoformat())
    view = StrategyDataView(prices, u, dates[-1], pd.Timestamp(ctx.known_cutoff))
    rt = _runtime(
        strategy_id="etf_momentum_return",
        strategy_version="v2",
        signal_config={
            "lookback_days": 20,
            "volatility_window": 20,
            "allocation_volatility_window": 60,
            "top_n": 2,
            "rank_scope": "all",
            "allocation": {"type": "inverse_volatility", "max_weight": 0.4},
        },
        max_single_etf_weight=0.6,
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", FutureWarning)
        res = ret_mod.generate_intent(StrategyRequest(rt, ctx, view))
    assert not [w for w in caught if issubclass(w.category, FutureWarning)]
    assert res.status == "READY"
    assert float(res.intents["target_weight"].max()) <= 0.4 + 1e-9
    assert res.snapshot is not None
    assert res.snapshot.cash_target_weight == pytest.approx(0.2, abs=1e-6)


@pytest.mark.requires_strategy_lab
def test_etf_multi_sleeve_macd_min_months_and_suspension_filter() -> None:
    macd = importlib.import_module(
        "etf_strategy_lab.strategies.etf_multi_sleeve_macd.etf_multi_sleeve_macd"
    )
    # Only 3 completed months -> must return False for MACD(12, 26, 9)
    short_dates = pd.bdate_range("2026-01-02", periods=90)
    short_s = pd.Series(np.linspace(1.0, 2.0, len(short_dates)), index=short_dates)
    assert (
        macd.completed_monthly_macd_pos(short_s, short_dates[-1], fast=12, slow=26, signal=9)
        is False
    )

    # Suspended bond ETF (amount=0 on as_of) must be filtered out and routed to cash ETF
    dates = pd.bdate_range("2024-01-02", periods=320)
    codes = ["159949.SZ", "513100.SH", "510880.SH", "518880.SH", "511010.SH", "511880.SH"]
    u = _universe(codes)
    rows = []
    for c in codes:
        for dt in dates:
            amt = 0.0 if (c == "511010.SH" and dt == dates[-1]) else 1e8
            rows.append({"trade_date": dt, "security_code": c, "close": 10.0, "amount": amt})
    prices = pd.DataFrame(rows)
    idx_df = pd.DataFrame(
        {
            "trade_date": dates,
            "security_code": "000300.SH",
            "close": np.linspace(3000, 3500, len(dates)),
        }
    )
    ctx = _ctx(dates[-1].date().isoformat())
    view = StrategyDataView(
        prices,
        u,
        dates[-1],
        pd.Timestamp(ctx.known_cutoff),
        _dataset_frames={"index_market_daily": idx_df},
    )
    rt = _runtime(
        strategy_id="etf_multi_sleeve_macd", signal_config={"reference_index": "000300.SH"}
    )
    res = macd.generate_intent(StrategyRequest(rt, ctx, view))
    assert res.status == "READY"
    assert "511010.SH" not in set(res.intents["security_code"].astype(str))


@pytest.mark.requires_strategy_lab
def test_etf_premium_discount_raw_price_mode_and_missing_dataset_blocked() -> None:
    prem = importlib.import_module(
        "etf_strategy_lab.strategies.etf_premium_discount.etf_premium_discount"
    )
    card = load_card(strategy_bundle_dir("etf_premium_discount") / "strategy.yaml")
    assert card.raw["signal_definition"]["price_mode"] == "raw"
    for pid in ("jk2bt_v1", "fixture_v1"):
        prof = load_profile(
            strategy_bundle_dir("etf_premium_discount") / f"profiles/{pid}.yaml",
            strategy_id="etf_premium_discount",
            strategy_version="v1",
            profile_id=pid,
        )
        assert prof.raw["signal"]["price_mode"] == "raw"

    dates = pd.bdate_range("2026-06-20", periods=5)
    u = _universe(["510300.SH"])
    prices = pd.DataFrame(
        {"trade_date": dates, "security_code": "510300.SH", "close": 4.0, "amount": 5e7}
    )
    ctx = _ctx(dates[-1].date().isoformat())
    view = StrategyDataView(prices, u, dates[-1], pd.Timestamp(ctx.known_cutoff))
    rt = _runtime(strategy_id="etf_premium_discount", signal_config={"price_mode": "raw"})
    res = prem.generate_intent(StrategyRequest(rt, ctx, view))
    assert res.status == "DATA_BLOCKED"
    assert "NAV_IOPV_UNAVAILABLE" in res.reason_codes


@pytest.mark.requires_strategy_lab
def test_etf_epo_lowcorr_zero_variance_svd_guard_and_cap_boundary() -> None:
    epo = importlib.import_module("etf_strategy_lab.strategies.etf_epo_lowcorr.etf_epo_lowcorr")
    # Constant (zero-variance) columns -> singular covariance/NaN corr must not crash
    returns = pd.DataFrame({"A": [0.0] * 20, "B": [0.0] * 20, "C": [0.01, -0.01] * 10})
    w_anc = epo.epo_anchored_weights(returns, lambda_=10.0, anchor_weight=0.2)
    w_sim = epo.epo_simple_weights(returns, shrinkage=0.6, lambda_=10.0)
    assert sum(w_anc.values()) == pytest.approx(1.0)
    assert sum(w_sim.values()) == pytest.approx(1.0)
    assert all(np.isfinite(v) and v >= 0 for v in w_anc.values())
    assert all(np.isfinite(v) and v >= 0 for v in w_sim.values())

    # cap_weights must not re-normalize above cap when len * cap < 1.0
    capped = epo.cap_weights({"A": 0.8, "B": 0.2}, 0.4)
    assert all(v <= 0.4 + 1e-12 for v in capped.values())


@pytest.mark.requires_strategy_lab
def test_all_weather_es_and_fixed_income_plus_zero_vol_and_missing_base_to_cash() -> None:
    es_mod = importlib.import_module(
        "etf_strategy_lab.strategies.etf_all_weather_es.etf_all_weather_es"
    )
    fi_mod = importlib.import_module(
        "etf_strategy_lab.strategies.etf_fixed_income_plus.etf_fixed_income_plus"
    )

    dates = pd.bdate_range("2026-01-05", periods=50)
    u = _universe(["511010.SH", "518880.SH", "510880.SH"])

    # Static drift band with missing 70% bond base -> 70% must go to cash, NOT scale equity up!
    prices_no_bond = pd.DataFrame(
        {
            "trade_date": list(dates) * 2,
            "security_code": ["518880.SH"] * len(dates) + ["510880.SH"] * len(dates),
            "close": [5.0] * len(dates) + [3.0] * len(dates),
        }
    )
    ctx = _ctx(dates[-1].date().isoformat())
    view_no_bond = StrategyDataView(prices_no_bond, u, dates[-1], pd.Timestamp(ctx.known_cutoff))
    rt_static = _runtime(
        strategy_id="etf_fixed_income_plus",
        signal_config={
            "implementation": "static_drift_band_v1",
            "target_weights": {"511010.SH": 0.70, "518880.SH": 0.20, "510880.SH": 0.10},
        },
        max_single_etf_weight=0.85,
    )
    res_static = fi_mod.generate_intent(StrategyRequest(rt_static, ctx, view_no_bond))
    assert res_static.status == "READY"
    assert res_static.snapshot is not None
    assert res_static.snapshot.cash_target_weight == pytest.approx(0.70, abs=1e-6)
    w_map = dict(
        zip(res_static.intents["security_code"], res_static.intents["target_weight"], strict=True)
    )
    assert w_map["518880.SH"] == pytest.approx(0.20, abs=1e-6)
    assert w_map["510880.SH"] == pytest.approx(0.10, abs=1e-6)

    # Vol balance with one zero-volatility flat ETF -> finite, non-explosive weights
    rng = np.random.default_rng(3)
    prices_zero_vol = pd.DataFrame(
        {
            "trade_date": list(dates) * 2,
            "security_code": ["511010.SH"] * len(dates) + ["518880.SH"] * len(dates),
            "close": np.concatenate(
                [
                    np.full(len(dates), 100.0),
                    5.0 * np.cumprod(1.0 + rng.normal(0.0, 0.01, len(dates))),
                ]
            ),
        }
    )
    view_zv = StrategyDataView(
        prices_zero_vol, u.iloc[:2], dates[-1], pd.Timestamp(ctx.known_cutoff)
    )
    rt_vol = _runtime(
        strategy_id="etf_fixed_income_plus",
        signal_config={"implementation": "vol_balance_v1", "vol_window": 40},
        max_single_etf_weight=0.85,
    )
    res_vol = fi_mod.generate_intent(StrategyRequest(rt_vol, ctx, view_zv))
    assert res_vol.status == "READY"
    assert np.all(np.isfinite(res_vol.intents["target_weight"]))
    # Zero-vol asset gets median variance (equal to the other asset), so 50/50 instead of
    # 99.99/0.01!
    w_vol = dict(
        zip(res_vol.intents["security_code"], res_vol.intents["target_weight"], strict=True)
    )
    assert w_vol["511010.SH"] == pytest.approx(0.50, abs=1e-6)

    # All-weather ES: single eligible ETF with cap=0.60 -> 0.60 ETF + 0.40 cash
    rt_es = _runtime(
        strategy_id="etf_all_weather_es",
        signal_config={"es_window": 20, "tail_alpha": 0.05},
        max_single_etf_weight=0.60,
    )
    single_prices = pd.DataFrame(
        {"trade_date": dates, "security_code": "511010.SH", "close": np.full(len(dates), 100.0)}
    )
    view_es = StrategyDataView(single_prices, u.iloc[:1], dates[-1], pd.Timestamp(ctx.known_cutoff))
    res_es = es_mod.generate_intent(StrategyRequest(rt_es, ctx, view_es))
    assert res_es.status == "READY"
    assert res_es.snapshot is not None
    assert res_es.snapshot.cash_target_weight == pytest.approx(0.40, abs=1e-6)
    assert float(res_es.intents["target_weight"].iloc[0]) == pytest.approx(0.60, abs=1e-6)


@pytest.mark.requires_strategy_lab
def test_contrarian_fear_greed_standard_gate_states_only() -> None:
    fg = importlib.import_module(
        "etf_strategy_lab.strategies.etf_contrarian_fear_greed.etf_contrarian_fear_greed"
    )
    dates = pd.bdate_range("2026-06-20", periods=5)
    u = _universe(["511010.SH", "512100.SH"])
    prices = pd.DataFrame(
        {
            "trade_date": list(dates) * 2,
            "security_code": ["511010.SH"] * len(dates) + ["512100.SH"] * len(dates),
            "close": [100.0] * len(dates) + [2.5] * len(dates),
        }
    )
    idx = pd.DataFrame({"trade_date": dates, "security_code": "000001.SH", "close": [3000.0] * 5})
    ctx = _ctx(dates[-1].date().isoformat())
    view = StrategyDataView(
        prices,
        u,
        dates[-1],
        pd.Timestamp(ctx.known_cutoff),
        _dataset_frames={"index_market_daily": idx},
    )
    rt = _runtime(
        strategy_id="etf_contrarian_fear_greed",
        signal_config={"reference_index": "000001.XSHG", "hold_sessions": 5},
    )
    # Holding bond -> observation gate_state must be RISK_OFF (not RISK_OFF_HOLD)
    p_bond = _pstate(ctx.as_of_date, "511010.SH", 100.0, 3)
    res_bond = fg.generate_intent(StrategyRequest(rt, ctx, view, portfolio_state=p_bond))
    assert res_bond.status == "NO_REBALANCE"
    assert set(res_bond.observations["gate_state"]) == {"RISK_OFF"}

    # Holding equity within window -> observation gate_state must be RISK_ON (not RISK_ON_HOLD)
    p_eq = _pstate(ctx.as_of_date, "512100.SH", 2.5, 2)
    res_eq = fg.generate_intent(StrategyRequest(rt, ctx, view, portfolio_state=p_eq))
    assert res_eq.status == "NO_REBALANCE"
    assert set(res_eq.observations["gate_state"]) == {"RISK_ON"}


def test_universe_memberships_canonical_sh_sz_suffixes() -> None:
    raw = yaml.safe_load(
        (REPO_ROOT / "config/universe_memberships.yaml").read_text(encoding="utf-8")
    )
    for name, entry in raw["universes"].items():
        for field in ("tradable_codes", "signal_only_codes"):
            for code in entry.get(field, []) or []:
                assert str(code).endswith((".SH", ".SZ")), (
                    f"{name}.{field} has non-canonical code: {code}"
                )


@pytest.mark.parametrize(
    "strategy_id",
    [
        "etf_all_weather_es",
        "etf_bbi_broad",
        "etf_contrarian_fear_greed",
        "etf_epo_lowcorr",
        "etf_fixed_income_plus",
        "etf_industry_rotation",
        "etf_momentum_classic",
        "etf_momentum_r2",
        "etf_momentum_return",
        "etf_momentum_rsrs",
        "etf_multi_sleeve_macd",
        "etf_premium_discount",
    ],
)
@pytest.mark.requires_strategy_lab
def test_all_12_strategies_survive_extreme_dirty_data_without_crash(strategy_id: str) -> None:
    mod = importlib.import_module(f"etf_strategy_lab.strategies.{strategy_id}.{strategy_id}")
    card = load_card(strategy_bundle_dir(strategy_id) / "strategy.yaml")
    rt = build_runtime_spec(card, allocation=1.0, profile_id="dirty_test", mode="research")

    dates = pd.bdate_range("2026-01-05", periods=40)
    codes = ["510300.SH", "510500.SH", "511010.SH", "512100.SH"]
    u = _universe(codes)
    dirty_vals = [0.0, -5.0, float("nan"), float("inf"), float("-inf"), 10.0, 10.0, 10.0]
    rows = []
    for c in codes:
        for i, dt in enumerate(dates):
            rows.append(
                {
                    "trade_date": dt,
                    "security_code": c,
                    "close": dirty_vals[i % len(dirty_vals)],
                    "amount": 0.0 if i % 2 == 0 else float("nan"),
                }
            )
    prices = pd.DataFrame(rows)
    idx = pd.DataFrame(
        {
            "trade_date": dates,
            "security_code": "000300.SH",
            "high": [0.0, float("nan"), 10.0, float("inf")] * 10,
            "low": [0.0, float("nan"), 10.0, -1.0] * 10,
            "close": [0.0, float("nan"), 10.0, float("inf")] * 10,
        }
    )
    nav = pd.DataFrame(
        {
            "trade_date": list(dates) * len(codes),
            "security_code": np.repeat(codes, len(dates)),
            "nav": [0.0, -1.0, float("nan"), float("inf")] * (10 * len(codes)),
        }
    )
    ctx = _ctx(dates[-1].date().isoformat())
    view = StrategyDataView(
        prices,
        u,
        dates[-1],
        pd.Timestamp(ctx.known_cutoff),
        _dataset_frames={"index_market_daily": idx, "etf_nav_iopv": nav},
    )
    try:
        res = mod.generate_intent(StrategyRequest(rt, ctx, view))
    except ValueError as exc:
        assert "etf_market_daily contains invalid" in str(exc)
        return
    assert res.status in {"READY", "NO_REBALANCE", "DATA_BLOCKED"}
    if not res.intents.empty:
        weights = pd.to_numeric(res.intents["target_weight"], errors="coerce")
        assert np.all(np.isfinite(weights))
        assert (weights >= 0).all()
