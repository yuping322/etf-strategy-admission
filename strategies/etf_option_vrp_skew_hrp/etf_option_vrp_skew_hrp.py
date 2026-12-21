"""Option IV / VRP / 25-Delta Skew Forward-Risk-Managed Global HRP Strategy."""

from __future__ import annotations

import math

import pandas as pd

from etf_strategy_admission.portfolio.enhancements import compute_hrp_weights
from etf_strategy_admission.strategy_api import (
    IntentBuildResult,
    StrategyRequest,
    make_target_portfolio,
)


def _cap_and_normalize(
    weights: dict[str, float], budget: float, max_single: float
) -> dict[str, float]:
    if not weights or budget <= 1e-12:
        return {}
    rem = {k: float(v) for k, v in weights.items() if float(v) > 1e-12}
    fixed: dict[str, float] = {}
    rem_budget = float(budget)
    while rem and rem_budget > 1e-12:
        tot = sum(rem.values())
        if tot <= 1e-12:
            break
        over = [k for k, v in rem.items() if (v / tot) * rem_budget > max_single + 1e-12]
        if not over:
            for k, v in rem.items():
                fixed[k] = (v / tot) * rem_budget
            break
        for k in over:
            fixed[k] = max_single
            rem_budget = max(0.0, rem_budget - max_single)
            rem.pop(k)
    return fixed


