#!/usr/bin/env python3
"""Fetch orthogonal Tier-2/3 ETF datasets via Tushare Pro HTTP API (zero extra pip deps).

Datasets written (strictly PIT with Shanghai ``known_at`` timestamps):
  1. ``etf_share_flow.parquet`` - Exchange daily ETF shares & net flow (`fund_share`)
  2. ``etf_nav_premium.parquet`` - PIT ETF/QDII NAV premium via `ann_date` (`fund_nav`)
  3. ``etf_option_iv_surface.parquet`` - ETF option ATM IV, 25D Skew & PCR (`opt_daily`)
  4. ``macro_bond_yield.parquet`` - US 2Y/10Y, USD/CNH, SHIBOR 3M + CN 2Y/10Y
  5. ``index_valuation.parquet``     - CSI 300 daily PE-TTM/PB (`index_dailybasic`)

Security: reads ``TUSHARE_TOKEN`` from environment variable (never hardcoded).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant is not allowed: {token}")

TUSHARE_URL = "https://api.tushare.pro"
USER_AGENT = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"

DEFAULT_OPTION_UNDERLYINGS: dict[str, tuple[str, str]] = {
    "510050.SH": ("SSE", "50ETF"),
    "510300.SH": ("SSE", "300ETF"),
    "510500.SH": ("SSE", "500ETF"),
    "159915.SZ": ("SZSE", "创业板ETF"),
}


class TushareHTTPClient:
    """Minimal rate-limit-aware Tushare Pro REST client using only Python stdlib."""

    def __init__(self, token: str, *, min_interval_sec: float = 0.12, max_retries: int = 3) -> None:
        self.token = token.strip()
        if not self.token:
            raise ValueError("TUSHARE_TOKEN is empty")
        self.min_interval_sec = float(min_interval_sec)
        self.max_retries = max(1, int(max_retries))
        self._last_call = 0.0

    def query(
        self, api_name: str, params: dict[str, Any] | None = None, fields: str = ""
    ) -> pd.DataFrame:
        payload = json.dumps(
            {
                "api_name": api_name,
                "token": self.token,
                "params": params or {},
                "fields": fields,
            }
        ).encode("utf-8")
        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            elapsed = time.monotonic() - self._last_call
            if elapsed < self.min_interval_sec:
                time.sleep(self.min_interval_sec - elapsed)
            self._last_call = time.monotonic()
            req = urllib.request.Request(
                TUSHARE_URL,
                data=payload,
                headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
            )
            try:
                with urllib.request.urlopen(req, timeout=25) as resp:
                    body = json.loads(
                        resp.read().decode("utf-8"), parse_constant=_reject_json_constant
                    )
                code = body.get("code")
                if code != 0:
                    raise RuntimeError(
                        f"Tushare {api_name} failed (code={code}): {body.get('msg')}"
                    )
                data = body.get("data") or {}
                cols = data.get("fields") or []
                items = data.get("items") or []
                return pd.DataFrame(items, columns=cols)
            except Exception as exc:
                last_err = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(1.0 * (attempt + 1))
        assert last_err is not None
        raise last_err


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _bs_price(s: float, k: float, t: float, r: float, sigma: float, is_call: bool) -> float:
    if t <= 1e-8 or sigma <= 1e-8 or s <= 0.0 or k <= 0.0:
        return max(0.0, (s - k) if is_call else (k - s))
    sqrt_t = math.sqrt(t)
    d1 = (math.log(s / k) + (r + 0.5 * sigma * sigma) * t) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    disc = math.exp(-r * t)
    if is_call:
        return s * _norm_cdf(d1) - k * disc * _norm_cdf(d2)
    return k * disc * _norm_cdf(-d2) - s * _norm_cdf(-d1)


def solve_bs_iv(
    price: float, s: float, k: float, t: float, r: float, is_call: bool
) -> float | None:
    """Bisection Black-Scholes implied volatility solver in [0.02, 3.0]."""
    if not (math.isfinite(price) and math.isfinite(s) and math.isfinite(k) and t > 2.0 / 365.0):
        return None
    intrinsic = max(0.0, (s - k * math.exp(-r * t)) if is_call else (k * math.exp(-r * t) - s))
    if price <= intrinsic + 1e-5:
        return None
    lo, hi = 0.02, 3.0
    p_lo = _bs_price(s, k, t, r, lo, is_call)
    p_hi = _bs_price(s, k, t, r, hi, is_call)
    if price < p_lo or price > p_hi:
        return None
    for _ in range(36):
        mid = 0.5 * (lo + hi)
        if _bs_price(s, k, t, r, mid, is_call) < price:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def load_catalog_codes(catalog_path: Path) -> list[str]:
    raw = yaml.safe_load(catalog_path.read_text(encoding="utf-8")) or {}
    instruments = raw.get("instruments") or []
    return sorted({str(item["security_code"]) for item in instruments if item.get("security_code")})


def fetch_etf_share_flow(
    client: TushareHTTPClient,
    codes: list[str],
    start_date: str,
    end_date: str,
) -> pd.DataFrame:
    frames: list[pd.DataFrame] = []
    for code in codes:
        try:
            df = client.query(
                "fund_share", {"ts_code": code, "start_date": start_date, "end_date": end_date}
            )
        except Exception:
            continue
        if df.empty:
            continue
        df = df.copy()
        df["trade_date"] = pd.to_datetime(df["trade_date"], format="%Y%m%d", errors="coerce")
        df["fd_share"] = pd.to_numeric(df["fd_share"], errors="coerce")
        df = df.dropna(subset=["trade_date", "fd_share"]).sort_values("trade_date")
        df = df.drop_duplicates(subset=["trade_date"], keep="last")
        df["security_code"] = str(code)
        df["net_share_change"] = df["fd_share"].diff()
        df["net_share_chg_pct"] = df["fd_share"].pct_change(fill_method=None)
        df["known_at"] = pd.to_datetime(
            df["trade_date"].dt.strftime("%Y-%m-%d") + " 19:00:00+08:00"
        )
        frames.append(
            df[
                [
                    "trade_date",
                    "security_code",
                    "fd_share",
                    "net_share_change",
                    "net_share_chg_pct",
                    "known_at",
                ]
            ]
        )
    if not frames:
        return pd.DataFrame(
            columns=[
                "trade_date",
                "security_code",
                "fd_share",
                "net_share_change",
                "net_share_chg_pct",
                "known_at",
            ]
        )
    return (
        pd.concat(frames, ignore_index=True)
        .sort_values(["trade_date", "security_code"])
        .reset_index(drop=True)
    )


def fetch_etf_nav_premium(
    client: TushareHTTPClient,
    codes: list[str],
    start_date: str,
    end_date: str,
    existing_prices: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Fetch PIT ETF/QDII NAV using Tushare's exact ``ann_date`` as ``known_at``."""
    price_map: dict[tuple[pd.Timestamp, str], float] = {}
    if existing_prices is not None and not existing_prices.empty:
        ep = existing_prices.copy()
        ep["trade_date"] = pd.to_datetime(ep["trade_date"])
        for r in ep[["trade_date", "security_code", "close"]].dropna().itertuples(index=False):
            price_map[(r.trade_date, str(r.security_code))] = float(r.close)

    frames: list[pd.DataFrame] = []
    for code in codes:
        try:
            nav = client.query(
                "fund_nav", {"ts_code": code, "start_date": start_date, "end_date": end_date}
            )
        except Exception:
            continue
        if nav.empty:
            continue
        nav = nav.copy()
        nav["nav_date"] = pd.to_datetime(nav["nav_date"], format="%Y%m%d", errors="coerce")
        nav["ann_date"] = pd.to_datetime(nav["ann_date"], format="%Y%m%d", errors="coerce").fillna(
            nav["nav_date"]
        )
        nav["unit_nav"] = pd.to_numeric(nav["unit_nav"], errors="coerce")
        nav["adj_nav"] = pd.to_numeric(nav.get("adj_nav", nav["unit_nav"]), errors="coerce")
        nav = nav.dropna(subset=["nav_date", "unit_nav"]).sort_values(["nav_date", "ann_date"])
        nav = nav.drop_duplicates(subset=["nav_date"], keep="last")

        # Pull daily close from Tushare only if not already in existing_prices
        missing_close = any((dt, code) not in price_map for dt in nav["nav_date"])
        if missing_close:
            try:
                px = client.query(
                    "fund_daily", {"ts_code": code, "start_date": start_date, "end_date": end_date}
                )
                if not px.empty:
                    px["trade_date"] = pd.to_datetime(
                        px["trade_date"], format="%Y%m%d", errors="coerce"
                    )
                    px["close"] = pd.to_numeric(px["close"], errors="coerce")
                    for r in px[["trade_date", "close"]].dropna().itertuples(index=False):
                        price_map[(r.trade_date, code)] = float(r.close)
            except Exception:
                pass

        nav["security_code"] = str(code)
        nav["trade_date"] = nav["nav_date"]
        nav["close"] = [price_map.get((dt, code), np.nan) for dt in nav["nav_date"]]
        nav["premium_pct"] = np.where(
            (nav["unit_nav"] > 0) & nav["close"].notna(),
            nav["close"] / nav["unit_nav"] - 1.0,
            np.nan,
        )
        # Strictly PIT: missing/same-day ann_date means NAV is known post-close (19:00 CST)
        same_or_earlier = nav["ann_date"].le(nav["nav_date"])
        nav["known_at"] = pd.to_datetime(
            np.where(
                same_or_earlier,
                nav["nav_date"].dt.strftime("%Y-%m-%d") + " 19:00:00+08:00",
                nav["ann_date"].dt.strftime("%Y-%m-%d") + " 09:00:00+08:00",
            )
        )
        frames.append(
            nav[
                [
                    "trade_date",
                    "security_code",
                    "nav_date",
                    "ann_date",
                    "unit_nav",
                    "adj_nav",
                    "close",
                    "premium_pct",
                    "known_at",
                ]
            ]
        )
    if not frames:
        return pd.DataFrame(
            columns=[
                "trade_date",
                "security_code",
                "nav_date",
                "ann_date",
                "unit_nav",
                "adj_nav",
                "close",
                "premium_pct",
                "known_at",
            ]
        )
    return (
        pd.concat(frames, ignore_index=True)
        .sort_values(["trade_date", "security_code"])
        .reset_index(drop=True)
    )


