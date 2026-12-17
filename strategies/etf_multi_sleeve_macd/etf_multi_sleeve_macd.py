"""Five-sleeve monthly allocation routed by completed-month MACD(12,26,9)."""

from __future__ import annotations

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def _code_aliases(code: str) -> set[str]:
    clean = str(code).strip().upper()
    aliases = {clean}
    if clean.endswith(".XSHG"):
        aliases.add(clean[:-5] + ".SH")
    elif clean.endswith(".SH"):
        aliases.add(clean[:-3] + ".XSHG")
    elif clean.endswith(".XSHE"):
        aliases.add(clean[:-5] + ".SZ")
    elif clean.endswith(".SZ"):
        aliases.add(clean[:-3] + ".XSHE")
    return aliases


def completed_monthly_macd_pos(
    series: pd.Series,
    as_of: pd.Timestamp,
    *,
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
    min_months: int | None = None,
) -> bool:
    """Return True if completed-month MACD histogram is positive (excludes current month)."""
    s = pd.to_numeric(series.loc[:as_of], errors="coerce").dropna().astype(float)
    s = s[np.isfinite(s) & (s > 0)]
    if s.empty:
        return False
    idx = pd.DatetimeIndex(s.index)
    s_prev = s[(idx.year != as_of.year) | (idx.month != as_of.month)]
    if len(s_prev) < 20:
        return False
    prev_idx = pd.DatetimeIndex(s_prev.index)
    m_close = s_prev.groupby([prev_idx.year, prev_idx.month]).last()
    required_months = max(2, int(min_months) if min_months is not None else max(2, fast))
    if len(m_close) < required_months:
        return False
    dif = m_close.ewm(span=fast, adjust=False).mean() - m_close.ewm(span=slow, adjust=False).mean()
    dea = dif.ewm(span=signal, adjust=False).mean()
    hist = 2.0 * float((dif - dea).iloc[-1])
    return bool(np.isfinite(hist) and hist > 0.0)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Route 5 sleeves (12.5%, 12.5%, 25%, 25%, 25%) using completed monthly MACD + YTD."""
    signal = request.runtime.signal_config
    fast = int(signal.get("macd_fast", 12))
    slow = int(signal.get("macd_slow", 26))
    sig_span = int(signal.get("macd_signal", 9))
    min_months_cfg = signal.get("min_macd_months")
    min_months = int(min_months_cfg) if min_months_cfg is not None else max(2, fast)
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
    ref_aliases = _code_aliases(ref_index)
    idx_sub = index_frame.loc[
        index_frame["security_code"].astype(str).str.strip().str.upper().isin(ref_aliases)
    ].copy()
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

    try:
        prices = request.data.history(required_codes, fields=["close", "amount"])
    except KeyError:
        prices = request.data.history(required_codes, fields=["close"])
    as_of = pd.Timestamp(request.context.as_of_date)

    def _sub(code: str) -> pd.DataFrame:
        sub = prices.loc[prices["security_code"].astype(str).eq(code)].copy()
        if sub.empty:
            return sub
        sub["trade_date"] = pd.to_datetime(sub["trade_date"])
        return sub.sort_values("trade_date", kind="mergesort")

    def _series(code: str) -> pd.Series:
        sub = _sub(code)
        if sub.empty:
            return pd.Series(dtype=float)
        s = (
            pd.to_numeric(sub.set_index("trade_date")["close"], errors="coerce")
            .dropna()
            .astype(float)
        )
        return s[np.isfinite(s) & (s > 0)]

    def _is_tradable(code: str) -> bool:
        sub = _sub(code)
        if sub.empty:
            return False
        latest = sub.iloc[-1]
        if pd.Timestamp(latest["trade_date"]).normalize() != as_of.normalize():
            return False
        close_val = pd.to_numeric(latest.get("close"), errors="coerce")
        if not np.isfinite(close_val) or float(close_val) <= 0.0:
            return False
        if "is_suspended" in sub.columns and bool(latest.get("is_suspended")):
            return False
        if "amount" in sub.columns:
            amt = pd.to_numeric(latest.get("amount"), errors="coerce")
            if pd.notna(amt) and (not np.isfinite(amt) or float(amt) <= 0.0):
                return False
        return True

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
    div_ok = bool(
        np.isfinite(div_ytd_pct) and div_ytd_pct > div_ytd_floor and _is_tradable(dividend_code)
    )

    idx_sub["trade_date"] = pd.to_datetime(idx_sub["trade_date"])
    s_idx = (
        pd.to_numeric(
            idx_sub.sort_values("trade_date", kind="mergesort").set_index("trade_date")["close"],
            errors="coerce",
        )
        .dropna()
        .astype(float)
    )
    m_cyb = _is_tradable(growth_code) and completed_monthly_macd_pos(
        _series(growth_code), as_of, fast=fast, slow=slow, signal=sig_span, min_months=min_months
    )
    m_ndx = _is_tradable(overseas_code) and completed_monthly_macd_pos(
        _series(overseas_code), as_of, fast=fast, slow=slow, signal=sig_span, min_months=min_months
    )
    m_gld = _is_tradable(gold_code) and completed_monthly_macd_pos(
        _series(gold_code), as_of, fast=fast, slow=slow, signal=sig_span, min_months=min_months
    )
    m_300 = completed_monthly_macd_pos(
        s_idx, as_of, fast=fast, slow=slow, signal=sig_span, min_months=min_months
    )

    weights: dict[str, float] = {}
    cash_weight = 0.0

    def _add(code: str, val: float) -> None:
        nonlocal cash_weight
        if _is_tradable(code):
            weights[code] = weights.get(code, 0.0) + val
        elif _is_tradable(cash_code):
            weights[cash_code] = weights.get(cash_code, 0.0) + val
        else:
            cash_weight += val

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

    if not weights:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="READY" if cash_weight > 0.0 else "NO_REBALANCE",
            cash_target_weight=1.0 if cash_weight > 0.0 else None,
            reason_codes=("ALL_SLEEVES_SUSPENDED",),
        )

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
        cash_target_weight=cash_weight if cash_weight > 1e-12 else None,
    )
