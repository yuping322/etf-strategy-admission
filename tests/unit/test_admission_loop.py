"""Comprehensive unit, adversarial, and CLI E2E tests for the ETF admission closed loop."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
import yaml

from etf_strategy_admission.admission.causality import replay_strategy_weights, run_gate1
from etf_strategy_admission.admission.gates import (
    ETFReplayConfig,
    compute_blp_dsr,
    compute_cscv_pbo,
    run_gate2,
    run_gate3,
    run_gate4,
    simulate_etf_weights_replay,
)
from etf_strategy_admission.admission.hashing import (
    CASH_SENTINEL_SYMBOL,
    compute_logic_sha256,
    normalize_weights_frame,
)
from etf_strategy_admission.admission.passport_verify import verify_etf_passport
from etf_strategy_admission.admission.pipeline import run_admission_check
from etf_strategy_admission.admission.trial_ledger import TrialLedger
from etf_strategy_admission.cli import main as cli_main
from etf_strategy_admission.dependency.registry_lock import (
    LEGACY_GRANDFATHERED_STRATEGIES,
    SCHEMA_VERSION_V1_1,
    build_registry_lock,
    verify_combo_admission_whitelist,
    verify_registry_lock,
    write_registry_lock,
)
from etf_strategy_admission.registry import (
    RegisteredStrategy,
    StrategyRegistry,
    discover_installed_strategy_registry,
)
from etf_strategy_admission.strategy_api import StrategyRequest, make_target_portfolio
from tests.strategy_lab_support import strategy_bundle_dir

REPO_ROOT = Path(__file__).resolve().parents[2]


def _build_anchor_universe() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "security_code": "512890.SH",
                "asset_type": "etf",
                "sleeve": "core_equity",
                "tracking_index_id": "H30269.CSI",
                "clone_group_id": "CSI_DIV_LOWVOL",
            },
            {
                "security_code": "510880.SH",
                "asset_type": "etf",
                "sleeve": "broad_style",
                "tracking_index_id": "SSE_DIVIDEND",
                "clone_group_id": "SSE_DIVIDEND",
            },
            {
                "security_code": "512880.SH",
                "asset_type": "etf",
                "sleeve": "sector_theme",
                "tracking_index_id": "CSI_ALL_SECURITIES",
                "clone_group_id": "CSI_ALL_SECURITIES",
            },
            {
                "security_code": "511880.SH",
                "asset_type": "etf",
                "sleeve": "defensive",
                "tracking_index_id": "MONEY_MARKET",
                "clone_group_id": "MONEY_MARKET",
            },
        ]
    )


def _build_mean_reverting_etf_prices(n_days: int = 340) -> pd.DataFrame:
    """Build deterministic mean-reverting ETF prices for causal grid timing alpha tests."""
    dates = pd.bdate_range("2022-01-04", periods=n_days)
    t = np.arange(n_days, dtype=float)
    series_map = {
        "512890.SH": (
            1.00 * (1.0 + 0.0005 * t) * (1.0 + 0.11 * np.tanh(4.0 * np.sin(2.0 * np.pi * t / 18.0)))
        ),
        "510880.SH": (
            2.40 * (1.0 + 0.0004 * t) * (1.0 + 0.10 * np.tanh(4.0 * np.cos(2.0 * np.pi * t / 20.0)))
        ),
        "512880.SH": (
            1.00 * (1.0 + 0.0003 * t) * (1.0 + 0.15 * np.tanh(4.0 * np.sin(2.0 * np.pi * t / 16.0)))
        ),
        "511880.SH": 100.0 * (1.00010**t),
    }
    rows: list[dict[str, Any]] = []
    for code, closes in series_map.items():
        for dt, cl in zip(dates, closes):
            rows.append(
                {
                    "trade_date": dt,
                    "security_code": code,
                    "open": float(cl),
                    "high": float(cl * 1.005),
                    "low": float(cl * 0.995),
                    "close": float(cl),
                    "amount": 500_000_000.0,
                }
            )
    return pd.DataFrame(rows)


def test_logic_sha256_ignores_docstrings_but_detects_logic_and_profile_changes(
    tmp_path: Path,
) -> None:
    mod = tmp_path / "strat.py"
    card = tmp_path / "strategy.yaml"
    prof = tmp_path / "profile.yaml"
    card.write_text("strategy_id: demo\nversion: v1\n", encoding="utf-8")
    prof.write_text("profile_id: p1\nspan: 120\n", encoding="utf-8")

    mod.write_text('"""Old module doc."""\ndef run(x):\n    """Old doc."""\n    return x + 1\n')
    h1 = compute_logic_sha256(module_path=mod, card_path=card, profile_path=prof)

    mod.write_text('"""Updated module doc."""\ndef run(x):\n    """New doc."""\n    return x + 1\n')
    h2 = compute_logic_sha256(module_path=mod, card_path=card, profile_path=prof)
    assert h1 == h2

    mod.write_text('"""Updated module doc."""\ndef run(x):\n    return x + 2\n')
    h3 = compute_logic_sha256(module_path=mod, card_path=card, profile_path=prof)
    assert h3 != h1

    mod.write_text('"""Old module doc."""\ndef run(x):\n    return x + 1\n')
    prof.write_text("profile_id: p1\nspan: 140\n", encoding="utf-8")
    h4 = compute_logic_sha256(module_path=mod, card_path=card, profile_path=prof)
    assert h4 != h1

    # B-04: missing strategy module fails closed
    with pytest.raises(FileNotFoundError):
        compute_logic_sha256(module_path=None, card_path=card, profile_path=prof)
    with pytest.raises(FileNotFoundError):
        compute_logic_sha256(
            module_path=tmp_path / "nonexistent.py", card_path=card, profile_path=prof
        )


def test_trial_ledger_monotonic_upstream_floor_and_persistence(tmp_path: Path) -> None:
    ledger = TrialLedger(tmp_path / "etf_trial_ledger.jsonl")
    l1, u1, eff1 = ledger.effective_trial_count(
        experiment_family="etf_anchor_wide_grid", upstream_trials=165
    )
    assert (l1, u1, eff1) == (1, 165, 165)

    ledger.record(
        experiment_family="etf_anchor_wide_grid",
        strategy_id="etf_anchor_wide_grid",
        strategy_version="v1",
        profile_id="div_lowvol_broker_combo_v1",
        verdict="PASS",
        sharpe=1.5,
        upstream_trials_reported=165,
        effective_trials_used=eff1,
        logic_sha256="abc123",
    )

    l2, u2, eff2 = ledger.effective_trial_count(
        experiment_family="etf_anchor_wide_grid", upstream_trials=1
    )
    assert l2 == 2
    assert u2 == 165
    assert eff2 == 165
    assert ledger.count_trials(experiment_family="etf_anchor_wide_grid") == 1

    # Non-finite sharpe rejected
    with pytest.raises(ValueError, match="finite"):
        ledger.record(
            experiment_family="f",
            strategy_id="s",
            strategy_version="v1",
            profile_id="p",
            verdict="PASS",
            sharpe=float("nan"),
        )


@pytest.mark.requires_strategy_lab
def test_gate1_passes_causal_etf_anchor_wide_grid_and_catches_lookahead_leakage(
    tmp_path: Path,
) -> None:
    universe = _build_anchor_universe()
    prices = _build_mean_reverting_etf_prices(n_days=260)
    registry = discover_installed_strategy_registry(universe)
    reg = registry.resolve("etf_anchor_wide_grid", "v1")

    full_w = replay_strategy_weights(
        reg,
        profile_id="div_lowvol_broker_combo_v1",
        prices=prices,
        instruments=universe,
    )
    g1 = run_gate1(
        registered=reg,
        profile_id="div_lowvol_broker_combo_v1",
        full_weights=full_w,
        prices=prices,
        instruments=universe,
    )
    assert g1.passed is True
    assert g1.causality_5cutoff_pass is True
    assert g1.determinism_0seed_pass is True
    assert len(g1.cutoffs_checked) == 5

    g1_fix = run_gate1(
        registered=reg,
        profile_id="fixture_v1",
        full_weights=full_w,
        prices=prices,
        instruments=universe,
    )
    assert g1_fix.passed is False
    assert any("FIXTURE_PROFILE_FORBIDDEN" in r for r in g1_fix.reasons)

    # B-06: short active history fails Gate 1 (not soft warning)
    short_w = full_w.loc[full_w["date"].isin(sorted(full_w["date"].unique())[:5])].copy()
    g1_short = run_gate1(
        registered=reg,
        profile_id="div_lowvol_broker_combo_v1",
        full_weights=short_w,
        prices=prices,
        instruments=universe,
    )
    assert g1_short.passed is False
    assert g1_short.causality_5cutoff_pass is False

    full_close_mean = float(prices.loc[prices["security_code"] == "512890.SH", "close"].mean())

    def leaky_strategy(request: StrategyRequest) -> Any:
        hist = request.data.history(["512890.SH", "511880.SH"])
        sub = hist.loc[hist["security_code"] == "512890.SH"]
        n_obs = len(sub)
        wt = 0.80 if (n_obs > 200 and full_close_mean > 0) else 0.30
        ranked = pd.DataFrame(
            [
                {
                    "security_code": "512890.SH",
                    "sleeve": "core_equity",
                    "tracking_index_id": "H30269.CSI",
                    "clone_group_id": "CSI_DIV_LOWVOL",
                    "target_weight": wt,
                    "score_raw": wt,
                    "score": wt,
                    "rank_pct": 1.0,
                },
                {
                    "security_code": "511880.SH",
                    "sleeve": "defensive",
                    "tracking_index_id": "MONEY_MARKET",
                    "clone_group_id": "MONEY_MARKET",
                    "target_weight": 1.0 - wt,
                    "score_raw": 1.0 - wt,
                    "score": 1.0 - wt,
                    "rank_pct": 0.5,
                },
            ]
        )
        return make_target_portfolio(request, ranked, cash_target_weight=0.0)

    leaky_reg = RegisteredStrategy(
        strategy_id=reg.strategy_id,
        version=reg.version,
        card_path=reg.card_path,
        strategy=leaky_strategy,
        bundle_root=reg.bundle_root,
        profile_paths=reg.profile_paths,
        data_requirements_path=reg.data_requirements_path,
        strategy_entrypoint=reg.strategy_entrypoint,
    )
    poisoned_full = replay_strategy_weights(
        leaky_reg,
        profile_id="div_lowvol_broker_combo_v1",
        prices=prices,
        instruments=universe,
    )
    early_mask = poisoned_full["date"] <= sorted(poisoned_full["date"].unique())[40]
    poisoned_full.loc[early_mask & (poisoned_full["symbol"] == "512890.SH"), "target_weight"] = 0.55
    poisoned_full.loc[early_mask & (poisoned_full["symbol"] == "511880.SH"), "target_weight"] = 0.45
    g1_leaky = run_gate1(
        registered=leaky_reg,
        profile_id="div_lowvol_broker_combo_v1",
        full_weights=poisoned_full,
        prices=prices,
        instruments=universe,
    )
    assert g1_leaky.passed is False
    assert any("LOOKAHEAD_LEAKAGE" in r or "NONDETERMINISTIC" in r for r in g1_leaky.reasons)


def test_b01_open_to_open_zero_lookahead_and_b02_rotation_exit_and_full_cash() -> None:
    # B-01: intraday spike on day 1 (open=1.0 -> close=2.0) where next open stays 2.0
    # A signal decided at day 1 close fills at day 2 open (=2.0) and MUST earn 0% return.
    dates = pd.bdate_range("2024-01-02", periods=6)
    opens = [1.0, 1.0, 2.0, 2.0, 2.0, 2.0]
    closes = [1.0, 2.0, 2.0, 2.0, 2.0, 2.0]
    prices = pd.DataFrame(
        {
            "trade_date": dates,
            "security_code": "510300.SH",
            "open": opens,
            "high": closes,
            "low": opens,
            "close": closes,
            "amount": 1e9,
        }
    )
    weights = pd.DataFrame(
        {
            "date": [dates[1].strftime("%Y-%m-%d")],
            "symbol": ["510300.SH"],
            "target_weight": [1.0],
            "cash_target_weight": [0.0],
        }
    )
    res = simulate_etf_weights_replay(
        weights,
        prices,
        config=ETFReplayConfig(commission_rate=0.0, slippage_bps=0.0),
        benchmark_mode="absolute",
    )
    assert float((1.0 + res.daily_returns_1x).prod() - 1.0) == pytest.approx(0.0, abs=1e-12)

    # B-02: rotation exits previous symbol (no phantom leverage) & __CASH__ zeroes all risk
    rot_prices = pd.concat(
        [
            pd.DataFrame(
                {
                    "trade_date": dates,
                    "security_code": "510300.SH",
                    "open": 1.0,
                    "close": 1.0,
                    "amount": 1e9,
                }
            ),
            pd.DataFrame(
                {
                    "trade_date": dates,
                    "security_code": "512880.SH",
                    "open": [1.0, 1.0, 1.0, 1.0, 2.0, 2.0],
                    "close": [1.0, 1.0, 1.0, 1.0, 2.0, 2.0],
                    "amount": 1e9,
                }
            ),
        ],
        ignore_index=True,
    )
    # Day 0: hold 510300=1.0; Day 1: rotate to 512880=1.0; Day 2: explicit __CASH__
    rot_w = pd.DataFrame(
        [
            {
                "date": dates[0].strftime("%Y-%m-%d"),
                "symbol": "510300.SH",
                "target_weight": 1.0,
                "cash_target_weight": 0.0,
            },
            {
                "date": dates[1].strftime("%Y-%m-%d"),
                "symbol": "512880.SH",
                "target_weight": 1.0,
                "cash_target_weight": 0.0,
            },
            {
                "date": dates[2].strftime("%Y-%m-%d"),
                "symbol": CASH_SENTINEL_SYMBOL,
                "target_weight": 0.0,
                "cash_target_weight": 1.0,
            },
        ]
    )
    rot_res = simulate_etf_weights_replay(
        rot_w,
        rot_prices,
        config=ETFReplayConfig(commission_rate=0.0, slippage_bps=0.0),
        benchmark_mode="absolute",
    )
    # Because __CASH__ on day 2 fills at day 3 open, the +100% jump on day 4 open must NOT be earned
    assert float(rot_res.daily_returns_1x.loc[dates[4]]) == pytest.approx(0.0, abs=1e-12)


def test_b06_b09_fail_closed_edge_cases_and_tz_aware_dates() -> None:
    # B-06: compute_cscv_pbo fails closed to 1.0 on short/invalid series
    assert compute_cscv_pbo(pd.Series([0.01] * 10)) == pytest.approx(1.0)
    assert compute_cscv_pbo(pd.Series([0.01, np.inf] * 40)) == pytest.approx(1.0)

    # W-02: normalize_weights_frame rejects NaT and NaN cash_target_weight
    with pytest.raises(ValueError, match="NaT"):
        normalize_weights_frame(
            pd.DataFrame(
                {
                    "date": ["not-a-date"],
                    "symbol": ["510300.SH"],
                    "target_weight": [1.0],
                    "cash_target_weight": [0.0],
                }
            )
        )
    with pytest.raises(ValueError, match="cash_target_weight"):
        normalize_weights_frame(
            pd.DataFrame(
                {
                    "date": ["2024-01-02"],
                    "symbol": ["510300.SH"],
                    "target_weight": [0.5],
                    "cash_target_weight": [float("nan")],
                }
            )
        )

    # B-09: tz-aware trade_date and known_at filtering do not crash
    tz_dates = pd.bdate_range("2024-01-02", periods=30, tz="Asia/Shanghai")
    px_tz = pd.DataFrame(
        {
            "trade_date": tz_dates,
            "security_code": "512890.SH",
            "open": 1.0,
            "high": 1.01,
            "low": 0.99,
            "close": 1.0,
            "amount": 1e8,
        }
    )
    w_tz = pd.DataFrame(
        {
            "date": [tz_dates[0]],
            "symbol": ["512890.SH"],
            "target_weight": [0.5],
            "cash_target_weight": [0.5],
        }
    )
    res_tz = simulate_etf_weights_replay(
        w_tz,
        px_tz,
        config=ETFReplayConfig(commission_rate=0.0, slippage_bps=0.0),
    )
    assert len(res_tz.daily_returns_1x) == 30


@pytest.mark.requires_strategy_lab
def test_gate2_gate3_gate4_statistics_and_orthogonality() -> None:
    universe = _build_anchor_universe()
    prices = _build_mean_reverting_etf_prices(n_days=340)
    registry = discover_installed_strategy_registry(universe)
    reg = registry.resolve("etf_anchor_wide_grid", "v1")
    from etf_strategy_admission.cards import load_card

    card = load_card(reg.card_path)
    weights = replay_strategy_weights(
        reg,
        profile_id="div_lowvol_broker_combo_v1",
        prices=prices,
        instruments=universe,
    )
    replay = simulate_etf_weights_replay(
        weights,
        prices,
        config=ETFReplayConfig(stamp_duty_rate=0.0),
        benchmark_mode="same_avg_weight_bh",
    )
    assert replay.excess_cagr_2x > 0.0

    g2 = run_gate2(card=card, replay=replay)
    assert g2.passed is True

    g3 = run_gate3(replay=replay, n_trials=10)
    assert g3.passed is True
    assert g3.pbo_cscv < 0.50
    assert g3.dsr >= 0.95
    assert g3.placebo_pvalue < 0.05

    rng = np.random.default_rng(42)
    noise = pd.Series(rng.normal(0.0, 0.01, size=500))
    assert compute_blp_dsr(noise, n_trials=50) < 0.95
    assert compute_cscv_pbo(noise) > 0.10

    ref_high = pd.DataFrame({"COMBO_G": replay.daily_returns_1x})
    g4_high = run_gate4(replay=replay, reference_returns=ref_high, ortho_scope="incremental")
    assert g4_high.passed is False
    assert any("CORRELATION_TOO_HIGH" in r for r in g4_high.reasons)

    # Zero-variance reference fails closed (B-06)
    ref_flat = pd.DataFrame({"FLAT": pd.Series(0.0, index=replay.daily_returns_1x.index)})
    g4_flat = run_gate4(replay=replay, reference_returns=ref_flat, ortho_scope="incremental")
    assert g4_flat.passed is False
    assert any("ORTHO_NO_FINITE_CORRELATION" in r for r in g4_flat.reasons)

    rng2 = np.random.default_rng(7)
    ref_low = pd.DataFrame(
        {
            "COMBO_G": pd.Series(
                rng2.normal(0.0002, 0.004, size=len(replay.daily_returns_1x)),
                index=replay.daily_returns_1x.index,
            )
        }
    )
    g4_low = run_gate4(replay=replay, reference_returns=ref_low, ortho_scope="incremental")
    assert g4_low.passed is True
    assert g4_low.max_corr <= 0.75

    g4_standalone = run_gate4(replay=replay, ortho_scope="standalone_new_track")
    assert g4_standalone.passed is True
    assert "INFO:STANDALONE_NEW_TRACK_ONLY" in g4_standalone.soft_warnings


@pytest.mark.requires_strategy_lab
def test_passport_verify_detects_tampering_expiry_missing_reg_and_traversal(
    tmp_path: Path,
) -> None:
    universe = _build_anchor_universe()
    prices = _build_mean_reverting_etf_prices(n_days=340)
    registry = discover_installed_strategy_registry(universe)
    reg = registry.resolve("etf_anchor_wide_grid", "v1")

    outcome = run_admission_check(
        registered=reg,
        profile_id="div_lowvol_broker_combo_v1",
        prices=prices,
        instruments=universe,
        project_root=REPO_ROOT,
        passports_dir=tmp_path / "passports",
        ledger_path=tmp_path / "ledger.jsonl",
        upstream_trials=10,
        benchmark_mode="same_avg_weight_bh",
        ortho_scope="standalone_new_track",
    )
    assert outcome.passport.verdict == "PASS"
    assert "__v1__" in outcome.passport_path.name

    ok = verify_etf_passport(
        outcome.passport_path,
        project_root=REPO_ROOT,
        registered=reg,
        verify_logic=True,
        verify_weights=True,
    )
    assert ok.valid is True

    # B-03: verify_logic=True with registered=None MUST fail closed
    missing_reg = verify_etf_passport(
        outcome.passport_path,
        project_root=REPO_ROOT,
        registered=None,
        verify_logic=True,
        verify_weights=False,
    )
    assert missing_reg.valid is False
    assert "REGISTERED_STRATEGY_MISSING_FOR_LOGIC_CHECK" in missing_reg.errors

    # Expiry check fails when `now` is past `expires_at`
    future = datetime.now(timezone.utc) + timedelta(days=365)
    exp_res = verify_etf_passport(
        outcome.passport_path,
        project_root=REPO_ROOT,
        registered=reg,
        now=future,
    )
    assert exp_res.valid is False
    assert any("PASSPORT_EXPIRED" in e for e in exp_res.errors)

    # B-07: path traversal in weights_path rejected cleanly
    raw_p = json.loads(outcome.passport_path.read_text(encoding="utf-8"))
    trav_p = dict(raw_p, weights_path="../../etc/passwd")
    trav_file = tmp_path / "trav.passport.json"
    trav_file.write_text(json.dumps(trav_p), encoding="utf-8")
    trav_res = verify_etf_passport(
        trav_file,
        project_root=REPO_ROOT,
        registered=reg,
        verify_logic=True,
        verify_weights=True,
    )
    assert trav_res.valid is False
    assert any("WEIGHTS_PATH_TRAVERSAL" in e for e in trav_res.errors)

    # Tamper weights parquet -> WEIGHTS_TAMPERED
    w_df = pd.read_parquet(outcome.weights_path)
    w_df.loc[w_df.index[0], "target_weight"] = 0.9999
    w_df.to_parquet(outcome.weights_path, index=False)
    tampered_w = verify_etf_passport(
        outcome.passport_path,
        project_root=REPO_ROOT,
        registered=reg,
        verify_logic=True,
        verify_weights=True,
    )
    assert tampered_w.valid is False
    assert any("WEIGHTS_TAMPERED" in e for e in tampered_w.errors)

    # Corrupt weights parquet -> returns valid=False instead of raising
    outcome.weights_path.write_text("not-a-parquet-file", encoding="utf-8")
    corrupt_w = verify_etf_passport(
        outcome.passport_path,
        project_root=REPO_ROOT,
        registered=reg,
        verify_logic=False,
        verify_weights=True,
    )
    assert corrupt_w.valid is False
    assert any("WEIGHTS_READ_OR_HASH_ERROR" in e for e in corrupt_w.errors)

    # Tamper logic_sha256 -> LOGIC_TAMPERED
    raw_p["logic_sha256"] = "0" * 64
    bad_p = tmp_path / "bad_logic.passport.json"
    bad_p.write_text(json.dumps(raw_p), encoding="utf-8")
    tampered_l = verify_etf_passport(
        bad_p,
        project_root=REPO_ROOT,
        registered=reg,
        verify_logic=True,
        verify_weights=False,
    )
    assert tampered_l.valid is False
    assert any("LOGIC_TAMPERED" in e for e in tampered_l.errors)


@pytest.mark.requires_strategy_lab
def test_b10_reject_does_not_clobber_existing_pass_passport(tmp_path: Path) -> None:
    universe = _build_anchor_universe()
    prices = _build_mean_reverting_etf_prices(n_days=340)
    registry = discover_installed_strategy_registry(universe)
    reg = registry.resolve("etf_anchor_wide_grid", "v1")
    passports_dir = tmp_path / "passports"
    ledger_path = tmp_path / "ledger.jsonl"

    ok = run_admission_check(
        registered=reg,
        profile_id="div_lowvol_broker_combo_v1",
        prices=prices,
        instruments=universe,
        project_root=REPO_ROOT,
        passports_dir=passports_dir,
        ledger_path=ledger_path,
        upstream_trials=10,
        ortho_scope="standalone_new_track",
    )
    assert ok.passport.verdict == "PASS"
    orig_text = ok.passport_path.read_text(encoding="utf-8")

    # Force REJECT via unreachable DSR thresholds (min_nw_tstat alone yields WATCH tier)
    rej = run_admission_check(
        registered=reg,
        profile_id="div_lowvol_broker_combo_v1",
        prices=prices,
        instruments=universe,
        project_root=REPO_ROOT,
        passports_dir=passports_dir,
        ledger_path=ledger_path,
        upstream_trials=10,
        ortho_scope="standalone_new_track",
        pass_dsr=1.01,
        watch_dsr=1.01,
    )
    assert rej.passport.verdict == "REJECT"
    assert rej.passport_path != ok.passport_path
    assert ok.passport_path.read_text(encoding="utf-8") == orig_text


@pytest.mark.requires_strategy_lab
def test_registry_lock_v1_1_enforces_passport_and_hardened_combo_whitelist(
    tmp_path: Path,
) -> None:
    universe = _build_anchor_universe()
    prices = _build_mean_reverting_etf_prices(n_days=340)
    registry = discover_installed_strategy_registry(universe)
    assert len(LEGACY_GRANDFATHERED_STRATEGIES) == 33

    with pytest.raises(ValueError, match="PASSPORT_REQUIRED"):
        build_registry_lock(
            registry,
            project_root=REPO_ROOT,
            require_passport=True,
            passports_dir=tmp_path / "empty_passports",
        )

    reg = registry.resolve("etf_anchor_wide_grid", "v1")
    passports_dir = tmp_path / "passports"
    outcome = run_admission_check(
        registered=reg,
        profile_id="div_lowvol_broker_combo_v1",
        prices=prices,
        instruments=universe,
        project_root=REPO_ROOT,
        passports_dir=passports_dir,
        ledger_path=tmp_path / "ledger.jsonl",
        upstream_trials=10,
        ortho_scope="standalone_new_track",
    )
    assert outcome.passport.verdict == "PASS"

    # New non-grandfathered strategy (etf_ashare_bab_erp_quality) still blocks full v1.1 lock
    with pytest.raises(ValueError, match="PASSPORT_REQUIRED"):
        build_registry_lock(
            registry,
            project_root=REPO_ROOT,
            require_passport=True,
            passports_dir=passports_dir,
        )

    scoped_registry = StrategyRegistry()
    for item in registry.list():
        if (
            item.strategy_id in LEGACY_GRANDFATHERED_STRATEGIES
            or item.strategy_id == "etf_anchor_wide_grid"
        ):
            scoped_registry.register(item)

    lock_path = tmp_path / "strategy_registry.lock.v1_1.yaml"
    write_registry_lock(
        scoped_registry,
        project_root=REPO_ROOT,
        output=lock_path,
        require_passport=True,
        passports_dir=passports_dir,
    )
    lock_raw = yaml.safe_load(lock_path.read_text(encoding="utf-8"))
    assert lock_raw["schema_version"] == SCHEMA_VERSION_V1_1

    receipt = verify_registry_lock(
        lock_path,
        scoped_registry,
        project_root=REPO_ROOT,
        require_passport=True,
        verify_weights=True,
    )
    assert receipt["status"] == "PASS"
    assert receipt["strategy_count"] == 34

    # B-05: combo whitelist rejects v1.0 lock, empty entries, and missing profile_id
    v1_lock = REPO_ROOT / "dependency" / "strategy_registry.lock.yaml"
    combo_ok = tmp_path / "combo_ok.yaml"
    combo_ok.write_text(
        yaml.safe_dump(
            {
                "strategies": [
                    {
                        "strategy_id": "etf_anchor_wide_grid",
                        "profile_id": "div_lowvol_broker_combo_v1",
                    },
                    {"strategy_id": "etf_momentum_r2", "profile_id": "default"},
                ]
            }
        ),
        encoding="utf-8",
    )
    assert verify_combo_admission_whitelist(combo_ok, lock_path)["status"] == "PASS"
    assert verify_combo_admission_whitelist(combo_ok, v1_lock)["status"] == "BLOCK"

    combo_empty = tmp_path / "combo_empty.yaml"
    combo_empty.write_text(yaml.safe_dump({"strategy_weights": {}}), encoding="utf-8")
    assert verify_combo_admission_whitelist(combo_empty, lock_path)["status"] == "BLOCK"

    combo_no_prof = tmp_path / "combo_no_prof.yaml"
    combo_no_prof.write_text(
        yaml.safe_dump({"strategies": [{"strategy_id": "etf_anchor_wide_grid"}]}),
        encoding="utf-8",
    )
    assert verify_combo_admission_whitelist(combo_no_prof, lock_path)["status"] == "BLOCK"

    # Modified grandfathered strategy triggers GRANDFATHERED_MODIFIED_REQUIRES_PASSPORT
    for entry in lock_raw["strategies"]:
        if entry["strategy_id"] == "etf_momentum_r2":
            entry["strategy_module_sha256"] = "modified_hash"
            break
    mutated_lock = tmp_path / "mutated.lock.yaml"
    mutated_lock.write_text(yaml.safe_dump(lock_raw, sort_keys=False), encoding="utf-8")
    mut_receipt = verify_registry_lock(
        mutated_lock,
        scoped_registry,
        project_root=REPO_ROOT,
        require_passport=True,
    )
    assert mut_receipt["status"] == "BLOCK"
    assert any(
        "GRANDFATHERED_MODIFIED_REQUIRES_PASSPORT:etf_momentum_r2/v1" in issue
        for issue in mut_receipt["issues"]
    )

    combo_bad = tmp_path / "combo_bad.yaml"
    combo_bad.write_text(
        yaml.safe_dump(
            {
                "strategies": [
                    {
                        "strategy_id": "etf_anchor_wide_grid",
                        "profile_id": "div_510880_ema250_v1",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    bad_wl = verify_combo_admission_whitelist(combo_bad, lock_path)
    assert bad_wl["status"] == "BLOCK"
    assert (
        "PROFILE_NOT_PASSPORT_APPROVED:etf_anchor_wide_grid/div_510880_ema250_v1"
        in bad_wl["issues"]
    )


@pytest.mark.requires_strategy_lab
def test_cli_e2e_admit_check_passport_verify_and_registry_lock(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prices = _build_mean_reverting_etf_prices(n_days=340)
    universe = _build_anchor_universe()
    prices_pq = tmp_path / "prices.parquet"
    inst_pq = tmp_path / "instruments.parquet"
    prices.to_parquet(prices_pq, index=False)
    universe.to_parquet(inst_pq, index=False)

    passports_dir = tmp_path / "passports"
    ledger_path = tmp_path / "etf_trial_ledger.jsonl"
    lock_path = tmp_path / "strategy_registry.lock.yaml"

    mini_root = tmp_path / "mini_repo"
    for sid in ("etf_anchor_wide_grid", "etf_momentum_r2"):
        shutil.copytree(strategy_bundle_dir(sid), mini_root / "strategies" / sid)

    # B-08: missing explicit data source returns exit code 2 (no silent fixture fallback)
    rc_missing = cli_main(
        [
            "admit-check",
            "--strategy",
            "etf_anchor_wide_grid",
            "--profile",
            "div_lowvol_broker_combo_v1",
            "--project-root",
            str(mini_root),
        ]
    )
    assert rc_missing == 2
    capsys.readouterr()

    rc1 = cli_main(
        [
            "admit-check",
            "--strategy",
            "etf_anchor_wide_grid",
            "--version",
            "v1",
            "--profile",
            "div_lowvol_broker_combo_v1",
            "--project-root",
            str(mini_root),
            "--prices-parquet",
            str(prices_pq),
            "--instruments-parquet",
            str(inst_pq),
            "--passports-dir",
            str(passports_dir),
            "--ledger",
            str(ledger_path),
            "--upstream-trials",
            "10",
            "--ortho-scope",
            "standalone_new_track",
        ]
    )
    assert rc1 == 0
    admit_out = json.loads(capsys.readouterr().out)
    assert len(admit_out["data_snapshot_sha256"]) == 64

    passport_file = (
        passports_dir / "etf_anchor_wide_grid__v1__div_lowvol_broker_combo_v1.passport.json"
    )
    assert passport_file.is_file()
    assert ledger_path.is_file()

    rc2 = cli_main(
        [
            "passport-verify",
            "--passport",
            str(passport_file),
            "--project-root",
            str(mini_root),
            "--verify-weights",
        ]
    )
    assert rc2 == 0
    capsys.readouterr()

    rc3 = cli_main(
        [
            "registry-lock",
            "--project-root",
            str(mini_root),
            "--output",
            str(lock_path),
            "--require-passport",
            "--passports-dir",
            str(passports_dir),
        ]
    )
    assert rc3 == 0
    capsys.readouterr()

    rc4 = cli_main(
        [
            "registry-verify",
            "--project-root",
            str(mini_root),
            "--lock",
            str(lock_path),
            "--require-passport",
        ]
    )
    assert rc4 == 0
    capsys.readouterr()


@pytest.mark.requires_strategy_lab
def test_pipeline_forbid_pass_reason_and_redteam_embedding(tmp_path: Path) -> None:
    prices = _build_mean_reverting_etf_prices(n_days=340)
    universe = _build_anchor_universe()
    registry = discover_installed_strategy_registry(universe)
    registered = registry.resolve("etf_anchor_wide_grid", "v1")

    # 1) forbid_pass_reason must reject BEFORE writing passport to disk (no leaked PASS)
    out_forbid = run_admission_check(
        registered=registered,
        profile_id="div_lowvol_broker_combo_v1",
        prices=prices,
        instruments=universe,
        project_root=REPO_ROOT,
        passports_dir=tmp_path / "p1",
        ledger_path=tmp_path / "l1.jsonl",
        upstream_trials=10,
        ortho_scope="standalone_new_track",
        forbid_pass_reason="FIXTURE_DATA_FORBIDDEN_FOR_PASS",
    )
    assert out_forbid.passport.verdict == "REJECT"
    assert "FIXTURE_DATA_FORBIDDEN_FOR_PASS" in out_forbid.passport.reasons
    saved1 = json.loads(out_forbid.passport_path.read_text(encoding="utf-8"))
    assert saved1["verdict"] == "REJECT"

    # 2) require_redteam=True must run red-team audit and embed gate_summary["redteam"]
    out_rt = run_admission_check(
        registered=registered,
        profile_id="div_lowvol_broker_combo_v1",
        prices=prices,
        instruments=universe,
        project_root=REPO_ROOT,
        passports_dir=tmp_path / "p2",
        ledger_path=tmp_path / "l2.jsonl",
        upstream_trials=10,
        ortho_scope="standalone_new_track",
        require_redteam=True,
    )
    assert out_rt.redteam is not None
    assert "redteam" in out_rt.passport.gate_summary
    saved2 = json.loads(out_rt.passport_path.read_text(encoding="utf-8"))
    assert "redteam" in saved2["gate_summary"]
    if not out_rt.redteam.passed:
        assert saved2["verdict"] == "REJECT"
