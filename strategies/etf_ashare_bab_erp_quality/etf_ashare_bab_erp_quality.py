"""Pure Domestic A-Share Low-Beta (BAB) + Sharpe Quality + ERP Vol-Managed Strategy.

Economic & Market-Microstructure Logic:
1. Betting Against Beta (Frazzini & Pedersen, 2014) + Risk-Adjusted Quality:
   In China A-shares, retail leverage constraints and lottery demand inflate high-beta
   themes, creating persistent negative risk-adjusted alpha. Ranking a pure pre-2014
   domestic A-share ETF universe (broad, dividend, core sectors) by an equal composite
   of Low Market Beta (vs CSI300 510300.SH) and Trailing Risk-Adjusted Return (Sharpe)
   over a unified 180-session lookback selects institutional low-beta quality leaders
   while rejecting idiosyncratic bear-market laggards.
2. PIT Equity Risk Premium (ERP = 1/PE_TTM(000300) - CN10Y) Valuation Gating:
   Smoothly scales the equity target-volatility budget between [erp_min_mult, 1.0] as
   PIT CSI300 ERP moves across [erp_floor, erp_ceil], cutting equity exposure ahead of
   systemic valuation bubbles (2015Q2, 2018Q1, 2021Q1) and staying invested during
   high-ERP value regimes (2022-2026).
3. Moreira-Muir Volatility-Managed Sizing + Trend-Gated 5Y CGB Defensive Sleeve:
   Each selected slot targets (effective_target_vol / top_k) sized inversely to
   max(vol_short, vol_long) for smooth continuous de-risking without binary whipsaw.
   Idle capital parks in 511010.SH (5Y CGB) when above its trend MA, else 511880.SH
   (MMF) to protect against bond bear markets.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)

DEFAULT_EQUITY_CODES = (
    "510050.SH",  # SSE 50
    "510300.SH",  # CSI 300
    "510500.SH",  # CSI 500
    "159915.SZ",  # ChiNext
    "159901.SZ",  # SZSE 100
    "510880.SH",  # SSE Dividend
    "510230.SH",  # SSE Financials
    "159928.SZ",  # CSI Consumer Staples
    "512010.SH",  # CSI 300 Healthcare
    "159930.SZ",  # CSI Energy
)


def _has_valid_price(prices: pd.DataFrame, code: str) -> bool:
    """Return True if ``code`` has at least one finite positive close in ``prices``."""
    if prices.empty or "security_code" not in prices.columns or "close" not in prices.columns:
        return False
    closes = pd.to_numeric(
        prices.loc[prices["security_code"].astype(str).eq(code), "close"],
        errors="coerce",
    ).to_numpy(dtype=float)
    return bool(len(closes) > 0 and (np.isfinite(closes) & (closes > 0.0)).any())


def _normalize_date_col(series: pd.Series) -> pd.Series:
    dt = pd.to_datetime(series, errors="coerce")
    if getattr(dt.dt, "tz", None) is not None:
        dt = dt.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
    return dt.dt.normalize().astype("datetime64[ns]")


def _latest_pit_erp(
    request: StrategyRequest,
    *,
    index_code: str,
    max_staleness_days: int,
) -> float | None:
    """Compute strictly point-in-time CSI300 ERP = 1/PE_TTM - CN10Y/100."""
    try:
        bond_df = request.data.dataset("macro_bond_yield")
    except KeyError:
        bond_df = pd.DataFrame()
    try:
        val_df = request.data.dataset("index_valuation")
    except KeyError:
        val_df = pd.DataFrame()

    if (
        bond_df.empty
        or val_df.empty
        or not {"trade_date", "cn_10y"}.issubset(bond_df.columns)
        or not {"trade_date", "pe_ttm"}.issubset(val_df.columns)
    ):
        return None

    as_of_ts = pd.Timestamp(request.context.as_of_date).normalize()

    bdf = bond_df[["trade_date", "cn_10y"]].copy()
    bdf["trade_date"] = _normalize_date_col(bdf["trade_date"])
    # Strict PIT: macro_bond_yield is published next morning, so use trade_date < as_of_ts
    bdf = bdf.loc[bdf["trade_date"] < as_of_ts]
    bdf["cn_10y"] = pd.to_numeric(bdf["cn_10y"], errors="coerce")
    bdf = bdf.dropna(subset=["trade_date", "cn_10y"]).sort_values("trade_date")

    vdf = val_df.copy()
    if "index_code" in vdf.columns:
        vdf = vdf.loc[vdf["index_code"].astype(str).eq(index_code)]
    vdf = vdf[["trade_date", "pe_ttm"]].copy()
    vdf["trade_date"] = _normalize_date_col(vdf["trade_date"])
    # Strict PIT: index_valuation is declared T_minus_1_close, so use trade_date < as_of_ts
    vdf = vdf.loc[vdf["trade_date"] < as_of_ts]
    vdf["pe_ttm"] = pd.to_numeric(vdf["pe_ttm"], errors="coerce")
    vdf = vdf.dropna(subset=["trade_date", "pe_ttm"]).sort_values("trade_date")
    vdf = vdf.loc[vdf["pe_ttm"] > 0.0]

    if bdf.empty or vdf.empty:
        return None

    last_b = bdf.iloc[-1]
    last_v = vdf.iloc[-1]
    if (as_of_ts - last_b["trade_date"]).days > max_staleness_days:
        return None
    if (as_of_ts - last_v["trade_date"]).days > max_staleness_days:
        return None

    pe_val = float(last_v["pe_ttm"])
    y10_val = float(last_b["cn_10y"])
    if not (math.isfinite(pe_val) and pe_val > 0.0 and math.isfinite(y10_val)):
        return None
    return (1.0 / pe_val) - (y10_val / 100.0)


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Build monthly pure A-share Low-Beta + Sharpe Quality + ERP vol-managed targets."""
    signal = request.runtime.signal_config
    lookback = max(10, int(signal.get("lookback_window", 180)))
    vol_short_window = max(10, int(signal.get("vol_short_window", 20)))
    top_k = max(1, int(signal.get("top_k", 2)))
    target_vol = max(0.02, float(signal.get("target_vol", 0.10)))
    vol_floor = max(0.02, float(signal.get("vol_floor", 0.08)))
    max_equity_exposure = min(1.0, max(0.10, float(signal.get("max_equity_exposure", 0.80))))
    erp_floor = float(signal.get("erp_floor", 0.035))
    erp_ceil = float(signal.get("erp_ceil", 0.065))
    erp_min_mult = min(1.0, max(0.0, float(signal.get("erp_min_mult", 0.20))))
    bond_ma_window = max(5, int(signal.get("bond_ma_window", 120)))
    max_staleness_days = max(5, int(signal.get("max_macro_staleness_days", 20)))

    market_code = str(signal.get("market_security_code", "510300.SH")).strip()
    bond_code = str(signal.get("bond_security_code", "511010.SH")).strip()
    cash_code = str(signal.get("cash_security_code", "511880.SH")).strip()
    erp_index_code = str(signal.get("erp_index_code", "000300.SH")).strip()
    raw_eq = signal.get("equity_codes", list(DEFAULT_EQUITY_CODES))
    equity_codes = [str(c).strip() for c in raw_eq]

    max_single_equity = float(signal.get("max_single_equity_weight", 0.45))
    max_single = min(
        max_single_equity,
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else 1.0,
    )
    max_sleeve = (
        float(request.runtime.max_sleeve_weight)
        if getattr(request.runtime, "max_sleeve_weight", None) is not None
        else 1.0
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

    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    all_needed = sorted(
        {c for c in [*equity_codes, market_code, bond_code, cash_code] if c in meta_by_code}
    )
    prices = request.data.history(all_needed, fields=["close"])
    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_HISTORY",),
        )

    # Extract clean close series per code
    series_map: dict[str, pd.Series] = {}
    for code in all_needed:
        sub = (
            prices.loc[prices["security_code"].astype(str).eq(code)]
            .sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")
        )
        s = pd.to_numeric(sub["close"], errors="coerce").dropna()
        s.index = _normalize_date_col(sub.loc[s.index, "trade_date"])
        s = s.loc[s > 0.0]
        if not s.empty:
            series_map[code] = s

    mkt_series = series_map.get(market_code)
    if mkt_series is None or len(mkt_series) < lookback + 1:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_MARKET_HISTORY",),
        )

    mkt_rets = mkt_series.pct_change().dropna().tail(lookback)
    mkt_var = float(mkt_rets.var(ddof=1))
    if not math.isfinite(mkt_var) or mkt_var <= 1e-10:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("DEGENERATE_MARKET_VARIANCE",),
        )

    cur_erp = _latest_pit_erp(
        request,
        index_code=erp_index_code,
        max_staleness_days=max_staleness_days,
    )
    if cur_erp is None:
        erp_f = 0.5
    else:
        erp_f = float(np.clip((cur_erp - erp_floor) / max(erp_ceil - erp_floor, 1e-4), 0.0, 1.0))

    obs_rows: list[dict[str, Any]] = []
    min_overlap = int(lookback * 0.8)

    for code in equity_codes:
        if code not in meta_by_code or code not in series_map:
            continue
        s = series_map[code]
        if len(s) < lookback + 1:
            continue
        r_all = s.pct_change().dropna()
        r_aligned = r_all.reindex(mkt_rets.index).dropna()
        if len(r_aligned) < min_overlap:
            continue
        common_m = mkt_rets.reindex(r_aligned.index)
        m_v = float(common_m.var(ddof=1))
        if not math.isfinite(m_v) or m_v <= 1e-10:
            continue

        cov = float(
            np.cov(r_aligned.to_numpy(dtype=float), common_m.to_numpy(dtype=float), ddof=1)[0, 1]
        )
        beta = cov / m_v
        ann_vol_long = float(r_aligned.std(ddof=1) * math.sqrt(252.0))
        r_short = r_all.tail(vol_short_window)
        ann_vol_short = (
            float(r_short.std(ddof=1) * math.sqrt(252.0))
            if len(r_short) >= max(5, vol_short_window // 2)
            else ann_vol_long
        )
        if not (math.isfinite(ann_vol_long) and ann_vol_long > 1e-6):
            continue
        if not math.isfinite(ann_vol_short) or ann_vol_short <= 1e-6:
            ann_vol_short = ann_vol_long

        mom = float(s.iloc[-1] / s.iloc[-(lookback + 1)] - 1.0)
        sharpe_trail = mom / ann_vol_long

        meta = meta_by_code[code]
        obs_rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "beta": float(beta),
                "ann_vol_long": float(ann_vol_long),
                "ann_vol_short": float(ann_vol_short),
                "mom": float(mom),
                "sharpe_trail": float(sharpe_trail),
                "erp": float(cur_erp) if cur_erp is not None else float("nan"),
                "erp_factor": float(erp_f),
                "score_raw": float(sharpe_trail - beta),
            }
        )

    if not obs_rows:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_EQUITY_HISTORY",),
        )

    odf = pd.DataFrame(obs_rows)
    rk_beta = odf["beta"].rank(ascending=True, method="average")
    rk_sr = odf["sharpe_trail"].rank(ascending=False, method="average")
    odf["comp_rank"] = 0.5 * rk_beta + 0.5 * rk_sr
    odf = odf.sort_values(["comp_rank", "security_code"], ascending=[True, True])
    picks = odf.head(top_k)

    eff_tv = target_vol * (erp_min_mult + (1.0 - erp_min_mult) * erp_f)
    slot_budget = eff_tv / float(top_k)

    final_weights: dict[str, float] = {}
    for _, row in picks.iterrows():
        eff_vol = max(float(row["ann_vol_short"]), float(row["ann_vol_long"]), vol_floor)
        final_weights[str(row["security_code"])] = min(max_single, slot_budget / eff_vol)

    tot_eq = sum(final_weights.values())
    if tot_eq > max_equity_exposure + 1e-12:
        scale = max_equity_exposure / tot_eq
        for k in final_weights:
            final_weights[k] *= scale

    if max_sleeve < 1.0 - 1e-12 and final_weights:
        by_sleeve: dict[str, list[str]] = {}
        for code in final_weights:
            by_sleeve.setdefault(str(meta_by_code[code]["sleeve"]), []).append(code)
        for sleeve_codes in by_sleeve.values():
            s_sum = sum(final_weights[c] for c in sleeve_codes)
            if s_sum > max_sleeve + 1e-12:
                scale = max_sleeve / s_sum
                for code in sleeve_codes:
                    final_weights[code] *= scale

    # Defensive sleeve: 511010.SH when above trend MA, else 511880.SH MMF
    idle = max(0.0, 1.0 - sum(final_weights.values()))
    if idle > 1e-12:
        chosen_def = cash_code
        b_s = series_map.get(bond_code)
        if b_s is not None and len(b_s) >= bond_ma_window:
            if float(b_s.iloc[-1]) > float(b_s.tail(bond_ma_window).mean()):
                chosen_def = bond_code
        if chosen_def not in meta_by_code or not _has_valid_price(prices, chosen_def):
            chosen_def = (
                bond_code
                if (bond_code in meta_by_code and _has_valid_price(prices, bond_code))
                else cash_code
            )
        if chosen_def in meta_by_code and _has_valid_price(prices, chosen_def):
            final_weights[chosen_def] = final_weights.get(chosen_def, 0.0) + idle

    obs_by_code = {str(r["security_code"]): r for r in obs_rows}
    target_rows: list[dict[str, Any]] = []
    for code, weight in sorted(final_weights.items()):
        if weight <= 1e-12:
            continue
        meta = meta_by_code[code]
        obs = obs_by_code.get(code, {})
        target_rows.append(
            {
                "security_code": code,
                "sleeve": meta["sleeve"],
                "tracking_index_id": meta["tracking_index_id"],
                "clone_group_id": meta["clone_group_id"],
                "score_raw": float(obs.get("score_raw", 0.0)),
                "ann_vol": float(obs.get("ann_vol_long", 0.0)),
                "target_weight": float(weight),
            }
        )

    invested = sum(float(r["target_weight"]) for r in target_rows)
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-12 else None
    return make_target_portfolio(
        request,
        pd.DataFrame(target_rows),
        observations=odf,
        status="READY",
        rebalance_reason="ashare_bab_erp_quality_monthly",
        cash_target_weight=cash_target,
    )
