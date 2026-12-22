"""Comprehensive unit, adversarial, and CLI E2E tests for the ETF admission closed loop."""

from __future__ import annotations

import json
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
from etf_strategy_admission.admission.hashing import compute_logic_sha256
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
    discover_strategy_registry,
)
from etf_strategy_admission.strategy_api import StrategyRequest, make_target_portfolio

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
    # Piecewise mean-reversion regimes -> low monthly turnover (< 1.0) & strong timing alpha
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

    # Docstring-only edit must keep identical logic_sha256
    mod.write_text('"""Updated module doc."""\ndef run(x):\n    """New doc."""\n    return x + 1\n')
    h2 = compute_logic_sha256(module_path=mod, card_path=card, profile_path=prof)
    assert h1 == h2

    # Code edit must change logic_sha256
    mod.write_text('"""Updated module doc."""\ndef run(x):\n    return x + 2\n')
    h3 = compute_logic_sha256(module_path=mod, card_path=card, profile_path=prof)
    assert h3 != h1

    # Restore code, change profile parameter -> must change logic_sha256
    mod.write_text('"""Old module doc."""\ndef run(x):\n    return x + 1\n')
    prof.write_text("profile_id: p1\nspan: 140\n", encoding="utf-8")
    h4 = compute_logic_sha256(module_path=mod, card_path=card, profile_path=prof)
    assert h4 != h1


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

    # Trying to lower upstream_trials to 1 on a subsequent run must NOT reset the floor
    l2, u2, eff2 = ledger.effective_trial_count(
        experiment_family="etf_anchor_wide_grid", upstream_trials=1
    )
    assert l2 == 2
    assert u2 == 165
    assert eff2 == 165
    assert ledger.count_trials(experiment_family="etf_anchor_wide_grid") == 1


def test_gate1_passes_causal_etf_anchor_wide_grid_and_catches_lookahead_leakage(
    tmp_path: Path,
) -> None:
    universe = _build_anchor_universe()
    prices = _build_mean_reverting_etf_prices(n_days=260)
    registry = discover_strategy_registry(REPO_ROOT, universe)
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

    # Fixture profile must be rejected by Gate 1
    g1_fix = run_gate1(
        registered=reg,
        profile_id="fixture_v1",
        full_weights=full_w,
        prices=prices,
        instruments=universe,
    )
    assert g1_fix.passed is False
    assert any("FIXTURE_PROFILE_FORBIDDEN" in r for r in g1_fix.reasons)

    # Adversarial leaky strategy: peeks at full_prices mean via closure -> Gate 1 MUST fail
    full_close_mean = float(prices.loc[prices["security_code"] == "512890.SH", "close"].mean())

    def leaky_strategy(request: StrategyRequest) -> Any:
        hist = request.data.history(["512890.SH", "511880.SH"])
        sub = hist.loc[hist["security_code"] == "512890.SH"]
        # Deliberately depends on whether the truncated history matches the full horizon length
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

    # Inject a strategy whose output on early dates changes depending on future rows
    # (simulated via poisoned full_weights whose early weights differ from truncated replay)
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
    # Perturb early weights in full run as if future data altered past signals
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
    assert any(
        "LOOKAHEAD_LEAKAGE" in r or "NONDETERMINISTIC" in r for r in g1_leaky.reasons
    )


def test_gate2_gate3_gate4_statistics_and_orthogonality() -> None:
    universe = _build_anchor_universe()
    prices = _build_mean_reverting_etf_prices(n_days=340)
    registry = discover_strategy_registry(REPO_ROOT, universe)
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

    # Pure noise excess return must fail Gate 3
    rng = np.random.default_rng(42)
    noise = pd.Series(rng.normal(0.0, 0.01, size=500))
    assert compute_blp_dsr(noise, n_trials=50) < 0.95
    assert compute_cscv_pbo(noise) > 0.10

    # Gate 4: high correlation with reference combo must fail; low correlation must pass
    ref_high = pd.DataFrame({"COMBO_G": replay.daily_returns_1x})
    g4_high = run_gate4(replay=replay, reference_returns=ref_high, ortho_scope="incremental")
    assert g4_high.passed is False
    assert any("CORRELATION_TOO_HIGH" in r for r in g4_high.reasons)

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


