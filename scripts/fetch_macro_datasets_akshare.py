#!/usr/bin/env python3
"""Fetch optional Tier-2 macro datasets (macro_bond_yield, index_valuation & macro_fx_usdcny).

Outputs Parquet files conforming to `config/data_catalog.yaml` in `etf-strategy-admission`:
  - macro_bond_yield.parquet: trade_date, cn_10y, us_10y, known_at
  - index_valuation.parquet:  trade_date, index_code, pe_ttm, known_at
  - macro_fx_usdcny.parquet:  trade_date, usdcny, known_at

Usage:
  python3 fetch_macro_datasets_akshare.py --output-dir /path/to/pit_bundle
"""

from __future__ import annotations

import argparse
import io
import os
import re
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml

from etf_strategy_admission.data.bundle import write_bundle_manifest

_MANIFEST_METADATA_KEYS = (
    "source_provider",
    "source_version",
    "bundle_id",
    "exporter_release",
    "exporter_sha256",
    "dataset_schemas",
    "adjustment_policy",
    "known_at_policy",
    "pit_policy",
    "dataset_readiness",
    "price_basis",
    "benchmark_id",
)


def select_pe_ttm_column(columns: Sequence[object]) -> str | None:
    """Select the weighted rolling PE-TTM column without matching equal-weighted static PE."""
    col_strs = [str(c).strip() for c in columns]
    for exact in ("滚动市盈率", "市盈率"):
        if exact in col_strs:
            return exact
    for col in col_strs:
        if "滚动市盈率" in col and "等权" not in col and "中位数" not in col:
            return col
    for col in col_strs:
        if "滚动市盈率" in col:
            return col
    return None


def _parse_start_date(value: str) -> tuple[str, pd.Timestamp]:
    """Parse start date in YYYYMMDD or YYYY-MM-DD format."""
    text = str(value).strip()
    if re.fullmatch(r"\d{8}", text):
        ts = pd.to_datetime(text, format="%Y%m%d", errors="coerce")
    elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        ts = pd.to_datetime(text, format="%Y-%m-%d", errors="coerce")
    else:
        ts = pd.NaT
    if pd.isna(ts):
        raise ValueError(f"Invalid start_date {value!r}: expected YYYYMMDD or YYYY-MM-DD")
    normalized = pd.Timestamp(ts).normalize()
    return normalized.strftime("%Y%m%d"), normalized


def fetch_macro_bond_yield(start_date: str = "20150101") -> pd.DataFrame:
    """Fetch China & US 10Y sovereign bond yields via AkShare (`bond_zh_us_rate`)."""
    import akshare as ak

    start_yyyymmdd, start_ts = _parse_start_date(start_date)
    raw = ak.bond_zh_us_rate(start_date=start_yyyymmdd)
    if raw is None or raw.empty:
        raise RuntimeError("ak.bond_zh_us_rate returned an empty DataFrame")
    date_col = next((c for c in raw.columns if "日期" in str(c)), raw.columns[0])
    cn_col = next((c for c in raw.columns if "中国国债收益率10年" in str(c)), None)
    us_col = next((c for c in raw.columns if "美国国债收益率10年" in str(c)), None)
    if cn_col is None or us_col is None:
        raise RuntimeError(f"Unexpected columns from ak.bond_zh_us_rate: {list(raw.columns)}")

    df = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(raw[date_col], errors="coerce"),
            "cn_10y": pd.to_numeric(raw[cn_col], errors="coerce"),
            "us_10y": pd.to_numeric(raw[us_col], errors="coerce"),
        }
    )
    df = (
        df.dropna(subset=["trade_date"])
        .sort_values("trade_date")
        .drop_duplicates("trade_date", keep="last")
    )
    # Forward-fill holiday mismatches between CN and US bond calendars (strictly causal)
    df["cn_10y"] = df["cn_10y"].ffill()
    df["us_10y"] = df["us_10y"].ffill()
    df = (
        df.loc[df["trade_date"] >= start_ts]
        .dropna(subset=["cn_10y", "us_10y"])
        .reset_index(drop=True)
    )
    if df.empty:
        raise RuntimeError("fetch_macro_bond_yield produced an empty DataFrame")
    for col in ("cn_10y", "us_10y"):
        vals = df[col].to_numpy(dtype=float)
        if not np.isfinite(vals).all() or (vals < -5.0).any() or (vals > 30.0).any():
            raise ValueError(
                f"Implausible {col} yield values detected (expected finite percentage in "
                f"[-5.0, 30.0]): min={float(np.nanmin(vals)):.6g}, max={float(np.nanmax(vals)):.6g}"
            )
    # Mark known_at conservatively at T+1 08:00+08:00 (US 10Y closes after CN market close)
    df["known_at"] = (df["trade_date"] + pd.Timedelta(days=1)).dt.strftime(
        "%Y-%m-%d 08:00:00+08:00"
    )
    df["known_at"] = pd.to_datetime(df["known_at"])
    return df