def _match_underlying_code(opt_name: str, exchange: str) -> str | None:
    name = str(opt_name or "")
    if exchange == "SSE":
        if "500ETF" in name:
            return "510500.SH"
        if "300ETF" in name:
            return "510300.SH"
        if "50ETF" in name and "科创" not in name:
            return "510050.SH"
    elif exchange == "SZSE":
        if "创业板ETF" in name:
            return "159915.SZ"
    return None


def fetch_etf_option_iv_surface(
    client: TushareHTTPClient,
    start_date: str,
    end_date: str,
    *,
    risk_free_rate: float = 0.02,
    max_trade_dates: int = 40,
) -> pd.DataFrame:
    """Compute daily ATM IV, 25D-proxy Skew, and PCR from Tushare SSE/SZSE ETF options."""
    basic_frames: list[pd.DataFrame] = []
    for exch in ("SSE", "SZSE"):
        try:
            b = client.query(
                "opt_basic",
                {"exchange": exch},
                fields="ts_code,name,call_put,exercise_price,list_date,delist_date",
            )
            if not b.empty:
                b["exchange"] = exch
                b["underlying_code"] = [_match_underlying_code(n, exch) for n in b["name"]]
                b = b.dropna(subset=["underlying_code"])
                basic_frames.append(b)
        except Exception:
            continue
    if not basic_frames:
        return pd.DataFrame(
            columns=[
                "trade_date",
                "underlying_code",
                "atm_iv_call",
                "atm_iv_put",
                "atm_iv",
                "skew_25d",
                "pcr_vol",
                "pcr_oi",
                "total_opt_oi",
                "known_at",
            ]
        )
    opt_meta = pd.concat(basic_frames, ignore_index=True)
    opt_meta["exercise_price"] = pd.to_numeric(opt_meta["exercise_price"], errors="coerce")
    opt_meta["delist_dt"] = pd.to_datetime(
        opt_meta["delist_date"], format="%Y%m%d", errors="coerce"
    )

    # Fetch underlying spot close series
    spot_map: dict[tuple[pd.Timestamp, str], float] = {}
    trade_dates_set: set[pd.Timestamp] = set()
    for ucode in sorted(DEFAULT_OPTION_UNDERLYINGS):
        try:
            px = client.query(
                "fund_daily", {"ts_code": ucode, "start_date": start_date, "end_date": end_date}
            )
            if not px.empty:
                px["trade_date"] = pd.to_datetime(
                    px["trade_date"], format="%Y%m%d", errors="coerce"
                )
                px["close"] = pd.to_numeric(px["close"], errors="coerce")
                for r in px[["trade_date", "close"]].dropna().itertuples(index=False):
                    spot_map[(r.trade_date, ucode)] = float(r.close)
                    trade_dates_set.add(r.trade_date)
        except Exception:
            continue

    trade_dates = sorted(trade_dates_set)[-max_trade_dates:]
    rows: list[dict[str, Any]] = []
    for dt in trade_dates:
        dt_str = dt.strftime("%Y%m%d")
        day_frames: list[pd.DataFrame] = []
        for exch in ("SSE", "SZSE"):
            try:
                od = client.query("opt_daily", {"exchange": exch, "trade_date": dt_str})
                if not od.empty:
                    day_frames.append(od)
            except Exception:
                continue
        if not day_frames:
            continue
        od_all = pd.concat(day_frames, ignore_index=True)
        merged = od_all.merge(
            opt_meta[["ts_code", "underlying_code", "call_put", "exercise_price", "delist_dt"]],
            on="ts_code",
            how="inner",
        )
        if merged.empty:
            continue
        merged["price"] = pd.to_numeric(merged["settle"], errors="coerce").fillna(
            pd.to_numeric(merged["close"], errors="coerce")
        )
        merged["vol"] = pd.to_numeric(merged["vol"], errors="coerce").fillna(0.0)
        merged["oi"] = pd.to_numeric(merged["oi"], errors="coerce").fillna(0.0)
        merged["dte"] = (merged["delist_dt"] - dt).dt.days

        for ucode, grp in merged.groupby("underlying_code"):
            spot = spot_map.get((dt, str(ucode)))
            if not spot or spot <= 0:
                continue
            calls = grp[grp["call_put"] == "C"]
            puts = grp[grp["call_put"] == "P"]
            c_vol = float(calls["vol"].sum())
            p_vol = float(puts["vol"].sum())
            c_oi = float(calls["oi"].sum())
            p_oi = float(puts["oi"].sum())
            pcr_vol = (p_vol / c_vol) if c_vol > 0 else np.nan
            pcr_oi = (p_oi / c_oi) if c_oi > 0 else np.nan
            total_oi = c_oi + p_oi

            # Focus on near-term contracts (10 <= DTE <= 75 days) for stable IV surface
            near = grp[(grp["dte"] >= 10) & (grp["dte"] <= 75) & (grp["price"] > 0)].copy()
            if near.empty:
                near = grp[(grp["dte"] >= 5) & (grp["dte"] <= 120) & (grp["price"] > 0)].copy()
            if near.empty:
                continue
            target_dte = float(near["dte"].min())
            front = near[near["dte"] == target_dte].copy()
            front["moneyness"] = front["exercise_price"] / spot

            t_yr = max(target_dte, 5.0) / 365.0
            ivs_call: list[tuple[float, float]] = []
            ivs_put: list[tuple[float, float]] = []
            for r in front.itertuples(index=False):
                iv = solve_bs_iv(
                    float(r.price),
                    spot,
                    float(r.exercise_price),
                    t_yr,
                    risk_free_rate,
                    is_call=(r.call_put == "C"),
                )
                if iv is not None:
                    if r.call_put == "C":
                        ivs_call.append((float(r.moneyness), iv))
                    else:
                        ivs_put.append((float(r.moneyness), iv))

            atm_c = min(ivs_call, key=lambda x: abs(x[0] - 1.0))[1] if ivs_call else np.nan
            atm_p = min(ivs_put, key=lambda x: abs(x[0] - 1.0))[1] if ivs_put else np.nan
            valid_atm = [v for v in (atm_c, atm_p) if pd.notna(v)]
            atm_iv = float(np.mean(valid_atm)) if valid_atm else np.nan

            # Proxy 25D skew: OTM put (~0.95 moneyness) minus OTM call (~1.05 moneyness)
            otm_p = [iv for m, iv in ivs_put if 0.90 <= m <= 0.98]
            otm_c = [iv for m, iv in ivs_call if 1.02 <= m <= 1.10]
            skew_25d = (
                (float(np.mean(otm_p)) - float(np.mean(otm_c))) if (otm_p and otm_c) else np.nan
            )

            rows.append(
                {
                    "trade_date": dt,
                    "underlying_code": str(ucode),
                    "atm_iv_call": atm_c,
                    "atm_iv_put": atm_p,
                    "atm_iv": atm_iv,
                    "skew_25d": skew_25d,
                    "pcr_vol": pcr_vol,
                    "pcr_oi": pcr_oi,
                    "total_opt_oi": total_oi,
                    "known_at": pd.Timestamp(f"{dt.date().isoformat()} 16:00:00+08:00"),
                }
            )

    if not rows:
        return pd.DataFrame(
            columns=[
                "trade_date",
                "underlying_code",
                "atm_iv_call",
                "atm_iv_put",
                "atm_iv",
                "skew_25d",
                "pcr_vol",
                "pcr_oi",
                "total_opt_oi",
                "known_at",
            ]
        )
    return pd.DataFrame(rows).sort_values(["trade_date", "underlying_code"]).reset_index(drop=True)


