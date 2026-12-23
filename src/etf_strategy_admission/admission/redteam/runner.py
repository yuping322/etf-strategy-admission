"""Read-only red-team audit orchestrator emitting RedTeamVerdict and runtime guardrails."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pandas as pd

from .gates_rt import (
    StrategyWeightsFn,
    load_macro_bucket_map,
    normalize_and_replay_candidate,
    run_rt1_pool_bias,
    run_rt2_listing_audit,
    run_rt3_param_and_concentration,
    run_rt4_macro_friction_bootstrap,
    run_rt5_marginal_contribution,
    validate_weights_invariants,
)
from .metrics import crisis_correlation
from .models import (
    CheckResult,
    GateStatus,
    ParamSpec,
    RedTeamPolicy,
    RedTeamVerdict,
    load_redteam_policy,
)


def run_redteam_audit(
    *,
    strategy_id: str,
    weights_df: pd.DataFrame,
    prices: pd.DataFrame,
    instruments: pd.DataFrame,
    baseline_returns: Mapping[str, pd.Series],
    market_returns: pd.Series,
    policy: RedTeamPolicy | str | Path,
    tunable_params: Sequence[ParamSpec] = (),
    base_params: Mapping[str, int | float] | None = None,
    run_weights_fn: StrategyWeightsFn | None = None,
    expanded_prices: pd.DataFrame | None = None,
    expanded_instruments: pd.DataFrame | None = None,
    spliced_prices: pd.DataFrame | None = None,
    proxy_index_prices: pd.DataFrame | None = None,
    instrument_meta: Mapping[str, dict[str, Any]] | None = None,
    macro_bucket_map: Mapping[str, str] | None = None,
    macro_buckets_path: str | Path | None = None,
    require_full_replay: bool = False,
) -> RedTeamVerdict:
    """Execute the full 5-step read-only red-team audit without embellishing metrics."""
    pol = policy if isinstance(policy, RedTeamPolicy) else load_redteam_policy(policy)
    bmap = (
        dict(macro_bucket_map)
        if macro_bucket_map is not None
        else (load_macro_bucket_map(macro_buckets_path) if macro_buckets_path else {})
    )

    checks: dict[str, CheckResult] = {}

    if require_full_replay and run_weights_fn is None:
        return RedTeamVerdict(
            strategy_id=strategy_id,
            policy_version=pol.schema_version,
            final_status="FAIL_CLOSED",
            checks={},
            reasons=("MISSING_RUN_WEIGHTS_FN_FOR_STRICT_AUDIT",),
            runtime_guardrails={},
        )

    # Step 0: Execution & warmup invariants (fail-closed before scoring)
    inv_res = validate_weights_invariants(weights_df, prices, pol)
    checks["INVARIANTS"] = inv_res
    if not inv_res.passed:
        return RedTeamVerdict(
            strategy_id=strategy_id,
            policy_version=pol.schema_version,
            final_status="FAIL_CLOSED",
            checks=checks,
            reasons=inv_res.reasons,
            runtime_guardrails={},
        )

    # Step 1: Pool-bias stripping & zero-code static rebalance Alpha
    rt1 = run_rt1_pool_bias(
        weights_df=weights_df,
        prices=prices,
        instruments=instruments,
        policy=pol,
        base_params=base_params,
        run_weights_fn=run_weights_fn,
        expanded_prices=expanded_prices,
        expanded_instruments=expanded_instruments,
    )
    checks["RT-1"] = rt1

    # Step 2: Listing-date & stealth-cash crisis window audit
    rt2 = run_rt2_listing_audit(
        weights_df=weights_df,
        prices=prices,
        instruments=instruments,
        policy=pol,
        base_params=base_params,
        run_weights_fn=run_weights_fn,
        spliced_prices=spliced_prices,
        proxy_index_prices=proxy_index_prices,
        instrument_meta=instrument_meta,
    )
    checks["RT-2"] = rt2

    # Step 3: Parameter cliff & trade concentration
    rt3 = run_rt3_param_and_concentration(
        weights_df=weights_df,
        prices=prices,
        instruments=instruments,
        policy=pol,
        tunable_params=tunable_params,
        base_params=base_params,
        run_weights_fn=run_weights_fn,
    )
    checks["RT-3"] = rt3

    # Step 4: Macro shock, 20bps/side friction, and 1000x20d block bootstrap
    rt4 = run_rt4_macro_friction_bootstrap(
        weights_df=weights_df,
        prices=prices,
        policy=pol,
        macro_bucket_map=bmap,
    )
    checks["RT-4"] = rt4

    # Step 5: 15%-25% marginal contribution into STEADY_2 / GROWTH_1
    cand_rets = normalize_and_replay_candidate(
        weights_df, prices, cost_bps_per_side=pol.static_bench_cost_bps
    )
    rt5 = run_rt5_marginal_contribution(
        candidate_returns=cand_rets,
        baseline_returns=baseline_returns,
        market_returns=market_returns,
        policy=pol,
    )
    checks["RT-5"] = rt5

    all_reasons: list[str] = []
    has_fail_closed = False
    has_reject = False
    for gate_id in ("INVARIANTS", "RT-1", "RT-2", "RT-3", "RT-4", "RT-5"):
        res = checks[gate_id]
        all_reasons.extend(res.reasons)
        if res.status == "FAIL_CLOSED":
            has_fail_closed = True
        elif res.status == "REJECT":
            has_reject = True

    if has_fail_closed and pol.strict_fail_closed:
        final_status: GateStatus = "FAIL_CLOSED"
    elif has_reject or has_fail_closed:
        final_status = "REJECT"
    else:
        final_status = "PASS"

    cand_crisis_corr = crisis_correlation(cand_rets, market_returns, pol.crisis_windows)
    runtime_guardrails = {
        "boot95_mdd_limit": float(rt4.metrics.get("boot95_mdd", pol.max_boot95_mdd)),
        "boot99_mdd_limit": float(rt4.metrics.get("boot99_mdd", pol.max_boot95_mdd * 1.25)),
        "crisis_corr_limit": float(min(0.65, max(0.15, cand_crisis_corr + 0.15))),
        "rolling_63d_static_alpha_floor": (-0.02),
    }

    return RedTeamVerdict(
        strategy_id=strategy_id,
        policy_version=pol.schema_version,
        final_status=final_status,
        checks=checks,
        reasons=tuple(all_reasons),
        runtime_guardrails=runtime_guardrails,
    )