def fetch_index_valuation(
    symbol: str = "沪深300",
    index_code: str = "000300.SH",
    start_date: str | None = None,
) -> pd.DataFrame:
    """Fetch CSI 300 rolling PE-TTM via AkShare (`stock_index_pe_lg`)."""
    import akshare as ak

    start_ts = _parse_start_date(start_date)[1] if start_date is not None else None
    raw = ak.stock_index_pe_lg(symbol=symbol)
    if raw is None or raw.empty:
        raise RuntimeError("ak.stock_index_pe_lg returned an empty DataFrame")
    date_col = next((c for c in raw.columns if "日期" in str(c)), raw.columns[0])
    pe_col = select_pe_ttm_column(list(raw.columns))
    if pe_col is None:
        raise RuntimeError(f"Unexpected columns from ak.stock_index_pe_lg: {list(raw.columns)}")

    df = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(raw[date_col], errors="coerce"),
            "index_code": index_code,
            "pe_ttm": pd.to_numeric(raw[pe_col], errors="coerce"),
        }
    )
    df = (
        df.dropna(subset=["trade_date", "pe_ttm"])
        .loc[lambda d: (d["pe_ttm"] > 3.0) & (d["pe_ttm"] < 150.0)]
        .sort_values("trade_date")
        .drop_duplicates("trade_date", keep="last")
        .reset_index(drop=True)
    )
    if start_ts is not None:
        df = df.loc[df["trade_date"] >= start_ts].reset_index(drop=True)
    if df.empty:
        raise RuntimeError("fetch_index_valuation produced an empty DataFrame")
    df["known_at"] = df["trade_date"].dt.strftime("%Y-%m-%d 18:00:00+08:00")
    df["known_at"] = pd.to_datetime(df["known_at"])
    return df


_FRED_DEXCHUS_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DEXCHUS"
_HTTP_USER_AGENT = (
    "Mozilla/5.0 (compatible; Google-Agent; "
    "+https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
)


def _normalize_usdcny_frame(raw_df: pd.DataFrame, *, start_ts: pd.Timestamp) -> pd.DataFrame:
    """Validate and normalize a (trade_date, usdcny) DataFrame with conservative PIT known_at."""
    df = raw_df.copy()
    df["trade_date"] = pd.to_datetime(df["trade_date"], errors="coerce")
    df["usdcny"] = pd.to_numeric(df["usdcny"], errors="coerce")
    df = (
        df.dropna(subset=["trade_date", "usdcny"])
        .sort_values("trade_date")
        .drop_duplicates("trade_date", keep="last")
        .reset_index(drop=True)
    )
    if df.empty:
        raise RuntimeError("USDCNY raw frame produced zero valid rows")
    # SAFE/CFETS central parity is quoted per 100 USD (e.g., 710.5 -> 7.105)
    if float(df["usdcny"].median()) > 50.0:
        df["usdcny"] = df["usdcny"] / 100.0
    df = df.loc[df["trade_date"] >= start_ts].reset_index(drop=True)
    if df.empty:
        raise RuntimeError(
            "fetch_macro_fx_usdcny produced an empty DataFrame after start_date filter"
        )
    vals = df["usdcny"].to_numpy(dtype=float)
    if not np.isfinite(vals).all() or (vals < 4.0).any() or (vals > 12.0).any():
        raise ValueError(
            f"Implausible usdcny values detected (expected finite rate in [4.0, 12.0]): "
            f"min={float(np.nanmin(vals)):.6g}, max={float(np.nanmax(vals)):.6g}"
        )
    # Mark known_at conservatively at T+1 08:00+08:00 (safe for both SAFE parity and FRED H.10)
    df["known_at"] = pd.to_datetime(
        (df["trade_date"] + pd.Timedelta(days=1)).dt.strftime("%Y-%m-%d 08:00:00+08:00")
    )
    return df[["trade_date", "usdcny", "known_at"]].reset_index(drop=True)


