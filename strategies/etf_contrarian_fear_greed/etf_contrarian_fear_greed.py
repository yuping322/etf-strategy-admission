"""Stateless contrarian fear-greed bond-to-equity switch using PortfolioStateView."""

from __future__ import annotations

import math

import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Switch from bond ETF to equity ETF on consecutive panic drops; hold N sessions."""
    signal = request.runtime.signal_config
    ref_index = str(signal.get("reference_index", "000001.XSHG"))
    t1 = float(signal.get("panic_return_t1", -0.015))
    t0 = float(signal.get("panic_return_t0", -0.014))
    hold_sessions = max(1, int(signal.get("hold_sessions", 20)))
    bond_code = str(signal.get("bond_code", "511010.SH"))
    equity_code = str(signal.get("equity_code", "512100.SH"))

    try:
        index_frame = request.data.dataset("index_market_daily")
    except KeyError:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            status="DATA_BLOCKED",
            reason_codes=("INDEX_MARKET_DATA_REQUIRED",),
        )
    idx_sub = index_frame.loc[index_frame["security_code"].astype(str).eq(ref_index)].copy()
    if idx_sub.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            status="DATA_BLOCKED",
            reason_codes=(f"MISSING_REFERENCE_INDEX:{ref_index}",),
        )
    idx_sub["trade_date"] = pd.to_datetime(idx_sub["trade_date"])
    idx_close = (
        idx_sub.sort_values("trade_date")
        .drop_duplicates(subset=["trade_date"], keep="last")["close"]
        .dropna()
        .astype(float)
        .tail(3)
        .to_numpy()
    )
    if len(idx_close) < 3 or any(px <= 0 or not math.isfinite(px) for px in idx_close):
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_INDEX_HISTORY",),
        )
    r_prev = float(idx_close[-2] / idx_close[-3] - 1.0)
    r_now = float(idx_close[-1] / idx_close[-2] - 1.0)

    universe = request.data.universe()
    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    if bond_code not in meta_by_code or equity_code not in meta_by_code:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("MISSING_BOND_OR_EQUITY_CODE",),
        )

    p_state = request.portfolio_state
    positions = p_state.positions if p_state is not None else {}
    equity_pos = positions.get(equity_code)
    holding_equity = equity_pos is not None and equity_pos.shares > 0
    if holding_equity:
        assert equity_pos is not None
        if equity_pos.holding_sessions >= hold_sessions:
            return _single_target(
                request,
                meta_by_code[bond_code],
                code=bond_code,
                reason="fear_greed_hold_expired_exit_to_bond",
                gate_state="RISK_OFF",
                r_prev=r_prev,
                r_now=r_now,
                holding_sessions=equity_pos.holding_sessions,
            )
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(
                [
                    {
                        "security_code": equity_code,
                        "gate_state": "RISK_ON_HOLD",
                        "r_prev": r_prev,
                        "r_now": r_now,
                        "holding_sessions": equity_pos.holding_sessions,
                    }
                ]
            ),
            status="NO_REBALANCE",
            reason_codes=("HOLDING_EQUITY_WINDOW",),
        )

    if r_prev <= t1 and r_now <= t0:
        return _single_target(
            request,
            meta_by_code[equity_code],
            code=equity_code,
            reason="fear_greed_panic_entry",
            gate_state="RISK_ON",
            r_prev=r_prev,
            r_now=r_now,
            holding_sessions=0,
        )

    bond_pos = positions.get(bond_code)
    holding_bond = bond_pos is not None and bond_pos.shares > 0
    if not holding_bond:
        return _single_target(
            request,
            meta_by_code[bond_code],
            code=bond_code,
            reason="fear_greed_default_bond",
            gate_state="RISK_OFF",
            r_prev=r_prev,
            r_now=r_now,
            holding_sessions=0,
        )

    return make_target_portfolio(
        request,
        pd.DataFrame(),
        observations=pd.DataFrame(
            [
                {
                    "security_code": bond_code,
                    "gate_state": "RISK_OFF_HOLD",
                    "r_prev": r_prev,
                    "r_now": r_now,
                    "holding_sessions": bond_pos.holding_sessions if bond_pos else 0,
                }
            ]
        ),
        status="NO_REBALANCE",
        reason_codes=("DEFAULT_BOND_HOLD",),
    )


def _single_target(
    request: StrategyRequest,
    meta: pd.Series,
    *,
    code: str,
    reason: str,
    gate_state: str,
    r_prev: float,
    r_now: float,
    holding_sessions: int,
) -> IntentBuildResult:
    cap = request.runtime.max_single_etf_weight
    tw = min(1.0, float(cap)) if cap is not None and 0.0 < float(cap) < 1.0 else 1.0
    cash_target = max(0.0, 1.0 - tw) if tw < 1.0 - 1e-9 else None
    row = pd.DataFrame(
        [
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": 1.0,
                "target_weight": tw,
                "gate_state": gate_state,
                "r_prev": r_prev,
                "r_now": r_now,
                "holding_sessions": holding_sessions,
            }
        ]
    )
    return make_target_portfolio(
        request,
        row,
        observations=row,
        rebalance_reason=reason,
        cash_target_weight=cash_target,
    )
