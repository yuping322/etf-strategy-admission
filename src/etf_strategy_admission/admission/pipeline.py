"""End-to-end ETF admission pipeline (Gate 1-5 -> TrialLedger -> Dual-SHA256 Passport)."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from ..cards import load_card
from ..core.io import atomic_write_parquet, ensure_relative_path
from ..registry import RegisteredStrategy
from .causality import Gate1Result, replay_strategy_weights, run_gate1
from .gates import (
    ETFReplayConfig,
    ETFReplayResult,
    Gate2Result,
    Gate3Result,
    Gate4Result,
    run_gate2,
    run_gate3,
    run_gate4,
    simulate_etf_weights_replay,
)
from .hashing import (
    compute_logic_sha256,
    compute_weights_sha256,
    resolve_strategy_module_path,
)
from .passport import ETF_PASSPORT_SCHEMA, ETFStrategyPassport
from .passport_verify import verify_etf_passport
from .redteam import (
    ParamSpec,
    RedTeamVerdict,
    build_core_baseline_returns,
    load_macro_bucket_map,
    load_redteam_policy,
    run_redteam_audit,
)
from .trial_ledger import TrialLedger

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _validate_identifier(label: str, value: str) -> str:
    cleaned = value.strip()
    if not cleaned or not _SAFE_ID_RE.match(cleaned) or ".." in cleaned:
        raise ValueError(f"invalid {label} for artifact path: {value!r}")
    return cleaned


@dataclass(frozen=True)
class AdmissionCheckOutcome:
    passport: ETFStrategyPassport
    passport_path: Path
    weights_path: Path
    gate1: Gate1Result
    gate2: Gate2Result | None
    gate3: Gate3Result | None
    gate4: Gate4Result | None
    replay: ETFReplayResult | None
    redteam: RedTeamVerdict | None = None


def run_admission_check(
    *,
    registered: RegisteredStrategy,
    profile_id: str,
    prices: pd.DataFrame,
    instruments: pd.DataFrame,
    project_root: Path,
    passports_dir: Path | None = None,
    ledger_path: Path | None = None,
    upstream_trials: int = 0,
    start_date: str | None = None,
    end_date: str | None = None,
    extra_datasets: Mapping[str, pd.DataFrame] | None = None,
    replay_config: ETFReplayConfig | None = None,
    benchmark_mode: str = "same_avg_weight_bh",
    ortho_scope: str = "standalone_new_track",
    reference_returns: pd.DataFrame | None = None,
    data_snapshot_sha256: str = "",
    validity_days: int = 180,
    pass_dsr: float = 0.95,
    watch_dsr: float = 0.80,
    max_pbo: float = 0.50,
    max_placebo_p: float = 0.05,
    min_nw_tstat: float = 1.65,
    corr_hard_cap: float = 0.75,
    require_redteam: bool = False,
    redteam_policy_path: Path | None = None,
    redteam_macro_buckets_path: Path | None = None,
    redteam_spliced_prices: pd.DataFrame | None = None,
    redteam_proxy_index_prices: pd.DataFrame | None = None,
    redteam_instrument_meta: Mapping[str, dict[str, Any]] | None = None,
    redteam_expanded_prices: pd.DataFrame | None = None,
    redteam_tunable_params: Sequence[ParamSpec] = (),
    redteam_base_params: Mapping[str, int | float] | None = None,
    forbid_pass_reason: str | None = None,
) -> AdmissionCheckOutcome:
    """Run Gate 1-4 on an ETF profile, append TrialLedger, and emit dual-SHA256 passport."""
    safe_sid = _validate_identifier("strategy_id", registered.strategy_id)
    safe_ver = _validate_identifier("strategy_version", registered.version)
    safe_prof = _validate_identifier("profile_id", profile_id)

    root = project_root.resolve()
    out_dir = (passports_dir or (root / "dependency" / "passports")).resolve()
    weights_dir = out_dir / "weights"
    weights_dir.mkdir(parents=True, exist_ok=True)
    ledger = TrialLedger(ledger_path or (root / "dependency" / "etf_trial_ledger.jsonl"))

    card = load_card(registered.card_path)
    profile_path = registered.profile_path(safe_prof)
    if profile_path is None or not profile_path.is_file():
        raise FileNotFoundError(
            f"profile {safe_prof!r} not found for strategy {registered.strategy_id}"
        )
    bundle_root = registered.bundle_root or registered.card_path.parent
    mod_path = resolve_strategy_module_path(
        bundle_root,
        registered.strategy_entrypoint,
        card_path=registered.card_path,
        project_root=root,
    )
    logic_sha = compute_logic_sha256(
        module_path=mod_path,
        card_path=registered.card_path,
        profile_path=profile_path,
        data_requirements_path=registered.data_requirements_path,
        bundle_root=bundle_root,
    )

    evidence = card.raw.get("evidence") or {}
    experiment_family = str(
        (evidence.get("experiment_family") if isinstance(evidence, Mapping) else None)
        or card.strategy_id
    )
    ledger_next, upstream_floor, effective_trials = ledger.effective_trial_count(
        experiment_family=experiment_family,
        upstream_trials=upstream_trials,
    )

    weights_df = replay_strategy_weights(
        registered,
        profile_id=safe_prof,
        prices=prices,
        instruments=instruments,
        start_date=start_date,
        end_date=end_date,
        extra_datasets=extra_datasets,
    )
    gate1 = run_gate1(
        registered=registered,
        profile_id=safe_prof,
        full_weights=weights_df,
        prices=prices,
        instruments=instruments,
        start_date=start_date,
        end_date=end_date,
        extra_datasets=extra_datasets,
    )

    all_reasons: list[str] = list(gate1.reasons)
    all_warnings: list[str] = list(gate1.soft_warnings)
    replay: ETFReplayResult | None = None
    gate2: Gate2Result | None = None
    gate3: Gate3Result | None = None
    gate4: Gate4Result | None = None
    redteam: RedTeamVerdict | None = None
    rec_range: tuple[float, float] = (0.0, 0.0)

    if gate1.passed:
        replay = simulate_etf_weights_replay(
            weights_df,
            prices,
            config=replay_config,
            benchmark_mode=benchmark_mode,
        )
        gate2 = run_gate2(card=card, replay=replay)
        gate3 = run_gate3(
            replay=replay,
            n_trials=effective_trials,
            pass_dsr=pass_dsr,
            watch_dsr=watch_dsr,
            max_pbo=max_pbo,
            max_placebo_p=max_placebo_p,
            min_nw_tstat=min_nw_tstat,
        )
        gate4 = run_gate4(
            replay=replay,
            reference_returns=reference_returns,
            ortho_scope=ortho_scope,
            corr_hard_cap=corr_hard_cap,
        )
        all_reasons.extend(gate2.reasons)
        all_reasons.extend(gate3.reasons)
        all_reasons.extend(gate4.reasons)
        all_warnings.extend(gate2.soft_warnings)
        all_warnings.extend(gate3.soft_warnings)
        all_warnings.extend(gate4.soft_warnings)
        rec_range = gate4.recommended_weight_range

        if require_redteam or redteam_policy_path is not None:
            rt_pol_path = redteam_policy_path or (root / "config" / "redteam_policy.yaml")
            rt_bmap_path = (
                redteam_macro_buckets_path or (root / "config" / "instrument_macro_buckets.yaml")
            )
            rt_pol = load_redteam_policy(rt_pol_path)
            rt_bmap = load_macro_bucket_map(rt_bmap_path) if rt_bmap_path.is_file() else {}
            rt_baselines = build_core_baseline_returns(
                prices, cost_bps_per_side=rt_pol.static_bench_cost_bps
            )
            px_mkt = prices[prices["security_code"].astype(str) == "510300.SH"].copy()
            if not px_mkt.empty:
                from .redteam.metrics import normalize_shanghai_dates

                px_mkt["trade_date"] = normalize_shanghai_dates(px_mkt["trade_date"]).to_numpy()
                mkt_series = (
                    px_mkt.sort_values("trade_date")
                    .drop_duplicates(subset=["trade_date"], keep="last")
                    .set_index("trade_date")["close"]
                    .astype(float)
                    .pct_change(fill_method=None)
                    .fillna(0.0)
                )
            else:
                mkt_series = pd.Series(dtype=float)

            def _rt_replay_fn(
                px_in: pd.DataFrame,
                inst_in: pd.DataFrame,
                _params: Mapping[str, int | float],
            ) -> pd.DataFrame:
                return replay_strategy_weights(
                    registered,
                    profile_id=safe_prof,
                    prices=px_in,
                    instruments=inst_in,
                    start_date=start_date,
                    end_date=end_date,
                    extra_datasets=extra_datasets,
                    skip_non_rebalance_days=True,
                )

            redteam = run_redteam_audit(
                strategy_id=registered.strategy_id,
                weights_df=weights_df,
                prices=prices,
                instruments=instruments,
                baseline_returns=rt_baselines,
                market_returns=mkt_series,
                policy=rt_pol,
                tunable_params=redteam_tunable_params,
                base_params=redteam_base_params,
                run_weights_fn=_rt_replay_fn,
                expanded_prices=redteam_expanded_prices,
                spliced_prices=redteam_spliced_prices,
                proxy_index_prices=redteam_proxy_index_prices,
                instrument_meta=redteam_instrument_meta,
                macro_bucket_map=rt_bmap,
                require_full_replay=True,
            )
            if not redteam.passed:
                all_reasons.extend(f"REDTEAM:{r}" for r in redteam.reasons)

    if gate1.passed and gate2 is not None and gate3 is not None and gate4 is not None:
        if gate2.passed and gate3.passed and gate4.passed:
            verdict = "PASS"
        elif gate2.passed and gate3.verdict_tier == "WATCH" and gate4.passed:
            verdict = "WATCH"
        else:
            verdict = "REJECT"
    else:
        verdict = "REJECT"

    if redteam is not None and not redteam.passed:
        verdict = "REJECT"

    if forbid_pass_reason and verdict == "PASS":
        verdict = "REJECT"
        all_reasons.append(forbid_pass_reason)

    # Versioned filenames; non-PASS runs never clobber an existing valid PASS passport/weights.
    stem = f"{safe_sid}__{safe_ver}__{safe_prof}"
    canonical_passport = ensure_relative_path(out_dir, f"{stem}.passport.json")
    canonical_weights = ensure_relative_path(weights_dir, f"{stem}.parquet")
    preserve_existing_pass = False
    if verdict != "PASS" and canonical_passport.is_file():
        existing_check = verify_etf_passport(
            canonical_passport,
            project_root=root,
            registered=registered,
            expected_strategy_id=registered.strategy_id,
            expected_profile_id=safe_prof,
            verify_logic=True,
            verify_weights=True,
        )
        preserve_existing_pass = existing_check.valid

    if preserve_existing_pass:
        suffix = verdict.lower()
        passport_path = ensure_relative_path(out_dir, f"{stem}.{suffix}.passport.json")
        weights_file = ensure_relative_path(weights_dir, f"{stem}.{suffix}.parquet")
    else:
        passport_path = canonical_passport
        weights_file = canonical_weights

    atomic_write_parquet(weights_file, weights_df, index=False)
    weights_sha = compute_weights_sha256(weights_df)
    try:
        weights_rel = weights_file.relative_to(root).as_posix()
    except ValueError:
        weights_rel = str(weights_file)

    now_utc = datetime.now(timezone.utc)
    expires_utc = now_utc + timedelta(days=max(1, int(validity_days)))

    gate_summary: dict[str, Any] = {
        "gate1": {
            "passed": gate1.passed,
            "causality_5cutoff_pass": gate1.causality_5cutoff_pass,
            "determinism_0seed_pass": gate1.determinism_0seed_pass,
            "cutoffs_checked": list(gate1.cutoffs_checked),
        }
    }
    def _safe_round(val: float, ndigits: int = 6) -> float | None:
        fv = float(val)
        return round(fv, ndigits) if math.isfinite(fv) else None

    if gate2 is not None:
        gate_summary["gate2"] = {
            "passed": gate2.passed,
            "cagr_1x": _safe_round(gate2.cagr_1x, 6),
            "excess_cagr_2x": _safe_round(gate2.excess_cagr_2x, 6),
            "avg_monthly_turnover": _safe_round(gate2.avg_monthly_turnover, 6),
            "t2_lag_decay_ratio": _safe_round(gate2.t2_lag_decay_ratio, 6),
            "trade_rejection_rate": _safe_round(gate2.trade_rejection_rate, 6),
        }
    if gate3 is not None:
        gate_summary["gate3"] = {
            "passed": gate3.passed,
            "verdict_tier": gate3.verdict_tier,
            "nw_alpha_ann": _safe_round(gate3.nw_alpha_ann, 6),
            "nw_tstat": _safe_round(gate3.nw_tstat, 4),
            "pbo_cscv": _safe_round(gate3.pbo_cscv, 6),
            "dsr": _safe_round(gate3.dsr, 6),
            "placebo_pvalue": _safe_round(gate3.placebo_pvalue, 6),
            "n_trials_used": gate3.n_trials_used,
            "crisis_mdds": {k: _safe_round(v, 6) for k, v in gate3.crisis_mdds.items()},
            "crisis_w1ds": {k: _safe_round(v, 6) for k, v in gate3.crisis_w1ds.items()},
        }
    if gate4 is not None:
        gate_summary["gate4"] = {
            "passed": gate4.passed,
            "orthogonality_scope": gate4.orthogonality_scope,
            "max_corr": _safe_round(gate4.max_corr, 6),
            "delta_sharpe": _safe_round(gate4.delta_sharpe, 6),
            "delta_mdd": _safe_round(gate4.delta_mdd, 6),
        }
    if redteam is not None:
        gate_summary["redteam"] = redteam.to_passport_block()

    passport = ETFStrategyPassport(
        schema_version=ETF_PASSPORT_SCHEMA,
        verdict=verdict,
        strategy_id=registered.strategy_id,
        strategy_version=registered.version,
        profile_id=safe_prof,
        experiment_family=experiment_family,
        logic_sha256=logic_sha,
        weights_sha256=weights_sha,
        weights_path=weights_rel,
        data_snapshot_sha256=data_snapshot_sha256,
        trial_count_ledger=ledger_next,
        trial_count_upstream=upstream_floor,
        trial_count_used=effective_trials,
        orthogonality_scope=ortho_scope,
        benchmark_mode=benchmark_mode,
        recommended_weight_range=rec_range if verdict == "PASS" else (0.0, 0.0),
        gate_summary=gate_summary,
        soft_warnings=tuple(all_warnings),
        reasons=tuple(all_reasons),
        issued_at=now_utc.isoformat(),
        expires_at=expires_utc.isoformat(),
    )

    sharpe_to_log = 0.0
    if replay is not None and math.isfinite(replay.sharpe_1x):
        sharpe_to_log = replay.sharpe_1x

    # Append TrialLedger BEFORE saving a PASS passport so no valid passport exists unrecorded.
    ledger.record(
        experiment_family=experiment_family,
        strategy_id=registered.strategy_id,
        strategy_version=registered.version,
        profile_id=safe_prof,
        verdict=verdict,
        sharpe=sharpe_to_log,
        upstream_trials_reported=upstream_floor,
        effective_trials_used=effective_trials,
        logic_sha256=logic_sha,
        meta={"benchmark_mode": benchmark_mode, "ortho_scope": ortho_scope},
    )
    passport.save(passport_path)

    return AdmissionCheckOutcome(
        passport=passport,
        passport_path=passport_path,
        weights_path=weights_file,
        gate1=gate1,
        gate2=gate2,
        gate3=gate3,
        gate4=gate4,
        replay=replay,
        redteam=redteam,
    )