def test_passport_verify_detects_tampering_and_expiry(tmp_path: Path) -> None:
    universe = _build_anchor_universe()
    prices = _build_mean_reverting_etf_prices(n_days=340)
    registry = discover_strategy_registry(REPO_ROOT, universe)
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

    # Valid verification
    ok = verify_etf_passport(
        outcome.passport_path,
        project_root=REPO_ROOT,
        registered=reg,
        verify_logic=True,
        verify_weights=True,
    )
    assert ok.valid is True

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

    # Tamper logic_sha256 in passport -> LOGIC_TAMPERED
    raw_p = json.loads(outcome.passport_path.read_text(encoding="utf-8"))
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


def test_registry_lock_v1_1_enforces_passport_and_blocks_modified_grandfathered(
    tmp_path: Path,
) -> None:
    universe = _build_anchor_universe()
    prices = _build_mean_reverting_etf_prices(n_days=340)
    registry = discover_strategy_registry(REPO_ROOT, universe)
    assert len(LEGACY_GRANDFATHERED_STRATEGIES) == 33

    # Without passport for etf_anchor_wide_grid, require_passport=True MUST fail
    with pytest.raises(ValueError, match="PASSPORT_REQUIRED"):
        build_registry_lock(
            registry,
            project_root=REPO_ROOT,
            require_passport=True,
            passports_dir=tmp_path / "empty_passports",
        )

    # Issue a valid passport for etf_anchor_wide_grid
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

    lock_path = tmp_path / "strategy_registry.lock.v1_1.yaml"
    write_registry_lock(
        registry,
        project_root=REPO_ROOT,
        output=lock_path,
        require_passport=True,
        passports_dir=passports_dir,
    )
    lock_raw = yaml.safe_load(lock_path.read_text(encoding="utf-8"))
    assert lock_raw["schema_version"] == SCHEMA_VERSION_V1_1

    # Verify v1.1 lock passes cleanly
    receipt = verify_registry_lock(
        lock_path,
        registry,
        project_root=REPO_ROOT,
        require_passport=True,
        verify_weights=True,
    )
    assert receipt["status"] == "PASS"
    assert receipt["strategy_count"] == 34

    # Modifying a grandfathered strategy's hash -> GRANDFATHERED_MODIFIED_REQUIRES_PASSPORT
    for entry in lock_raw["strategies"]:
        if entry["strategy_id"] == "etf_momentum_r2":
            entry["strategy_module_sha256"] = "modified_hash"
            break
    mutated_lock = tmp_path / "mutated.lock.yaml"
    mutated_lock.write_text(yaml.safe_dump(lock_raw, sort_keys=False), encoding="utf-8")
    mut_receipt = verify_registry_lock(
        mutated_lock,
        registry,
        project_root=REPO_ROOT,
        require_passport=True,
    )
    assert mut_receipt["status"] == "BLOCK"
    assert any(
        "GRANDFATHERED_MODIFIED_REQUIRES_PASSPORT:etf_momentum_r2/v1" in issue
        for issue in mut_receipt["issues"]
    )

    # Combo whitelist check: approved profile passes, unapproved profile blocks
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


def test_cli_e2e_admit_check_passport_verify_and_registry_lock(tmp_path: Path) -> None:
    prices = _build_mean_reverting_etf_prices(n_days=340)
    universe = _build_anchor_universe()
    prices_pq = tmp_path / "prices.parquet"
    inst_pq = tmp_path / "instruments.parquet"
    prices.to_parquet(prices_pq, index=False)
    universe.to_parquet(inst_pq, index=False)

    passports_dir = tmp_path / "passports"
    ledger_path = tmp_path / "etf_trial_ledger.jsonl"
    lock_path = tmp_path / "strategy_registry.lock.yaml"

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
            str(REPO_ROOT),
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

    passport_file = passports_dir / "etf_anchor_wide_grid__div_lowvol_broker_combo_v1.passport.json"
    assert passport_file.is_file()
    assert ledger_path.is_file()

    rc2 = cli_main(
        [
            "passport-verify",
            "--passport",
            str(passport_file),
            "--project-root",
            str(REPO_ROOT),
            "--verify-weights",
        ]
    )
    assert rc2 == 0

    rc3 = cli_main(
        [
            "registry-lock",
            "--project-root",
            str(REPO_ROOT),
            "--output",
            str(lock_path),
            "--require-passport",
            "--passports-dir",
            str(passports_dir),
        ]
    )
    assert rc3 == 0

    rc4 = cli_main(
        [
            "registry-verify",
            "--project-root",
            str(REPO_ROOT),
            "--lock",
            str(lock_path),
            "--require-passport",
        ]
    )
    assert rc4 == 0
