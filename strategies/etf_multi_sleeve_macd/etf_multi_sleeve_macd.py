"""Five-sleeve monthly allocation routed by completed-month MACD(12,26,9)."""

from __future__ import annotations

import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def completed_monthly_macd_pos(
    series: pd.Series,
    as_of: pd.Timestamp,
    *,
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> bool:
    """Return True if completed-month MACD histogram is positive (excludes current month)."""
    s = series.loc[:as_of].dropna().astype(float)
    if s.empty:
        return False
    idx = pd.DatetimeIndex(s.index)
    s_prev = s[(idx.year != as_of.year) | (idx.month != as_of.month)]
    if len(s_prev) < 20:
        return False
    prev_idx = pd.DatetimeIndex(s_prev.index)
    m_close = s_prev.groupby([prev_idx.year, prev_idx.month]).last()
    if len(m_close) < 2:
        return False
    dif = m_close.ewm(span=fast, adjust=False).mean() - m_close.ewm(span=slow, adjust=False).mean()
    dea = dif.ewm(span=signal, adjust=False).mean()
    hist = 2.0 * float((dif - dea).iloc[-1])
    return bool(hist > 0.0)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Route 5 sleeves (12.5%, 12.5%, 25%, 25%, 25%) using completed monthly MACD + YTD."""
    signal = request.runtime.signal_config
    fast = int(signal.get("macd_fast", 12))
    slow = int(signal.get("macd_slow", 26))
    sig_span = int(signal.get("macd_signal", 9))
    div_ytd_floor = float(signal.get("div_ytd_floor_pct", -6.0))
    ref_index = str(signal.get("reference_index", "000300.XSHG"))

    growth_code = str(signal.get("growth_code", "159949.SZ"))
    overseas_code = str(signal.get("overseas_code", "513100.SH"))
    dividend_code = str(signal.get("dividend_code", "510880.SH"))
    gold_code = str(signal.get("gold_code", "518880.SH"))
    bond_code = str(signal.get("bond_code", "511010.SH"))
    cash_code = str(signal.get("cash_code", "511880.SH"))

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

    universe = request.data.universe()
    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    required_codes = [growth_code, overseas_code, dividend_code, gold_code, bond_code, cash_code]
    missing_meta = [code for code in required_codes if code not in meta_by_code]
    if missing_meta:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("MISSING_UNIVERSE_SLEEVE_CODES",),
        )

    prices = request.data.history(required_codes, fields=["close"])
    as_of = pd.Timestamp(request.context.as_of_date)

    def _series(code: str) -> pd.Series:
        sub = prices.loc[prices["security_code"].astype(str).eq(code)].copy()
        if sub.empty:
            return pd.Series(dtype=float)
        sub["trade_date"] = pd.to_datetime(sub["trade_date"])
        return sub.sort_values("trade_date").set_index("trade_date")["close"].dropna().astype(float)

    s_div = _series(dividend_code)
    if s_div.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("DIVIDEND_HISTORY_MISSING",),
        )
    div_idx = pd.DatetimeIndex(s_div.index)
    prev_yr = s_div[div_idx.year == as_of.year - 1]
    if prev_yr.empty or float(prev_yr.iloc[-1]) <= 0:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_YTD_HISTORY",),
        )
    div_ytd_pct = (float(s_div.iloc[-1]) / float(prev_yr.iloc[-1]) - 1.0) * 100.0
    div_ok = div_ytd_pct > div_ytd_floor

    idx_sub["trade_date"] = pd.to_datetime(idx_sub["trade_date"])
    s_idx = (
        idx_sub.sort_values("trade_date").set_index("trade_date")["close"].dropna().astype(float)
    )
    m_cyb = completed_monthly_macd_pos(
        _series(growth_code), as_of, fast=fast, slow=slow, signal=sig_span
    )
    m_ndx = completed_monthly_macd_pos(
        _series(overseas_code), as_of, fast=fast, slow=slow, signal=sig_span
    )
    m_gld = completed_monthly_macd_pos(
        _series(gold_code), as_of, fast=fast, slow=slow, signal=sig_span
    )
    m_300 = completed_monthly_macd_pos(s_idx, as_of, fast=fast, slow=slow, signal=sig_span)

    weights: dict[str, float] = {}

    def _add(code: str, val: float) -> None:
        weights[code] = weights.get(code, 0.0) + val

    # Sleeve 1 (12.5%): growth -> overseas -> dividend -> bond
    _add(
        growth_code
        if m_cyb
        else (overseas_code if m_ndx else (dividend_code if div_ok else bond_code)),
        0.125,
    )
    # Sleeve 2 (12.5%): dividend -> bond
    _add(dividend_code if div_ok else bond_code, 0.125)
    # Sleeve 3 (25.0%): gold -> (dividend if CSI300 & div_ok) -> gold
    _add(gold_code if m_gld else (dividend_code if (m_300 and div_ok) else gold_code), 0.25)
    # Sleeve 4 (25.0%): bond
    _add(bond_code, 0.25)
    # Sleeve 5 (25.0%): money market / cash ETF
    _add(cash_code, 0.25)

    rows: list[dict[str, object]] = []
    for code, weight in sorted(weights.items()):
        if weight <= 1e-12:
            continue
        meta = meta_by_code[code]
        rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(weight),
                "target_weight": float(weight),
                "div_ytd_pct": float(div_ytd_pct),
                "m_cyb": int(m_cyb),
                "m_ndx": int(m_ndx),
                "m_gld": int(m_gld),
                "m_300": int(m_300),
            }
        )
    frame = pd.DataFrame(rows)
    return make_target_portfolio(
        request,
        frame,
        observations=frame,
        rebalance_reason="multi_sleeve_monthly_macd",
    )