def fetch_macro_curve_fx_and_valuation(
    client: TushareHTTPClient,
    start_date: str,
    end_date: str,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Build ``macro_bond_yield`` (2Y/10Y, USD/CNH, SHIBOR 3M) & ``index_valuation``."""
    us_df = client.query("us_tycr", {"start_date": start_date, "end_date": end_date})
    if not us_df.empty:
        us_df = us_df.copy()
        us_df["trade_date"] = pd.to_datetime(us_df["date"], format="%Y%m%d", errors="coerce")
        us_df["us_2y"] = pd.to_numeric(us_df.get("y2"), errors="coerce")
        us_df["us_10y"] = pd.to_numeric(us_df.get("y10"), errors="coerce")
        us_df = (
            us_df[["trade_date", "us_2y", "us_10y"]]
            .dropna(subset=["trade_date"])
            .drop_duplicates("trade_date")
        )
    else:
        us_df = pd.DataFrame(columns=["trade_date", "us_2y", "us_10y"])

    fx_df = client.query(
        "fx_daily", {"ts_code": "USDCNH.FXCM", "start_date": start_date, "end_date": end_date}
    )
    if not fx_df.empty:
        fx_df = fx_df.copy()
        fx_df["trade_date"] = pd.to_datetime(fx_df["trade_date"], format="%Y%m%d", errors="coerce")
        bid = pd.to_numeric(fx_df.get("bid_close"), errors="coerce")
        ask = pd.to_numeric(fx_df.get("ask_close"), errors="coerce")
        fx_df["usd_cnh"] = 0.5 * (bid + ask)
        fx_df = (
            fx_df[["trade_date", "usd_cnh"]]
            .dropna(subset=["trade_date"])
            .drop_duplicates("trade_date")
        )
    else:
        fx_df = pd.DataFrame(columns=["trade_date", "usd_cnh"])

    shibor_df = client.query("shibor", {"start_date": start_date, "end_date": end_date})
    if not shibor_df.empty:
        shibor_df = shibor_df.copy()
        shibor_df["trade_date"] = pd.to_datetime(
            shibor_df["date"], format="%Y%m%d", errors="coerce"
        )
        shibor_df["shibor_3m"] = pd.to_numeric(shibor_df.get("3m"), errors="coerce")
        shibor_df = (
            shibor_df[["trade_date", "shibor_3m"]]
            .dropna(subset=["trade_date"])
            .drop_duplicates("trade_date")
        )
    else:
        shibor_df = pd.DataFrame(columns=["trade_date", "shibor_3m"])

    # China 2Y/10Y sovereign yield: AkShare bond_zh_us_rate (yc_cb requires higher Tushare tier)
    cn_df = pd.DataFrame(columns=["trade_date", "cn_2y", "cn_10y"])
    try:
        import akshare as ak  # type: ignore

        raw_cn = ak.bond_zh_us_rate(
            start_date=f"{start_date[:4]}-{start_date[4:6]}-{start_date[6:]}"
        )
        if raw_cn is not None and not raw_cn.empty:
            cn_df = (
                pd.DataFrame(
                    {
                        "trade_date": pd.to_datetime(raw_cn["日期"], errors="coerce"),
                        "cn_2y": pd.to_numeric(raw_cn.get("中国国债收益率2年"), errors="coerce"),
                        "cn_10y": pd.to_numeric(raw_cn.get("中国国债收益率10年"), errors="coerce"),
                    }
                )
                .dropna(subset=["trade_date"])
                .drop_duplicates("trade_date")
            )
            cn_df = cn_df[cn_df["trade_date"] <= pd.to_datetime(end_date, format="%Y%m%d")]
    except Exception:
        pass

    macro = us_df.merge(fx_df, on="trade_date", how="outer").merge(
        shibor_df, on="trade_date", how="outer"
    )
    macro = (
        macro.merge(cn_df, on="trade_date", how="outer")
        .sort_values("trade_date")
        .reset_index(drop=True)
    )
    for col in ("cn_2y", "cn_10y", "us_2y", "us_10y", "usd_cnh", "shibor_3m"):
        if col in macro.columns:
            macro[col] = macro[col].ffill()
    macro["cn_10y_2y_spread"] = macro["cn_10y"] - macro["cn_2y"]
    macro["us_10y_2y_spread"] = macro["us_10y"] - macro["us_2y"]
    # US 2Y/10Y and USD/CNH close after CN market close: strictly PIT T+1 08:00 CST
    macro["known_at"] = pd.to_datetime(
        (macro["trade_date"] + pd.Timedelta(days=1)).dt.strftime("%Y-%m-%d") + " 08:00:00+08:00"
    )

    val_raw = client.query(
        "index_dailybasic",
        {"ts_code": "000300.SH", "start_date": start_date, "end_date": end_date},
        fields="ts_code,trade_date,pe,pe_ttm,pb,turnover_rate,total_mv",
    )
    if not val_raw.empty:
        val = val_raw.copy()
        val["trade_date"] = pd.to_datetime(val["trade_date"], format="%Y%m%d", errors="coerce")
        val["index_code"] = val["ts_code"].astype(str)
        val["pe_ttm"] = pd.to_numeric(val["pe_ttm"], errors="coerce")
        val["pb"] = pd.to_numeric(val["pb"], errors="coerce")
        val["turnover_rate"] = pd.to_numeric(val["turnover_rate"], errors="coerce")
        val["known_at"] = pd.to_datetime(
            val["trade_date"].dt.strftime("%Y-%m-%d") + " 16:30:00+08:00"
        )
        val = (
            val[["trade_date", "index_code", "pe_ttm", "pb", "turnover_rate", "known_at"]]
            .dropna(subset=["trade_date", "pe_ttm"])
            .sort_values("trade_date")
            .reset_index(drop=True)
        )
    else:
        val = pd.DataFrame(
            columns=["trade_date", "index_code", "pe_ttm", "pb", "turnover_rate", "known_at"]
        )

    return macro, val


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Fetch orthogonal ETF datasets via Tushare Pro HTTP API."
    )
    parser.add_argument("--output-dir", required=True, help="Target PIT bundle directory.")
    parser.add_argument("--start-date", required=True, help="Start date YYYYMMDD.")
    parser.add_argument("--end-date", required=True, help="End date YYYYMMDD.")
    parser.add_argument(
        "--catalog", default="config/instrument_catalog.yaml", help="Instrument catalog YAML."
    )
    parser.add_argument("--codes", default="", help="Optional comma-separated ETF codes override.")
    parser.add_argument(
        "--token", default="", help="Optional Tushare token (defaults to env TUSHARE_TOKEN)."
    )
    parser.add_argument(
        "--max-option-days",
        type=int,
        default=30,
        help="Max recent trading days for option IV surface.",
    )
    parser.add_argument("--skip-options", action="store_true", help="Skip option IV surface fetch.")
    parser.add_argument(
        "--refresh-manifest",
        action="store_true",
        help="Refresh bundle_manifest.json after writing.",
    )
    args = parser.parse_args()

    token = args.token.strip() or os.environ.get("TUSHARE_TOKEN", "").strip()
    if not token:
        print(
            "ERROR: TUSHARE_TOKEN environment variable (or --token) is required.", file=sys.stderr
        )
        return 2

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    codes = (
        [c.strip() for c in args.codes.split(",") if c.strip()]
        if args.codes.strip()
        else load_catalog_codes(Path(args.catalog))
    )

    client = TushareHTTPClient(token)
    existing_prices = None
    px_path = out_dir / "etf_market_daily.parquet"
    if px_path.exists():
        existing_prices = pd.read_parquet(px_path)

    share_df = fetch_etf_share_flow(client, codes, args.start_date, args.end_date)
    share_df.to_parquet(out_dir / "etf_share_flow.parquet", index=False)
    print(f"Wrote etf_share_flow.parquet: {len(share_df)} rows ")

    nav_df = fetch_etf_nav_premium(
        client, codes, args.start_date, args.end_date, existing_prices=existing_prices
    )
    nav_df.to_parquet(out_dir / "etf_nav_premium.parquet", index=False)
    print(f"Wrote etf_nav_premium.parquet: {len(nav_df)} rows")

    if not args.skip_options:
        opt_df = fetch_etf_option_iv_surface(
            client, args.start_date, args.end_date, max_trade_dates=args.max_option_days
        )
        opt_df.to_parquet(out_dir / "etf_option_iv_surface.parquet", index=False)
        print(f"Wrote etf_option_iv_surface.parquet: {len(opt_df)} rows")

    macro_df, val_df = fetch_macro_curve_fx_and_valuation(client, args.start_date, args.end_date)
    macro_df.to_parquet(out_dir / "macro_bond_yield.parquet", index=False)
    val_df.to_parquet(out_dir / "index_valuation.parquet", index=False)
    print(f"Wrote macro_bond_yield ({len(macro_df)}) & index_valuation ({len(val_df)})")

    if args.refresh_manifest:
        from etf_strategy_admission.data.bundle import write_bundle_manifest

        manifest_path = out_dir / "bundle_manifest.json"
        prev = (
            json.loads(
                manifest_path.read_text(encoding="utf-8"),
                parse_constant=_reject_json_constant,
            )
            if manifest_path.exists()
            else {}
        )
        write_bundle_manifest(
            out_dir,
            bundle_id=str(prev.get("bundle_id", out_dir.name)),
            price_basis=str(prev.get("price_basis", "raw_with_adj_factor")),
            source_provider=str(prev.get("source_provider", "tushare_pro+akshare")),
        )
        print(f"Refreshed {manifest_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