def generate_intent(request: StrategyRequest) -> IntentBuildResult:
    """Allocate multi-asset ETFs via HRP and modulate risk budget via Option IV/VRP/Skew."""
    signal = request.runtime.signal_config
    cov_window = max(20, int(signal.get("cov_window", 120)))
    rv_window = max(10, int(signal.get("rv_window", 20)))
    iv_z_window = max(10, int(signal.get("iv_z_window", 120)))
    iv_z_min_periods = max(5, int(signal.get("iv_z_min_periods", 15)))
    max_staleness_days = max(5, int(signal.get("max_option_staleness_days", 45)))
    min_risky_assets = max(2, int(signal.get("min_risky_assets", 4)))

    iv_z_stress = float(signal.get("iv_z_stress", 1.2))
    skew_z_stress = float(signal.get("skew_z_stress", 1.2))
    vrp_stress = float(signal.get("vrp_stress", -0.04))
    iv_z_caution = float(signal.get("iv_z_caution", 0.5))
    skew_z_caution = float(signal.get("skew_z_caution", 0.6))

    rb_normal = float(signal.get("risk_budget_normal", 0.72))
    rb_caution = float(signal.get("risk_budget_caution", 0.50))
    rb_stress = float(signal.get("risk_budget_stress", 0.30))
    gb_caution = float(signal.get("gold_boost_caution", 0.05))
    gb_stress = float(signal.get("gold_boost_stress", 0.15))

    primary_underlying = str(signal.get("primary_underlying", "510300.SH")).strip()
    fallback_underlying = str(signal.get("fallback_underlying", "510050.SH")).strip()
    gold_code = str(signal.get("gold_security_code", "518880.SH")).strip()
    defensive_code = str(signal.get("defensive_security_code", "511010.SH")).strip()

    max_single = (
        float(request.runtime.max_single_etf_weight)
        if request.runtime.max_single_etf_weight is not None
        else float(signal.get("max_single_weight", 0.45))
    )
    raw_max_sleeve = getattr(request.runtime, "max_sleeve_weight", None)
    max_sleeve = float(raw_max_sleeve) if raw_max_sleeve is not None else 1.0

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
        opt_df = request.data.dataset("etf_option_iv_surface")
    except KeyError:
        opt_df = pd.DataFrame()
    if opt_df.empty or not {"trade_date", "underlying_code", "atm_iv", "pcr_oi"}.issubset(
        opt_df.columns
    ):
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="DATA_BLOCKED",
            reason_codes=("OPTION_IV_SURFACE_UNAVAILABLE",),
        )

    as_of_ts = pd.Timestamp(request.context.as_of_date).normalize()
    odf = opt_df.copy()
    odf["trade_date"] = pd.to_datetime(odf["trade_date"]).dt.normalize()
    odf = odf.loc[odf["trade_date"] <= as_of_ts]
    if odf.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_OPTION_IV_HISTORY",),
        )

    odf["underlying_code"] = odf["underlying_code"].astype(str).str.strip()
    odf["atm_iv"] = pd.to_numeric(odf["atm_iv"], errors="coerce")
    if "skew_25d" in odf.columns:
        odf["skew_25d"] = pd.to_numeric(odf["skew_25d"], errors="coerce")
    else:
        odf["skew_25d"] = 0.0

    # Composite IV & Skew: prefer primary_underlying (510300.SH), else fallback (510050.SH)
    p_sub = (
        odf.loc[odf["underlying_code"] == primary_underlying]
        .sort_values("trade_date")
        .drop_duplicates(subset=["trade_date"], keep="last")
        .set_index("trade_date")[["atm_iv", "skew_25d"]]
    )
    f_sub = (
        odf.loc[odf["underlying_code"] == fallback_underlying]
        .sort_values("trade_date")
        .drop_duplicates(subset=["trade_date"], keep="last")
        .set_index("trade_date")[["atm_iv", "skew_25d"]]
    )
    comp = p_sub.combine_first(f_sub)
    if comp.empty:
        comp = (
            odf.sort_values("trade_date")
            .drop_duplicates(subset=["trade_date"], keep="last")
            .set_index("trade_date")[["atm_iv", "skew_25d"]]
        )
    comp = comp.sort_index().dropna(subset=["atm_iv"])
    if comp.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_OPTION_IV_HISTORY",),
        )

    latest_opt_dt = pd.Timestamp(comp.index[-1]).normalize()
    if int((as_of_ts - latest_opt_dt).days) > max_staleness_days:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("STALE_OPTION_IV_SURFACE",),
        )

    meta_by_code = {str(row["security_code"]): row for _, row in universe.iterrows()}
    codes = sorted(meta_by_code)
    prices = request.data.history(codes, fields=["close"])
    if prices.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_HRP_HISTORY",),
        )

    px = prices.copy()
    px["trade_date"] = pd.to_datetime(px["trade_date"]).dt.normalize()
    px["close"] = pd.to_numeric(px["close"], errors="coerce")
    px = px.dropna(subset=["trade_date", "close"])
    close_wide = (
        px.sort_values("trade_date")
        .drop_duplicates(subset=["trade_date", "security_code"], keep="last")
        .pivot(index="trade_date", columns="security_code", values="close")
        .sort_index()
    )
    close_wide = close_wide.loc[close_wide.index <= as_of_ts]
    if len(close_wide) < max(25, rv_window + 2):
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_HRP_HISTORY",),
        )

    # Reindex option surface onto union index before causal ffill to keep sparse dates
    opt_daily = (
        comp.reindex(close_wide.index.union(comp.index))
        .sort_index()
        .ffill()
        .reindex(close_wide.index)
    )
    atm_iv_series = opt_daily["atm_iv"].dropna()
    if atm_iv_series.empty:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_OPTION_IV_HISTORY",),
        )
    skew_series = opt_daily["skew_25d"].fillna(0.0)

    if len(atm_iv_series) < iv_z_min_periods:
        iv_z = 0.0
        skew_z = 0.0
    else:
        iv_tail = atm_iv_series.tail(iv_z_window)
        iv_std = max(0.01, float(iv_tail.std(ddof=1)))
        iv_z = (float(iv_tail.iloc[-1]) - float(iv_tail.mean())) / iv_std

        sk_tail = skew_series.loc[atm_iv_series.index].tail(iv_z_window)
        sk_std = max(0.01, float(sk_tail.std(ddof=1)))
        skew_z = (float(sk_tail.iloc[-1]) - float(sk_tail.mean())) / sk_std

    atm_iv_now = float(atm_iv_series.iloc[-1])
    skew_now = float(skew_series.loc[atm_iv_series.index[-1]])

    # Compute 20d realized vol of primary_underlying (or first risky equity ETF)
    rets_wide = close_wide.pct_change()
    rv_code = (
        primary_underlying
        if primary_underlying in rets_wide.columns
        else (
            fallback_underlying
            if fallback_underlying in rets_wide.columns
            else next((c for c in rets_wide.columns if c != defensive_code), None)
        )
    )
    rv20 = 0.18
    if rv_code is not None:
        r_sub = rets_wide[rv_code].dropna().tail(rv_window)
        if len(r_sub) >= max(10, rv_window // 2):
            rv20 = float(r_sub.std(ddof=1) * math.sqrt(243.0))
    vrp = atm_iv_now - rv20

    risky_codes = [c for c in codes if c != defensive_code and c in rets_wide.columns]
    min_obs = max(15, min(80, cov_window // 2))
    sub_r = rets_wide[risky_codes].tail(cov_window).dropna(axis=1, thresh=min_obs).fillna(0.0)
    if sub_r.shape[1] < min_risky_assets:
        return make_target_portfolio(
            request,
            pd.DataFrame(),
            observations=pd.DataFrame(),
            status="NO_REBALANCE",
            reason_codes=("INSUFFICIENT_HRP_HISTORY",),
        )

    hrp_w = compute_hrp_weights(sub_r.cov() * 243.0)

    stress = (iv_z > iv_z_stress) or (skew_z > skew_z_stress) or (vrp < vrp_stress)
    caution = (iv_z > iv_z_caution) or (skew_z > skew_z_caution)
    if stress:
        rb, gold_b, regime = rb_stress, gb_stress, "stress"
    elif caution:
        rb, gold_b, regime = rb_caution, gb_caution, "caution"
    else:
        rb, gold_b, regime = rb_normal, 0.0, "normal"

    def _has_recent_valid_close(c_code: str) -> bool:
        if c_code not in close_wide.columns:
            return False
        s_c = close_wide[c_code].dropna()
        return not s_c.empty and float(s_c.iloc[-1]) > 0.0 and math.isfinite(float(s_c.iloc[-1]))

    raw_weights = _cap_and_normalize(
        {str(c): float(v) for c, v in hrp_w.items()}, budget=rb, max_single=min(max_single, 0.35)
    )
    if gold_b > 0.0 and gold_code in meta_by_code and _has_recent_valid_close(gold_code):
        raw_weights[gold_code] = min(max_single, raw_weights.get(gold_code, 0.0) + gold_b)

    risky_sum = sum(raw_weights.values())
    if risky_sum > 1.0:
        scale = 1.0 / risky_sum
        for c in list(raw_weights):
            raw_weights[c] *= scale
        risky_sum = 1.0

    rem_def = max(0.0, 1.0 - risky_sum)
    if (
        defensive_code in meta_by_code
        and _has_recent_valid_close(defensive_code)
        and rem_def > 1e-12
    ):
        raw_weights[defensive_code] = min(max_single, rem_def)

    if max_sleeve < 1.0 - 1e-12:
        by_sleeve: dict[str, list[str]] = {}
        for code in raw_weights:
            by_sleeve.setdefault(str(meta_by_code[code]["sleeve"]), []).append(code)
        for sleeve_codes in by_sleeve.values():
            s_sum = sum(raw_weights[c] for c in sleeve_codes)
            if s_sum > max_sleeve + 1e-12:
                scale = max_sleeve / s_sum
                for code in sleeve_codes:
                    raw_weights[code] *= scale

    obs_code = primary_underlying if primary_underlying in meta_by_code else sorted(meta_by_code)[0]
    obs_rows = [
        {
            "security_code": obs_code,
            "atm_iv": atm_iv_now,
            "rv20": rv20,
            "vrp": vrp,
            "skew_25d": skew_now,
            "iv_z": iv_z,
            "skew_z": skew_z,
            "option_regime": regime,
            "risk_budget": rb,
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

    target_df = pd.DataFrame(target_rows)
    invested = float(target_df["target_weight"].sum()) if not target_df.empty else 0.0
    cash_target = max(0.0, 1.0 - invested) if invested < 1.0 - 1e-12 else None
    return make_target_portfolio(
        request,
        target_df,
        observations=pd.DataFrame(obs_rows),
        status="READY",
        rebalance_reason=f"option_vrp_skew_hrp_{regime}",
        cash_target_weight=cash_target,
    )