def _fetch_usdcny_akshare_safe() -> pd.DataFrame:
    """Fetch official SAFE/CFETS USD/CNY central parity via AkShare (`currency_boc_safe`)."""
    import akshare as ak

    raw = ak.currency_boc_safe()
    if raw is None or raw.empty:
        raise RuntimeError("ak.currency_boc_safe returned an empty DataFrame")
    date_col = next((c for c in raw.columns if "日期" in str(c)), raw.columns[0])
    usd_col = next((c for c in raw.columns if str(c).strip() == "美元"), None)
    if usd_col is None:
        usd_col = next((c for c in raw.columns if "美元" in str(c)), None)
    if usd_col is None:
        raise RuntimeError(f"Unexpected columns from ak.currency_boc_safe: {list(raw.columns)}")
    return pd.DataFrame({"trade_date": raw[date_col], "usdcny": raw[usd_col]})


def _fetch_usdcny_fred_dexchus(timeout: float = 20.0) -> pd.DataFrame:
    """Fetch Federal Reserve H.10 USD/CNY spot series (`DEXCHUS`) from FRED CSV."""
    req = urllib.request.Request(
        _FRED_DEXCHUS_URL,
        headers={"User-Agent": _HTTP_USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = resp.read().decode("utf-8")
    raw = pd.read_csv(io.StringIO(payload), na_values=[".", "", "NA", "NaN"])
    if raw.empty or len(raw.columns) < 2:
        raise RuntimeError("FRED DEXCHUS CSV returned empty or malformed payload")
    return pd.DataFrame({"trade_date": raw.iloc[:, 0], "usdcny": raw.iloc[:, 1]})


def fetch_macro_fx_usdcny(
    start_date: str = "20150101",
    source: str = "auto",
) -> pd.DataFrame:
    """Fetch daily USD/CNY rate via SAFE/CFETS (AkShare) primary and FRED DEXCHUS failover.

    Parameters
    ----------
    start_date:
        Start date in YYYYMMDD or YYYY-MM-DD format.
    source:
        ``"auto"`` (SAFE/AkShare primary with automatic failover to FRED DEXCHUS),
        ``"akshare"`` (SAFE/CFETS only), or ``"fred"`` (FRED DEXCHUS only).
    """
    _, start_ts = _parse_start_date(start_date)
    mode = str(source).strip().lower()
    if mode not in {"auto", "akshare", "fred"}:
        raise ValueError(f"Unsupported FX source {source!r}: expected 'auto', 'akshare', or 'fred'")

    errors: list[str] = []
    fetchers = (
        [("akshare", _fetch_usdcny_akshare_safe), ("fred", _fetch_usdcny_fred_dexchus)]
        if mode == "auto"
        else [("akshare", _fetch_usdcny_akshare_safe)]
        if mode == "akshare"
        else [("fred", _fetch_usdcny_fred_dexchus)]
    )
    for name, fn in fetchers:
        try:
            raw = fn()
            return _normalize_usdcny_frame(raw, start_ts=start_ts)
        except Exception as exc:
            errors.append(f"{name}: {exc}")
    raise RuntimeError("All USD/CNY FX sources failed: " + "; ".join(errors))


def expand_monthly_valuation_to_daily(
    val_df: pd.DataFrame,
    etf_daily_df: pd.DataFrame,
    *,
    proxy_code: str = "510300.SH",
    index_code: str = "000300.SH",
) -> pd.DataFrame:
    """Causally expand monthly PE-TTM snapshots to daily trading sessions.

    For each trading date t, uses the latest snapshot m <= t and scales PE-TTM by
    the proxy ETF's adjusted close ratio adj_close(t) / adj_close(m) (zero lookahead).
    """
    proxy = etf_daily_df.loc[etf_daily_df["security_code"].astype(str).eq(proxy_code)].copy()
    if proxy.empty:
        return val_df.copy()
    proxy["trade_date"] = pd.to_datetime(proxy["trade_date"])
    adj = (
        proxy["adj_factor"].astype(float)
        if "adj_factor" in proxy.columns
        else pd.Series(1.0, index=proxy.index)
    )
    proxy["adj_close"] = proxy["close"].astype(float) * adj
    proxy = (
        proxy[["trade_date", "adj_close"]]
        .dropna()
        .loc[lambda d: d["adj_close"] > 0.0]
        .sort_values("trade_date")
        .drop_duplicates("trade_date", keep="last")
    )

    snaps = val_df[["trade_date", "pe_ttm"]].copy()
    snaps["trade_date"] = pd.to_datetime(snaps["trade_date"])
    snaps["pe_ttm"] = pd.to_numeric(snaps["pe_ttm"], errors="coerce")
    snaps = (
        snaps.dropna()
        .sort_values("trade_date")
        .drop_duplicates("trade_date", keep="last")
        .rename(columns={"trade_date": "snap_date", "pe_ttm": "snap_pe"})
    )

    snaps_with_px = pd.merge_asof(
        snaps,
        proxy.rename(columns={"trade_date": "snap_date", "adj_close": "snap_adj_close"}),
        on="snap_date",
        direction="backward",
    ).dropna()
    if snaps_with_px.empty:
        return val_df.copy()

    daily = pd.merge_asof(
        proxy,
        snaps_with_px,
        left_on="trade_date",
        right_on="snap_date",
        direction="backward",
    ).dropna()
    if daily.empty:
        return val_df.copy()

    daily["pe_ttm"] = (daily["snap_pe"] * (daily["adj_close"] / daily["snap_adj_close"])).clip(
        3.5, 145.0
    )
    daily["index_code"] = index_code
    daily["known_at"] = pd.to_datetime(daily["trade_date"].dt.strftime("%Y-%m-%d 18:00:00+08:00"))
    return daily[["trade_date", "index_code", "pe_ttm", "known_at"]].reset_index(drop=True)


def _write_parquet_atomic(df: pd.DataFrame, target: Path) -> None:
    if df.empty:
        raise RuntimeError(f"Refusing to write empty DataFrame to {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.tmp.{os.getpid()}")
    try:
        df.to_parquet(tmp_path, index=False)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _rebuild_bundle_manifest(output_dir: Path, manifest_path: Path) -> Path:
    preserved: dict[str, Any] = {}
    if manifest_path.exists():
        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
        if isinstance(raw, dict):
            for key in _MANIFEST_METADATA_KEYS:
                if key in raw and raw[key] is not None:
                    preserved[key] = raw[key]
    tmp_manifest = manifest_path.with_name(f".{manifest_path.name}.tmp.{os.getpid()}")
    try:
        write_bundle_manifest(output_dir, output=tmp_manifest, **preserved)
        os.replace(tmp_manifest, manifest_path)
    except Exception:
        if tmp_manifest.exists():
            tmp_manifest.unlink(missing_ok=True)
        raise
    return manifest_path


def refresh_bundle_manifest(bundle_dir: Path) -> Path:
    """Backward-compatible helper to refresh bundle_manifest.yaml in-place."""
    return _rebuild_bundle_manifest(bundle_dir, bundle_dir / "bundle_manifest.yaml")


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch Tier-2 macro Parquet datasets via AkShare.")
    parser.add_argument(
        "--output-dir", type=Path, required=True, help="Target PIT bundle directory."
    )
    parser.add_argument(
        "--start-date",
        type=str,
        default="20150101",
        help="Start date (YYYYMMDD or YYYY-MM-DD).",
    )
    parser.add_argument(
        "--proxy-code",
        type=str,
        default="510300.SH",
        help="Proxy ETF code used to causally expand monthly PE-TTM to daily sessions.",
    )
    parser.add_argument(
        "--no-expand-daily",
        action="store_true",
        help="Keep raw monthly PE-TTM snapshots without causal daily expansion.",
    )
    parser.add_argument(
        "--rebuild-manifest",
        "--refresh-manifest",
        dest="rebuild_manifest",
        action="store_true",
        help="Explicitly rebuild bundle_manifest.yaml after writing into a manifested bundle.",
    )
    parser.add_argument(
        "--skip-fx",
        action="store_true",
        help="Skip fetching macro_fx_usdcny.parquet.",
    )
    parser.add_argument(
        "--fx-source",
        type=str,
        default="auto",
        choices=("auto", "akshare", "fred"),
        help=(
            "USD/CNY data source: auto (AkShare SAFE primary + FRED DEXCHUS failover), "
            "akshare, or fred."
        ),
    )
    parser.add_argument(
        "--fx-only",
        action="store_true",
        help=(
            "Only fetch macro_fx_usdcny (skips AkShare bond yield & index valuation so "
            "FRED DEXCHUS failover works in minimal GHA environments without akshare)."
        ),
    )
    parser.add_argument(
        "--refresh-manifest-only",
        action="store_true",
        help="Only refresh bundle_manifest.yaml for existing tables without fetching AkShare.",
    )
    parser.add_argument(
        "--engine",
        choices=["auto", "qdata", "legacy"],
        default="auto",
        help="macro sync engine (default: auto -> qdata when installed, else legacy)",
    )
    args = parser.parse_args()

    manifest_path = args.output_dir / "bundle_manifest.yaml"
    if args.refresh_manifest_only:
        rebuilt = _rebuild_bundle_manifest(args.output_dir, manifest_path)
        print(f"Rebuilt manifest at {rebuilt}")
        return

    start_yyyymmdd, _ = _parse_start_date(args.start_date)
    if manifest_path.exists() and not args.rebuild_manifest:
        raise RuntimeError(
            f"Refusing to write into manifested bundle {args.output_dir}: "
            "modifying tables in place would invalidate bundle_manifest.yaml. "
            "Pass --rebuild-manifest to rebuild the manifest cleanly after writing."
        )

    mode = (args.engine or os.environ.get("ETF_ADMISSION_DATA_ENGINE", "auto")).strip().lower()
    use_qdata = mode == "qdata"
    if mode == "auto":
        try:
            import qdata.export.etf_bundle  # noqa: F401

            use_qdata = True
        except ImportError:
            use_qdata = False
    if use_qdata:
        from qdata.export.etf_bundle import sync_macro_datasets_to_bundle

        written = sync_macro_datasets_to_bundle(
            args.output_dir,
            start_date=start_yyyymmdd,
            fx_only=args.fx_only,
            skip_fx=args.skip_fx,
            fx_source=args.fx_source,
            expand_daily=not args.no_expand_daily,
            proxy_code=args.proxy_code,
            refresh_manifest=False,
            refresh_manifest_only=False,
        )
        required_tables = (
            ["macro_fx_usdcny"]
            if args.fx_only
            else (
                ["macro_bond_yield", "index_valuation"]
                + ([] if args.skip_fx else ["macro_fx_usdcny"])
            )
        )
        missing = [t for t in required_tables if written.get(t, 0) <= 0]
        if missing:
            raise RuntimeError(
                f"qdata macro sync returned empty/missing required tables: {missing}"
            )
        for tbl, count in written.items():
            print(f"Saved {count} rows to {args.output_dir / (tbl + '.parquet')} (via qdata)")
        if args.rebuild_manifest:
            rebuilt = _rebuild_bundle_manifest(args.output_dir, manifest_path)
            print(f"Rebuilt manifest at {rebuilt}")
        return

    if args.fx_only:
        fx_df = fetch_macro_fx_usdcny(start_date=start_yyyymmdd, source=args.fx_source)
        if fx_df.empty:
            raise RuntimeError("fetch_macro_fx_usdcny returned an empty DataFrame")
        args.output_dir.mkdir(parents=True, exist_ok=True)
        fx_path = args.output_dir / "macro_fx_usdcny.parquet"
        _write_parquet_atomic(fx_df, fx_path)
        print(f"Saved {len(fx_df)} rows to {fx_path}")
        if args.rebuild_manifest:
            rebuilt = _rebuild_bundle_manifest(args.output_dir, manifest_path)
            print(f"Rebuilt manifest at {rebuilt}")
        return

    # Fetch and validate both datasets in memory before writing either file so
    # network/validation failures cannot leave a half-updated bundle directory.
    bond_df = fetch_macro_bond_yield(start_date=start_yyyymmdd)
    if bond_df.empty:
        raise RuntimeError("fetch_macro_bond_yield returned an empty DataFrame")
    val_df = fetch_index_valuation(start_date=start_yyyymmdd)
    if val_df.empty:
        raise RuntimeError("fetch_index_valuation returned an empty DataFrame")
    fx_df = None
    if not args.skip_fx:
        fx_df = fetch_macro_fx_usdcny(start_date=start_yyyymmdd, source=args.fx_source)
        if fx_df.empty:
            raise RuntimeError("fetch_macro_fx_usdcny returned an empty DataFrame")
    etf_daily_path = args.output_dir / "etf_market_daily.parquet"
    if not args.no_expand_daily and etf_daily_path.exists():
        etf_daily = pd.read_parquet(etf_daily_path)
        val_df = expand_monthly_valuation_to_daily(val_df, etf_daily, proxy_code=args.proxy_code)

    args.output_dir.mkdir(parents=True, exist_ok=True)
    bond_path = args.output_dir / "macro_bond_yield.parquet"
    val_path = args.output_dir / "index_valuation.parquet"
    _write_parquet_atomic(bond_df, bond_path)
    print(f"Saved {len(bond_df)} rows to {bond_path}")
    _write_parquet_atomic(val_df, val_path)
    print(f"Saved {len(val_df)} rows to {val_path}")
    if fx_df is not None:
        fx_path = args.output_dir / "macro_fx_usdcny.parquet"
        _write_parquet_atomic(fx_df, fx_path)
        print(f"Saved {len(fx_df)} rows to {fx_path}")

    if args.rebuild_manifest:
        rebuilt = _rebuild_bundle_manifest(args.output_dir, manifest_path)
        print(f"Rebuilt manifest at {rebuilt}")


if __name__ == "__main__":
    main()
