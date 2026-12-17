"""CN & US 10Y Treasury Yield Trend Macro Rate-Cycle ETF Allocation."""

from __future__ import annotations

import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Rotate across bond duration, gold, dividend, and US equity via lagged CN/US 10Y yield trends."""
    signal = request.runtime.signal_config
    rate_ma_window = max(15, int(signal.get("rate_ma_window", 60)))
    rate_lag = max(1, int(signal.get("rate_lag_sessions", 1)))
    short_bond_code = str(signal.get("short_bond_code", "511010.SH")).strip()
    long_bond_code = str(signal.get("long_bond_code", "511260.SH")).strip()
    gold_code = str(signal.get("gold_code", "518880.SH")).strip()
    div_code = str(signal.get("dividend_code", "510880.SH")).strip()
    sp500_code = str(signal.get("sp500_code", "513500.SH")).strip()
    ndx_code = str(signal.get("nasdaq_code", "513100.SH")).strip()
    max_single = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else float(signal.get("max_single_weight", 0.55))
    )

    universe = request.data.universe()
    if universe.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("EMPTY_UNIVERSE",),
        )

    try:
        macro_df = request.data.dataset("macro_bond_yield")
    except KeyError:
        macro_df = pd.DataFrame()
    if macro_df.empty or not {"trade_date", "cn_10y", "us_10y"}.issubset(macro_df.columns):
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="DATA_BLOCKED",
            reason_codes=("MACRO_BOND_YIELD_UNAVAILABLE",),
        )

    mdf = macro_df.copy()
    mdf["trade_date"] = pd.to_datetime(mdf["trade_date"])
    mdf = mdf.sort_values("trade_date").drop_duplicates(subset=["trade_date"], keep="last")
    mdf["cn_10y"] = pd.to_numeric(mdf["cn_10y"], errors="coerce").ffill()
    mdf["us_10y"] = pd.to_numeric(mdf["us_10y"], errors="coerce").ffill()
    mdf = mdf.dropna(subset=["cn_10y", "us_10y"])

    if len(mdf) < rate_ma_window + rate_lag:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_MACRO_RATE_HISTORY",),
        )

    # Strictly use T - rate_lag observations (zero lookahead).
    lagged = mdf.iloc[:-rate_lag] if rate_lag > 0 else mdf
    cn_now = float(lagged["cn_10y"].iloc[-1])
    us_now = float(lagged["us_10y"].iloc[-1])
    cn_ma = float(lagged["cn_10y"].tail(rate_ma_window).mean())
    us_ma = float(lagged["us_10y"].tail(rate_ma_window).mean())

    cn_ease = cn_now < cn_ma
    us_ease = us_now < us_ma

    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    bond_code = long_bond_code if (cn_ease and long_bond_code in meta_by_code) else short_bond_code
    if bond_code not in meta_by_code:
        bond_code = short_bond_code

    raw_weights: dict[str, float] = {}
    w_bond = 0.55 if cn_ease else 0.40
    w_gold = 0.25 if us_ease else 0.15
    rem_eq = max(0.0, 1.0 - w_bond - w_gold)

    if bond_code in meta_by_code:
        raw_weights[bond_code] = min(w_bond, max_single)
    if gold_code in meta_by_code:
        raw_weights[gold_code] = min(w_gold, max_single)

    eq_splits = [(div_code, 0.40), (sp500_code, 0.35), (ndx_code, 0.25)]
    avail_eq = [(c, frac) for c, frac in eq_splits if c in meta_by_code]
    if avail_eq:
        tot_f = sum(frac for _, frac in avail_eq)
        for c, frac in avail_eq:
            raw_weights[c] = min(rem_eq * (frac / tot_f), max_single)

    obs_rows = [
        {
            "security_code": bond_code if bond_code in meta_by_code else sorted(meta_by_code)[0],
            "cn_10y": cn_now,
            "cn_10y_ma": cn_ma,
            "us_10y": us_now,
            "us_10y_ma": us_ma,
            "cn_ease": bool(cn_ease),
            "us_ease": bool(us_ease),
        }
    ]
    target_rows: list[dict[str, object]] = []
    for code, weight in sorted(raw_weights.items()):
        if weight <= 1e-12:
            continue
        meta = meta_by_code[code]
        target_rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(weight),
                "target_weight": float(weight),
            }
        )

    invested = sum(float(r["target_weight"]) for r in target_rows)
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-9 else None
    return make_target_portfolio(
        request,
        pd.DataFrame(target_rows),
        observations=pd.DataFrame(obs_rows),
        status="READY",
        rebalance_reason="macro_rate_timing_monthly",
        cash_target_weight=cash_target,
    )
