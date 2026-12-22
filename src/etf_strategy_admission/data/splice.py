"""Gate G1: Index Total-Return Splicing & Stress Windows.

Provides strictly causal backward ratio splicing from each ETF's listing date
using its tracking index returns minus daily expense/tracking drag, plus
full-period listing-bias checks and historical stress-window drawdown gates.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

TRADING_DAYS_PER_YEAR = 252.0
GATE_ID = "G1_INDEX_SPLICE"

FLAG_PROXY_UNVERIFIED = "PROXY_UNVERIFIED"
FLAG_LISTING_BIAS_ALERT = "LISTING_BIAS_ALERT"

DEFAULT_ANNUAL_DRAG_BPS: dict[str, float] = {
    "domestic_equity": 60.0,
    "bond": 30.0,
    "money": 25.0,
    "commodity": 80.0,
    "cross_border": 100.0,
    "reit": 70.0,
    "default": 60.0,
}


@dataclass(frozen=True)
class StressWindowSpec:
    """Historical stress window specification for Gate G1 drawdown checks."""

    window_id: str
    start: str
    end: str
    max_mdd_defensive: float
    max_mdd_offensive: float


DEFAULT_STRESS_WINDOWS: tuple[StressWindowSpec, ...] = (
    StressWindowSpec(
        window_id="crash_2015",
        start="2015-06-12",
        end="2016-01-29",
        max_mdd_defensive=-0.15,
        max_mdd_offensive=-0.35,
    ),
    StressWindowSpec(
        window_id="bear_2018",
        start="2018-01-26",
        end="2018-12-28",
        max_mdd_defensive=-0.15,
        max_mdd_offensive=-0.30,
    ),
    StressWindowSpec(
        window_id="dual_2022",
        start="2022-01-04",
        end="2022-10-31",
        max_mdd_defensive=-0.15,
        max_mdd_offensive=-0.30,
    ),
    StressWindowSpec(
        window_id="micro_2024",
        start="2024-01-02",
        end="2024-02-08",
        max_mdd_defensive=-0.10,
        max_mdd_offensive=-0.25,
    ),
)


@dataclass(frozen=True)
class SpliceConfig:
    """Configuration for index total-return splicing and G1 stress evaluation."""

    annual_drag_bps: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_ANNUAL_DRAG_BPS))
    require_proxy_for_late_listing: bool = True
    max_splice_mdd_degradation: float = -0.08
    max_anchor_gap_days: int = 5
    reference_start_date: str = "2015-01-01"
    synthetic_amount: float = 1e9
    stress_windows: tuple[StressWindowSpec, ...] = DEFAULT_STRESS_WINDOWS


def _normalize_trade_date(series: pd.Series) -> pd.Series:
    """Normalize trade dates to timezone-naive midnight timestamps."""
    ts = pd.to_datetime(series, errors="coerce")
    if isinstance(ts.dtype, pd.DatetimeTZDtype):
        ts = ts.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
    return ts.dt.normalize()


def _resolve_annual_drag_bps(
    symbol: str,
    meta: Mapping[str, Any],
    annual_drag_bps: Mapping[str, float],
) -> float:
    """Resolve annual drag in bps by symbol, metadata override, product_type, sleeve, or default."""
    if symbol in annual_drag_bps:
        return float(annual_drag_bps[symbol])
    meta_drag = meta.get("annual_drag_bps")
    if meta_drag is not None:
        return float(meta_drag)
    product_type = str(meta.get("product_type") or "").strip()
    if product_type and product_type in annual_drag_bps:
        return float(annual_drag_bps[product_type])
    sleeve = str(meta.get("sleeve") or "").strip()
    if sleeve and sleeve in annual_drag_bps:
        return float(annual_drag_bps[sleeve])
    return float(annual_drag_bps.get("default", DEFAULT_ANNUAL_DRAG_BPS["default"]))


def _candidate_proxy_keys(meta: Mapping[str, Any]) -> list[str]:
    """Extract ordered candidate index/proxy identifiers from instrument metadata."""
    candidates: list[str] = []
    tracking = meta.get("tracking_index")
    if isinstance(tracking, Mapping):
        for key in ("index_market_code", "code", "index_id"):
            val = tracking.get(key)
            if val is not None and str(val).strip():
                candidates.append(str(val).strip())
    elif isinstance(tracking, str) and tracking.strip():
        candidates.append(tracking.strip())

    for key in (
        "proxy_index_code",
        "proxy_code",
        "index_market_code",
        "tracking_index_id",
        "underlying_market_id",
    ):
        val = meta.get(key)
        if val is not None and str(val).strip():
            candidates.append(str(val).strip())

    return list(dict.fromkeys(candidates))


def _resolve_proxy_series(
    index_by_code: Mapping[str, pd.DataFrame],
    meta: Mapping[str, Any],
) -> tuple[str | None, pd.DataFrame | None]:
    """Match the first available proxy price series in index_prices."""
    for key in _candidate_proxy_keys(meta):
        frame = index_by_code.get(key)
        if frame is not None and not frame.empty:
            return key, frame
    return None, None


def _backward_ratio_splice(
    etf_anchor_close: float,
    etf_anchor_date: pd.Timestamp,
    proxy_df: pd.DataFrame,
    daily_drag: float,
    *,
    proxy_series_type: str = "price",
    max_anchor_gap_days: int = 5,
    synthetic_amount: float = 1e9,
) -> pd.DataFrame:
    """Build strictly causal backward-spliced OHLC rows prior to etf_anchor_date.

    For ``proxy_series_type == "price"``:
        raw_ret_t = I_t / I_{t-1} - 1
    For ``proxy_series_type == "annualized_rate_pct"`` (e.g. DR007):
        raw_ret_t = I_t / 100 / 252
    Then:
        adj_return_t = raw_ret_t - daily_drag
        P_{t-1} = P_t / (1 + adj_return_t)
    """
    pre_and_anchor = proxy_df.loc[proxy_df["trade_date"] <= etf_anchor_date].sort_values(
        "trade_date"
    )
    if pre_and_anchor.empty:
        return pd.DataFrame()

    latest_proxy_date = pd.Timestamp(pre_and_anchor["trade_date"].iloc[-1])
    anchor_gap_days = int((etf_anchor_date - latest_proxy_date).days)
    if anchor_gap_days < 0 or anchor_gap_days > max_anchor_gap_days:
        return pd.DataFrame()

    is_rate_pct = proxy_series_type == "annualized_rate_pct"
    if not is_rate_pct and len(pre_and_anchor) < 2:
        return pd.DataFrame()

    dates = pre_and_anchor["trade_date"].to_numpy()
    idx_close = pre_and_anchor["close"].to_numpy(dtype=float)

    n = len(idx_close)
    syn_close = np.empty(n, dtype=float)
    syn_close[-1] = float(etf_anchor_close)

    start_idx = n - 1
    for i in range(n - 1, 0, -1):
        prev_idx = idx_close[i - 1]
        curr_idx = idx_close[i]
        if is_rate_pct:
            if not np.isfinite(curr_idx):
                break
            raw_ret = curr_idx / 100.0 / TRADING_DAYS_PER_YEAR
        else:
            if (
                not np.isfinite(prev_idx)
                or not np.isfinite(curr_idx)
                or prev_idx <= 0
                or curr_idx <= 0
            ):
                break
            raw_ret = curr_idx / prev_idx - 1.0
        adj_ret = raw_ret - daily_drag
        gross = 1.0 + adj_ret
        if not np.isfinite(gross) or gross <= 0:
            break
        syn_close[i - 1] = syn_close[i] / gross
        start_idx = i - 1

    # When the proxy has a row on etf_anchor_date (gap == 0), exclude it because
    # the real ETF row is already present. When 0 < gap <= max_anchor_gap_days,
    # keep dates[-1] so the final pre-listing proxy day is not silently dropped.
    end_idx = n if anchor_gap_days > 0 else n - 1
    if start_idx >= end_idx:
        return pd.DataFrame()

    sl = slice(start_idx, end_idx)
    out = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(dates[sl]),
            "close": syn_close[sl],
        }
    )

    if is_rate_pct:
        out["open"] = syn_close[sl]
        out["high"] = syn_close[sl]
        out["low"] = syn_close[sl]
    else:
        idx_close_sl = idx_close[sl]
        scale = syn_close[sl] / idx_close_sl

        if "open" in pre_and_anchor.columns:
            idx_open = pre_and_anchor["open"].to_numpy(dtype=float)[sl]
            out["open"] = np.where(
                np.isfinite(idx_open) & (idx_open > 0), idx_open * scale, syn_close[sl]
            )
        else:
            out["open"] = syn_close[sl]

        if "high" in pre_and_anchor.columns:
            idx_high = pre_and_anchor["high"].to_numpy(dtype=float)[sl]
            raw_high = np.where(
                np.isfinite(idx_high) & (idx_high > 0), idx_high * scale, syn_close[sl]
            )
            out["high"] = np.maximum(raw_high, np.maximum(out["open"], out["close"]))
        else:
            out["high"] = np.maximum(out["open"], out["close"])

        if "low" in pre_and_anchor.columns:
            idx_low = pre_and_anchor["low"].to_numpy(dtype=float)[sl]
            raw_low = np.where(np.isfinite(idx_low) & (idx_low > 0), idx_low * scale, syn_close[sl])
            out["low"] = np.minimum(raw_low, np.minimum(out["open"], out["close"]))
        else:
            out["low"] = np.minimum(out["open"], out["close"])

    out["amount"] = float(synthetic_amount)
    out["volume"] = 0.0
    out["is_spliced"] = True
    return out


def _resolve_synthetic_amount(grp: pd.DataFrame, default_amount: float) -> float:
    """Estimate synthetic liquidity amount from first 20 positive ETF rows or default."""
    if "amount" not in grp.columns:
        return float(default_amount)
    first_20 = pd.to_numeric(grp["amount"].head(20), errors="coerce")
    pos = first_20.loc[np.isfinite(first_20) & (first_20 > 0)]
    if pos.empty:
        return float(default_amount)
    return float(pos.median())


def build_spliced_price_panel(
    etf_prices: pd.DataFrame,
    index_prices: pd.DataFrame,
    instrument_meta: dict[str, dict[str, Any]],
    config: SpliceConfig | None = None,
) -> tuple[pd.DataFrame, dict[str, object]]:
    """Splice pre-listing index total-return series onto ETF daily prices."""
    cfg = config if config is not None else SpliceConfig()

    etf = etf_prices.copy()
    if etf.empty:
        if "is_spliced" not in etf.columns:
            etf["is_spliced"] = pd.Series(dtype=bool)
        receipt: dict[str, object] = {
            "status": "PASS",
            "flags": [],
            "symbols": {},
            "spliced_symbols": [],
            "proxy_unverified": [],
            "reference_start_date": None,
        }
        return etf, receipt

    required_etf = {"trade_date", "security_code", "close"}
    missing_etf = sorted(required_etf - set(etf.columns))
    if missing_etf:
        raise ValueError(f"etf_prices missing required columns: {missing_etf}")

    etf["trade_date"] = _normalize_trade_date(etf["trade_date"])
    etf["security_code"] = etf["security_code"].astype(str)
    etf["close"] = pd.to_numeric(etf["close"], errors="coerce")
    etf["is_spliced"] = False

    index_by_code: dict[str, pd.DataFrame] = {}
    ref_dates: list[pd.Timestamp] = []
    if cfg.reference_start_date:
        cfg_ref = pd.to_datetime(cfg.reference_start_date, errors="coerce")
        if pd.notna(cfg_ref):
            if cfg_ref.tz is not None:
                cfg_ref = cfg_ref.tz_convert("Asia/Shanghai").tz_localize(None)
            ref_dates.append(cfg_ref.normalize())
    etf_min_date = etf["trade_date"].min()
    if pd.notna(etf_min_date):
        ref_dates.append(etf_min_date)

    if index_prices is not None and not index_prices.empty:
        required_idx = {"trade_date", "security_code", "close"}
        missing_idx = sorted(required_idx - set(index_prices.columns))
        if missing_idx:
            raise ValueError(f"index_prices missing required columns: {missing_idx}")
        idx_norm = index_prices.copy()
        idx_norm["trade_date"] = _normalize_trade_date(idx_norm["trade_date"])
        idx_norm["security_code"] = idx_norm["security_code"].astype(str)
        idx_norm["close"] = pd.to_numeric(idx_norm["close"], errors="coerce")
        idx_norm = idx_norm.dropna(subset=["trade_date", "close"])
        idx_min_date = idx_norm["trade_date"].min()
        if pd.notna(idx_min_date):
            ref_dates.append(idx_min_date)
        for code, grp in idx_norm.groupby("security_code", sort=False):
            index_by_code[str(code)] = grp.drop_duplicates(
                subset=["trade_date"], keep="last"
            ).sort_values("trade_date")

    reference_start = min(ref_dates) if ref_dates else None

    synthetic_frames: list[pd.DataFrame] = []
    symbol_receipts: dict[str, dict[str, object]] = {}
    spliced_symbols: list[str] = []
    proxy_unverified: list[str] = []

    etf_grouped = {
        str(code): grp.sort_values("trade_date")
        for code, grp in etf.groupby("security_code", sort=True)
    }

    for symbol in sorted(etf_grouped):
        grp = etf_grouped[symbol]
        meta = instrument_meta.get(symbol, {})
        grp_valid = (
            grp.loc[grp["trade_date"].notna() & np.isfinite(grp["close"]) & (grp["close"] > 0)]
            .drop_duplicates(subset=["trade_date"], keep="last")
            .sort_values("trade_date")
        )
        first_etf_date = (
            grp_valid["trade_date"].min() if not grp_valid.empty else grp["trade_date"].min()
        )
        listing_raw = meta.get("listing_date")
        listing_ts = pd.to_datetime(listing_raw, errors="coerce") if listing_raw else pd.NaT
        if pd.notna(listing_ts) and listing_ts.tz is not None:
            listing_ts = listing_ts.tz_convert("Asia/Shanghai").tz_localize(None)
        if pd.notna(listing_ts):
            listing_ts = listing_ts.normalize()

        effective_listing = listing_ts if pd.notna(listing_ts) else first_etf_date
        is_late_listed = bool(
            reference_start is not None
            and pd.notna(effective_listing)
            and effective_listing > reference_start
        )

        anchor_row: pd.Series | None = None
        if not grp_valid.empty:
            anchor_candidates = grp_valid.loc[grp_valid["trade_date"] >= effective_listing]
            anchor_row = (
                anchor_candidates.iloc[0] if not anchor_candidates.empty else grp_valid.iloc[0]
            )
        anchor_date = anchor_row["trade_date"] if anchor_row is not None else pd.NaT
        anchor_close = float(anchor_row["close"]) if anchor_row is not None else float("nan")

        annual_bps = _resolve_annual_drag_bps(symbol, meta, cfg.annual_drag_bps)
        daily_drag = annual_bps / 10000.0 / TRADING_DAYS_PER_YEAR
        proxy_series_type = str(meta.get("proxy_series_type") or "price").strip()

        proxy_code, proxy_df = _resolve_proxy_series(index_by_code, meta)
        spliced_rows = pd.DataFrame()
        if (
            proxy_df is not None
            and pd.notna(anchor_date)
            and np.isfinite(anchor_close)
            and anchor_close > 0
        ):
            syn_amount = _resolve_synthetic_amount(grp_valid, cfg.synthetic_amount)
            spliced_rows = _backward_ratio_splice(
                etf_anchor_close=anchor_close,
                etf_anchor_date=anchor_date,
                proxy_df=proxy_df,
                daily_drag=daily_drag,
                proxy_series_type=proxy_series_type,
                max_anchor_gap_days=cfg.max_anchor_gap_days,
                synthetic_amount=syn_amount,
            )

        status = "ETF_ONLY"
        sym_flags: list[str] = []
        if not spliced_rows.empty:
            spliced_rows["security_code"] = symbol
            anchor_adj_raw = anchor_row.get("adj_factor") if anchor_row is not None else None
            anchor_adj_num = (
                float(anchor_adj_raw)
                if anchor_adj_raw is not None and pd.notna(anchor_adj_raw)
                else float("nan")
            )
            anchor_adj = (
                anchor_adj_num if np.isfinite(anchor_adj_num) and anchor_adj_num > 0 else 1.0
            )
            if "adj_factor" in etf.columns or "adj_factor" not in spliced_rows.columns:
                if "adj_factor" in etf.columns:
                    spliced_rows["adj_factor"] = anchor_adj
            if "known_at" in etf.columns:
                syn_known = pd.to_datetime(spliced_rows["trade_date"]).dt.tz_localize(
                    "Asia/Shanghai"
                ) + pd.Timedelta(hours=15, minutes=5)
                if isinstance(etf["known_at"].dtype, pd.DatetimeTZDtype):
                    syn_known = syn_known.dt.tz_convert(etf["known_at"].dtype.tz)
                elif pd.api.types.is_datetime64_any_dtype(etf["known_at"].dtype):
                    syn_known = syn_known.dt.tz_localize(None)
                spliced_rows["known_at"] = syn_known
            for col in etf.columns:
                if col not in spliced_rows.columns:
                    spliced_rows[col] = np.nan
            spliced_rows = spliced_rows[etf.columns]
            existing_dates = set(grp["trade_date"].dropna())
            spliced_rows = spliced_rows.loc[~spliced_rows["trade_date"].isin(existing_dates)]
            if not spliced_rows.empty:
                synthetic_frames.append(spliced_rows)
                spliced_symbols.append(symbol)
                status = "SPLICED"

        if is_late_listed and status != "SPLICED" and cfg.require_proxy_for_late_listing:
            proxy_unverified.append(symbol)
            sym_flags.append(FLAG_PROXY_UNVERIFIED)
            status = FLAG_PROXY_UNVERIFIED

        symbol_receipts[symbol] = {
            "status": status,
            "flags": sym_flags,
            "listing_date": (
                effective_listing.strftime("%Y-%m-%d") if pd.notna(effective_listing) else None
            ),
            "anchor_date": anchor_date.strftime("%Y-%m-%d") if pd.notna(anchor_date) else None,
            "proxy_code": proxy_code,
            "proxy_series_type": proxy_series_type,
            "annual_drag_bps": annual_bps,
            "daily_drag": daily_drag,
            "spliced_rows": int(len(spliced_rows)),
            "is_late_listed": is_late_listed,
        }

    if synthetic_frames:
        panel = pd.concat([etf, *synthetic_frames], ignore_index=True)
    else:
        panel = etf

    panel["is_spliced"] = panel["is_spliced"].astype(bool)
    panel = panel.sort_values(["security_code", "trade_date"]).reset_index(drop=True)

    flags: list[str] = [FLAG_PROXY_UNVERIFIED] if proxy_unverified else []
    receipt = {
        "status": "WATCH" if proxy_unverified else "PASS",
        "flags": flags,
        "symbols": symbol_receipts,
        "spliced_symbols": spliced_symbols,
        "proxy_unverified": proxy_unverified,
        "reference_start_date": (
            reference_start.strftime("%Y-%m-%d") if reference_start is not None else None
        ),
    }
    return panel, receipt


def _extract_equity_series(frame: pd.DataFrame) -> pd.Series:
    """Extract a date-indexed equity curve from a daily performance DataFrame."""
    empty = pd.Series(dtype=float, index=pd.DatetimeIndex([], name="trade_date"))
    if frame.empty:
        return empty

    work = frame.copy()
    if "trade_date" in work.columns:
        dates = _normalize_trade_date(work["trade_date"])
    elif isinstance(work.index, pd.DatetimeIndex):
        dates = _normalize_trade_date(pd.Series(work.index, index=work.index))
    else:
        raise ValueError("Daily performance frame must contain 'trade_date' or a DatetimeIndex")

    valid_dates = dates.notna().to_numpy()
    work = work.loc[valid_dates]
    dates_clean = pd.DatetimeIndex(dates.loc[valid_dates])
    if work.empty:
        return empty

    for equity_col in ("equity", "nav", "portfolio_value"):
        if equity_col in work.columns:
            eq = pd.to_numeric(work[equity_col], errors="coerce")
            series = pd.Series(eq.to_numpy(dtype=float), index=dates_clean).dropna().sort_index()
            series = series[~series.index.duplicated(keep="last")]
            return series

    for ret_col in ("net_return", "daily_return", "return", "ret"):
        if ret_col in work.columns:
            rets = pd.to_numeric(work[ret_col], errors="coerce").fillna(0.0)
            series = pd.Series(rets.to_numpy(dtype=float), index=dates_clean).sort_index()
            series = series[~series.index.duplicated(keep="last")]
            raw_vals = series.to_numpy(dtype=float)
            if not np.isfinite(raw_vals).all():
                return pd.Series(
                    np.where(np.isfinite(raw_vals), (1.0 + raw_vals), np.inf),
                    index=series.index,
                    dtype=float,
                )
            return (1.0 + series).cumprod()

    raise ValueError(
        "Daily performance frame must contain an equity column ('equity'/'nav') "
        "or return column ('net_return'/'daily_return'/'return'/'ret')"
    )


def _compute_mdd(equity: pd.Series) -> float | None:
    """Compute maximum drawdown (negative float) of an equity curve.

    Returns ``None`` if empty or containing non-finite values.
    Returns ``-1.0`` if equity hits zero or negative (full wipeout).
    """
    clean = equity.dropna()
    if clean.empty:
        return None
    arr = clean.to_numpy(dtype=float)
    if not np.isfinite(arr).all():
        return None
    if (arr <= 0).any():
        return -1.0
    running_max = np.maximum.accumulate(arr)
    drawdowns = arr / running_max - 1.0
    return float(np.min(drawdowns))


def evaluate_g1_splice_stress(
    spliced_daily: pd.DataFrame,
    etf_only_daily: pd.DataFrame | None,
    strategy_profile: str,
    proxy_receipt: dict[str, object],
    config: SpliceConfig | None = None,
) -> dict[str, object]:
    """Evaluate Gate G1: listing-bias degradation and stress-window drawdowns."""
    cfg = config if config is not None else SpliceConfig()
    profile = strategy_profile.strip().lower()
    if profile not in {"defensive", "offensive"}:
        raise ValueError(
            f"Unsupported strategy_profile '{strategy_profile}'; "
            "expected 'defensive' or 'offensive'"
        )

    flags: list[str] = []
    has_blocked = False
    spliced_equity = _extract_equity_series(spliced_daily)
    is_empty = spliced_equity.empty
    if is_empty:
        flags.append("EMPTY_SPLICED_EQUITY")
    elif not np.isfinite(spliced_equity.to_numpy(dtype=float)).all():
        flags.append("NON_FINITE_EQUITY")
        has_blocked = True

    spliced_mdd = _compute_mdd(spliced_equity)

    etf_only_mdd: float | None = None
    mdd_degradation: float | None = None
    if etf_only_daily is not None and not etf_only_daily.empty:
        etf_only_equity = _extract_equity_series(etf_only_daily)
        if (
            not etf_only_equity.empty
            and not np.isfinite(etf_only_equity.to_numpy(dtype=float)).all()
        ):
            flags.append("NON_FINITE_ETF_ONLY_EQUITY")
            has_blocked = True
        etf_only_mdd = _compute_mdd(etf_only_equity)
        if spliced_mdd is not None and etf_only_mdd is not None:
            mdd_degradation = spliced_mdd - etf_only_mdd
            if mdd_degradation < cfg.max_splice_mdd_degradation:
                flags.append(FLAG_LISTING_BIAS_ALERT)

    receipt_flags = proxy_receipt.get("flags", [])
    receipt_unverified = proxy_receipt.get("proxy_unverified", [])
    has_proxy_unverified = (
        isinstance(receipt_flags, (list, tuple, set)) and FLAG_PROXY_UNVERIFIED in receipt_flags
    ) or (isinstance(receipt_unverified, (list, tuple, set)) and len(receipt_unverified) > 0)
    if has_proxy_unverified:
        flags.append(FLAG_PROXY_UNVERIFIED)

    windows_result: dict[str, dict[str, object]] = {}
    has_window_breach = False
    has_insufficient_window = False
    for spec in cfg.stress_windows:
        threshold = spec.max_mdd_defensive if profile == "defensive" else spec.max_mdd_offensive
        start_ts = pd.Timestamp(spec.start)
        end_ts = pd.Timestamp(spec.end)
        window_eq = spliced_equity.loc[
            (spliced_equity.index >= start_ts) & (spliced_equity.index <= end_ts)
        ]
        if len(window_eq) < 2:
            has_insufficient_window = True
            flags.append(f"STRESS_WINDOW_MISSING:{spec.window_id}")
            windows_result[spec.window_id] = {
                "start": spec.start,
                "end": spec.end,
                "threshold": threshold,
                "mdd": None,
                "observations": int(len(window_eq)),
                "status": "INSUFFICIENT_DATA",
            }
            continue

        window_mdd = _compute_mdd(window_eq)
        if window_mdd is None:
            win_status = "BLOCKED"
            has_blocked = True
            flags.append(f"STRESS_NON_FINITE:{spec.window_id}")
        elif window_mdd < threshold:
            win_status = "REJECT"
            has_window_breach = True
            flags.append(f"STRESS_BREACH:{spec.window_id}")
        else:
            win_status = "PASS"

        windows_result[spec.window_id] = {
            "start": spec.start,
            "end": spec.end,
            "threshold": threshold,
            "mdd": window_mdd,
            "observations": int(len(window_eq)),
            "status": win_status,
        }

    dedup_flags = list(dict.fromkeys(flags))

    if has_blocked:
        status = "BLOCKED"
    elif has_window_breach:
        status = "REJECT"
    elif (
        is_empty
        or has_insufficient_window
        or FLAG_LISTING_BIAS_ALERT in dedup_flags
        or FLAG_PROXY_UNVERIFIED in dedup_flags
    ):
        status = "WATCH"
    else:
        status = "PASS"

    metrics: dict[str, object] = {
        "strategy_profile": profile,
        "spliced_mdd": spliced_mdd,
        "etf_only_mdd": etf_only_mdd,
        "mdd_degradation": mdd_degradation,
        "max_splice_mdd_degradation": cfg.max_splice_mdd_degradation,
        "spliced_observations": int(len(spliced_equity)),
        "proxy_unverified_count": (
            len(receipt_unverified) if isinstance(receipt_unverified, (list, tuple, set)) else 0
        ),
    }

    return {
        "gate": GATE_ID,
        "status": status,
        "flags": dedup_flags,
        "metrics": metrics,
        "windows": windows_result,
    }
