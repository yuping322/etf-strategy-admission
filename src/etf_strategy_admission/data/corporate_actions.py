"""Authoritative L0 corporate action derivation and adj_factor reconstruction."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable

import pandas as pd

from ..core.parsing import normalize_trade_date

logger = logging.getLogger(__name__)

CORPORATE_ACTION_COLUMNS = [
    "ex_date",
    "security_code",
    "action_type",
    "cash_per_share",
    "split_ratio",
    "source",
    "known_at",
]


def anchor_adj_factor(
    prev_frame: pd.DataFrame | None,
    new_frame: pd.DataFrame,
    *,
    strict: bool = False,
) -> pd.DataFrame:
    """Align new_frame adj_factor onto prev_frame scale via earliest overlap date."""
    if (
        prev_frame is None
        or prev_frame.empty
        or new_frame.empty
        or "adj_factor" not in prev_frame.columns
        or "adj_factor" not in new_frame.columns
        or "trade_date" not in prev_frame.columns
        or "trade_date" not in new_frame.columns
    ):
        return new_frame
    prev_dates = normalize_trade_date(prev_frame["trade_date"])
    new_dates = normalize_trade_date(new_frame["trade_date"])
    prev_map = dict(
        zip(
            prev_dates,
            pd.to_numeric(prev_frame["adj_factor"], errors="coerce"),
            strict=False,
        )
    )
    new_map = dict(
        zip(
            new_dates,
            pd.to_numeric(new_frame["adj_factor"], errors="coerce"),
            strict=False,
        )
    )
    common = sorted(
        d
        for d in set(prev_map).intersection(new_map)
        if pd.notna(d)
        and pd.notna(prev_map[d])
        and pd.notna(new_map[d])
        and math.isfinite(float(prev_map[d]))
        and math.isfinite(float(new_map[d]))
        and float(prev_map[d]) > 0
        and float(new_map[d]) > 0
    )
    if not common:
        if strict:
            raise ValueError(
                "anchor_adj_factor_no_overlap: no overlapping positive adj_factor dates between "
                f"prev_frame ({prev_dates.min()}..{prev_dates.max()}) and "
                f"new_frame ({new_dates.min()}..{new_dates.max()})"
            )
        logger.warning(
            "anchor_adj_factor: no overlapping positive adj_factor dates between prev_frame "
            "(%s..%s) and new_frame (%s..%s); returning unanchored adj_factor",
            prev_dates.min(),
            prev_dates.max(),
            new_dates.min(),
            new_dates.max(),
        )
        return new_frame
    anchor_date = common[0]
    scale = float(prev_map[anchor_date]) / float(new_map[anchor_date])
    if not math.isfinite(scale) or scale <= 0:
        if strict:
            raise ValueError(
                f"anchor_adj_factor_invalid_scale: non-finite or non-positive scale {scale}"
            )
        return new_frame
    if abs(scale - 1.0) <= 1e-12:
        return new_frame
    aligned = new_frame.copy()
    aligned["adj_factor"] = (pd.to_numeric(aligned["adj_factor"], errors="coerce") * scale).round(
        10
    )
    return aligned


def derive_corporate_actions_from_adj_factor(
    market_frame: pd.DataFrame,
    *,
    tol: float = 1e-4,
) -> pd.DataFrame:
    """Derive deterministic corporate_actions rows from step changes in adj_factor.

    On an ex-date t where ``ratio = adj_factor[t] / adj_factor[t-1]`` deviates from 1.0:
    - Large discrete jumps (ratio >= 1.5 or ratio <= 0.67, or near-integer/tenth split ratio
      above 1.2) are classified as ``split`` / ``reverse_split``.
    - Moderate positive jumps are classified as ``cash_dividend`` with
      ``cash_per_share = prev_close_raw * (1 - 1 / ratio)``.
    """
    columns = ["ex_date", "security_code", "action_type", "cash_per_share", "split_ratio"]
    if market_frame.empty or "adj_factor" not in market_frame.columns:
        return pd.DataFrame(columns=columns)
    ordered = market_frame.copy()
    ordered["trade_date"] = normalize_trade_date(ordered["trade_date"])
    ordered = ordered.sort_values(["security_code", "trade_date"]).reset_index(drop=True)
    rows: list[dict[str, object]] = []
    for code, grp in ordered.groupby("security_code", sort=True):
        factors = pd.to_numeric(grp["adj_factor"], errors="coerce").to_list()
        closes = pd.to_numeric(grp["close"], errors="coerce").to_list()
        dates = grp["trade_date"].to_list()
        for idx in range(1, len(dates)):
            prev_f = factors[idx - 1]
            curr_f = factors[idx]
            prev_c = closes[idx - 1]
            if not math.isfinite(prev_f) or not math.isfinite(curr_f) or prev_f <= 0 or curr_f <= 0:
                continue
            ratio = curr_f / prev_f
            if abs(ratio - 1.0) <= tol:
                continue
            ex_date = normalize_trade_date(dates[idx])
            if ratio <= 0.67:
                rows.append(
                    {
                        "ex_date": ex_date,
                        "security_code": str(code),
                        "action_type": "reverse_split",
                        "cash_per_share": 0.0,
                        "split_ratio": round(ratio, 6),
                    }
                )
            elif ratio >= 1.5 or (ratio > 1.2 and abs(ratio - round(ratio, 1)) < 0.02):
                rows.append(
                    {
                        "ex_date": ex_date,
                        "security_code": str(code),
                        "action_type": "split",
                        "cash_per_share": 0.0,
                        "split_ratio": round(ratio, 6),
                    }
                )
            elif (ratio - 1.0) >= max(tol, 0.001) and math.isfinite(prev_c) and prev_c > 0:
                cash_per_share = prev_c * (1.0 - 1.0 / ratio)
                if cash_per_share >= 0.001:
                    rows.append(
                        {
                            "ex_date": ex_date,
                            "security_code": str(code),
                            "action_type": "cash_dividend",
                            "cash_per_share": round(cash_per_share, 6),
                            "split_ratio": 1.0,
                        }
                    )
    if not rows:
        return pd.DataFrame(columns=columns)
    return pd.DataFrame(rows, columns=columns)


def synthesize_missing_corporate_actions_from_adj_factor(
    prices: pd.DataFrame | None,
    existing_ca: pd.DataFrame | None,
    *,
    price_basis: str | None = None,
) -> pd.DataFrame | None:
    """Synthesize missing split/dividend corporate actions from adj_factor jumps.

    Only runs when ``price_basis`` is ``None`` (direct callers) or ``raw_with_adj_factor``
    (never on ``qfq_legacy``), and only fills (security_code, ex_date) pairs absent from
    existing_ca so explicit corporate_actions.parquet entries are never double-counted.
    """
    if price_basis is not None and str(price_basis).strip().lower() != "raw_with_adj_factor":
        return existing_ca
    if prices is None or prices.empty or "adj_factor" not in prices.columns:
        return existing_ca
    if not {"security_code", "trade_date", "close"}.issubset(prices.columns):
        return existing_ca
    existing_keys: set[tuple[str, pd.Timestamp]] = set()
    existing_split_keys: set[tuple[str, pd.Timestamp]] = set()
    if existing_ca is not None and not existing_ca.empty and "ex_date" in existing_ca.columns:
        code_col = "security_code" if "security_code" in existing_ca.columns else "code"
        if code_col in existing_ca.columns:
            ex_norm = normalize_trade_date(existing_ca["ex_date"])
            action_series = (
                existing_ca["action_type"].astype(str).str.strip().str.lower()
                if "action_type" in existing_ca.columns
                else pd.Series([""] * len(existing_ca), index=existing_ca.index)
            )
            split_series = (
                pd.to_numeric(existing_ca["split_ratio"], errors="coerce").fillna(1.0)
                if "split_ratio" in existing_ca.columns
                else pd.Series([1.0] * len(existing_ca), index=existing_ca.index)
            )
            for c, d, act, sr in zip(
                existing_ca[code_col].astype(str).str.strip(),
                ex_norm,
                action_series,
                split_series,
                strict=False,
            ):
                if pd.notna(d):
                    key = (c, pd.Timestamp(d))
                    existing_keys.add(key)
                    if act in {"split", "reverse_split"} or (
                        math.isfinite(float(sr)) and abs(float(sr) - 1.0) > 1e-6
                    ):
                        existing_split_keys.add(key)

    work = prices[["security_code", "trade_date", "close", "adj_factor"]].copy()
    work["trade_date"] = normalize_trade_date(work["trade_date"])
    work["close"] = pd.to_numeric(work["close"], errors="coerce")
    work["adj_factor"] = pd.to_numeric(work["adj_factor"], errors="coerce")
    work = work.dropna(subset=["security_code", "trade_date", "close", "adj_factor"])
    work = work.sort_values(["security_code", "trade_date"]).drop_duplicates(
        subset=["security_code", "trade_date"], keep="last"
    )
    work["prev_adj"] = work.groupby("security_code")["adj_factor"].shift(1)
    work["prev_close"] = work.groupby("security_code")["close"].shift(1)
    work["ratio"] = work["adj_factor"] / work["prev_adj"]
    has_existing_ca = existing_ca is not None and not existing_ca.empty
    jumps = work[
        work["prev_adj"].gt(0)
        & work["prev_close"].gt(0)
        & work["ratio"].notna()
        & (
            (work["ratio"].ge(1.25) | work["ratio"].le(0.80))
            if has_existing_ca
            else (work["ratio"].ge(1.25) | work["ratio"].le(0.80) | work["ratio"].ge(1.015))
        )
    ]
    if jumps.empty:
        return existing_ca

    synth_rows: list[dict[str, object]] = []
    for row in jumps.itertuples(index=False):
        code = str(row.security_code).strip()
        ex_dt = pd.Timestamp(row.trade_date)
        ratio = float(row.ratio)
        prev_close = float(row.prev_close)
        if ratio >= 1.25 or ratio <= 0.80:
            if (code, ex_dt) in existing_split_keys:
                continue
            synth_rows.append(
                {
                    "ex_date": ex_dt,
                    "security_code": code,
                    "action_type": "split" if ratio > 1.0 else "reverse_split",
                    "cash_per_share": 0.0,
                    "split_ratio": ratio,
                }
            )
        elif not has_existing_ca and ratio >= 1.015:
            if (code, ex_dt) in existing_keys:
                continue
            div_ps = prev_close * (1.0 - 1.0 / ratio)
            if div_ps > 0.0:
                synth_rows.append(
                    {
                        "ex_date": ex_dt,
                        "security_code": code,
                        "action_type": "cash_dividend",
                        "cash_per_share": div_ps,
                        "split_ratio": 1.0,
                    }
                )

    if not synth_rows:
        return existing_ca
    synth_df = pd.DataFrame(synth_rows)
    if existing_ca is None or existing_ca.empty:
        return synth_df
    return pd.concat([existing_ca, synth_df], ignore_index=True)


_synthesize_missing_corporate_actions_from_adj_factor = (
    synthesize_missing_corporate_actions_from_adj_factor
)


def resolve_price_basis(
    provider: object | None = None,
    *,
    explicit_price_basis: str | None = None,
) -> str:
    """Resolve canonical price_basis across direct, subprocess, and backtest paths.

    Explicit ``explicit_price_basis`` takes precedence so isolated child processes
    (where ``provider`` is not picklable and passed as ``None``) never silently
    fall back to ``qfq_legacy``.
    """
    if explicit_price_basis is not None and str(explicit_price_basis).strip():
        return str(explicit_price_basis).strip().lower()
    if provider is not None:
        raw = getattr(provider, "price_basis", None)
        if raw is not None and str(raw).strip():
            return str(raw).strip().lower()
    return "qfq_legacy"


def resolve_effective_corporate_actions(
    prices: pd.DataFrame | None,
    existing_ca: pd.DataFrame | None,
    *,
    price_basis: str | None = None,
    provider: object | None = None,
) -> pd.DataFrame | None:
    """Single source of truth for corporate-action resolution across all execution paths.

    - ``raw_with_adj_factor``: combines explicit ``existing_ca`` with any missing
      major splits/dividends synthesized from ``adj_factor`` jumps.
    - Non-raw bases (e.g. ``qfq_legacy``): never synthesizes from ``adj_factor`` and
      suppresses corporate actions to prevent double-counting when prices are already
      forward-adjusted.
    """
    basis = resolve_price_basis(provider, explicit_price_basis=price_basis)
    if basis != "raw_with_adj_factor":
        return None
    return synthesize_missing_corporate_actions_from_adj_factor(
        prices,
        existing_ca,
        price_basis=basis,
    )


def compute_multiplicative_adj_factor(
    market_frame: pd.DataFrame,
    corporate_actions: pd.DataFrame | None,
) -> pd.DataFrame:
    """Recompute exact piecewise-constant multiplicative adj_factor from corporate_actions.

    Avoids the daily return compression caused by additive hfq feeds
    (where ``hfq = split * raw + cum_div`` makes ``hfq / raw`` oscillate daily).
    """
    if market_frame.empty:
        return market_frame.copy()
    out = market_frame.copy()
    out["trade_date"] = normalize_trade_date(out["trade_date"])
    code_col = "security_code" if "security_code" in out.columns else "code"
    out = out.sort_values([code_col, "trade_date"]).reset_index(drop=True)

    ca_by_code: dict[str, list[tuple[pd.Timestamp, str, float, float]]] = {}
    if corporate_actions is not None and not corporate_actions.empty:
        ca = corporate_actions.copy()
        ca["ex_date"] = normalize_trade_date(ca["ex_date"])
        ca_code_col = "security_code" if "security_code" in ca.columns else "code"
        if ca_code_col in ca.columns:
            for r in ca.itertuples(index=False):
                ex_dt = getattr(r, "ex_date", pd.NaT)
                if pd.isna(ex_dt):
                    continue
                norm_code = str(getattr(r, ca_code_col)).strip().upper()
                if not norm_code:
                    continue
                ca_by_code.setdefault(norm_code, []).append(
                    (
                        normalize_trade_date(ex_dt),
                        str(getattr(r, "action_type", "")).strip().lower(),
                        float(getattr(r, "cash_per_share", 0.0) or 0.0),
                        float(getattr(r, "split_ratio", 1.0) or 1.0),
                    )
                )
            for events in ca_by_code.values():
                events.sort(key=lambda item: item[0])

    new_factors = [1.0] * len(out)
    for code, grp in out.groupby(code_col, sort=False):
        norm_code = str(code).strip().upper()
        code_events = ca_by_code.get(norm_code, [])
        idxs = grp.index.to_list()
        dates = grp["trade_date"].to_list()
        closes = pd.to_numeric(grp["close"], errors="coerce").to_list()
        factor = 1.0
        for pos, row_idx in enumerate(idxs):
            if pos == 0:
                matched_events = [ev for ev in code_events if ev[0] == dates[0]]
                for _, atype, _cash_ps, split_ratio in matched_events:
                    if (
                        atype in {"split", "reverse_split"}
                        and math.isfinite(split_ratio)
                        and split_ratio > 0
                    ):
                        factor *= split_ratio
            else:
                prev_date = dates[pos - 1]
                curr_date = dates[pos]
                prev_c = closes[pos - 1]
                matched_events = [ev for ev in code_events if prev_date < ev[0] <= curr_date]
                for _, atype, cash_ps, split_ratio in matched_events:
                    if (
                        atype in {"split", "reverse_split"}
                        and math.isfinite(split_ratio)
                        and split_ratio > 0
                    ):
                        factor *= split_ratio
                    elif (
                        atype == "cash_dividend"
                        and math.isfinite(cash_ps)
                        and math.isfinite(prev_c)
                        and 0.0 < cash_ps < prev_c
                    ):
                        factor *= prev_c / (prev_c - cash_ps)
            new_factors[row_idx] = round(factor, 10)
    out["adj_factor"] = new_factors
    return out


def resolve_corporate_actions_per_symbol(
    target_codes: list[str] | tuple[str, ...],
    market_frame: pd.DataFrame,
    *,
    start: str,
    end: str,
    start_by_code: dict[str, str] | None = None,
    fetcher: Callable[[str, str, str], pd.DataFrame] | None = None,
    known_at: str | None = None,
) -> tuple[pd.DataFrame, dict[str, str]]:
    """Fetch corporate actions per symbol with independent per-symbol fallback on failure.

    Each security is fetched independently so a failure on one symbol never drops
    or corrupts other symbols, and only the failed symbol falls back to
    ``derive_corporate_actions_from_adj_factor`` for its own market rows.
    """
    capture_ts = known_at or pd.Timestamp.now(tz="Asia/Shanghai").isoformat()
    frames: list[pd.DataFrame] = []
    errors: dict[str, str] = {}
    ordered_codes = sorted(
        {str(code).strip().upper() for code in target_codes if str(code).strip()}
    )
    has_code_col = not market_frame.empty and "security_code" in market_frame.columns

    for code in ordered_codes:
        code_start = (start_by_code or {}).get(code, start)
        if fetcher is None:
            if has_code_col:
                sub = market_frame.loc[
                    market_frame["security_code"].astype(str).str.strip().str.upper().eq(code)
                ]
                derived = derive_corporate_actions_from_adj_factor(sub)
                if not derived.empty:
                    derived = derived.copy()
                    derived["source"] = "derived_from_adj_factor"
                    derived["known_at"] = capture_ts
                    frames.append(derived[CORPORATE_ACTION_COLUMNS])
            continue
        try:
            part = fetcher(code, code_start, end)
            if part is not None and not part.empty:
                normalized = part.copy()
                if "source" not in normalized.columns:
                    normalized["source"] = "eastmoney_corporate_actions"
                if "known_at" not in normalized.columns:
                    normalized["known_at"] = capture_ts
                frames.append(normalized[CORPORATE_ACTION_COLUMNS])
        except Exception as exc:
            errors[code] = f"{type(exc).__name__}: {exc}"[:500]
            if has_code_col:
                sub = market_frame.loc[
                    market_frame["security_code"].astype(str).str.strip().str.upper().eq(code)
                ]
                derived = derive_corporate_actions_from_adj_factor(sub)
                if not derived.empty:
                    derived = derived.copy()
                    derived["source"] = "derived_from_adj_factor"
                    derived["known_at"] = capture_ts
                    frames.append(derived[CORPORATE_ACTION_COLUMNS])

    if not frames:
        return pd.DataFrame(columns=CORPORATE_ACTION_COLUMNS), errors
    combined = pd.concat(frames, ignore_index=True)
    combined["ex_date"] = normalize_trade_date(combined["ex_date"])
    combined = (
        combined.drop_duplicates(subset=["ex_date", "security_code", "action_type"], keep="last")
        .sort_values(["ex_date", "security_code", "action_type"])
        .reset_index(drop=True)
    )
    return combined, errors


def align_corporate_actions_ex_dates(
    corporate_actions_frame: pd.DataFrame,
    market_frame: pd.DataFrame,
    *,
    max_forward_trading_days: int = 5,
    split_rel_tol: float = 0.05,
    dividend_min_jump: float = 0.001,
) -> pd.DataFrame:
    """Align record/conversion dates (e.g. Eastmoney 拆分折算日 or MMF dividend record date)
    to the exact exchange trading day when raw prices and adj_factor jump.

    China ETF split announcements report the conversion record date (T), while the
    exchange re-prices shares on the next active trading day (T+1, after any split
    suspension). Applying shares *= split_ratio on T while valuing at pre-split close
    creates a 1-day phantom NAV spike; aligning ex_date to the observed adj_factor jump
    eliminates that mismatch while preserving authoritative cash/ratio values.
    """
    if (
        corporate_actions_frame.empty
        or market_frame.empty
        or "adj_factor" not in market_frame.columns
        or not {"ex_date", "security_code", "action_type"}.issubset(corporate_actions_frame.columns)
    ):
        return corporate_actions_frame

    ordered_mkt = market_frame.copy()
    ordered_mkt["trade_date"] = normalize_trade_date(ordered_mkt["trade_date"])
    ordered_mkt = ordered_mkt.sort_values(["security_code", "trade_date"]).reset_index(drop=True)

    code_jumps: dict[str, list[tuple[pd.Timestamp, float]]] = {}
    for code, grp in ordered_mkt.groupby("security_code", sort=False):
        dates = grp["trade_date"].to_list()
        factors = pd.to_numeric(grp["adj_factor"], errors="coerce").to_list()
        ratios: list[tuple[pd.Timestamp, float]] = []
        for idx in range(1, len(dates)):
            prev_f = factors[idx - 1]
            curr_f = factors[idx]
            if math.isfinite(prev_f) and math.isfinite(curr_f) and prev_f > 0 and curr_f > 0:
                ratios.append((normalize_trade_date(dates[idx]), curr_f / prev_f))
        code_jumps[str(code).strip().upper()] = ratios

    aligned = corporate_actions_frame.copy()
    aligned["ex_date"] = normalize_trade_date(aligned["ex_date"])

    def _matches(action_type: str, split_ratio: float, jump_ratio: float) -> bool:
        if action_type in {"split", "reverse_split"}:
            return abs(jump_ratio - split_ratio) / max(split_ratio, 1e-6) <= split_rel_tol
        if action_type == "cash_dividend":
            return jump_ratio >= 1.0 + dividend_min_jump
        return False

    new_dates: list[pd.Timestamp] = []
    for row in aligned.itertuples(index=False):
        ex_dt = normalize_trade_date(getattr(row, "ex_date"))
        code = str(getattr(row, "security_code")).strip().upper()
        action_type = str(getattr(row, "action_type"))
        split_ratio = float(getattr(row, "split_ratio", 1.0) or 1.0)
        series = code_jumps.get(code, [])
        if not series:
            new_dates.append(ex_dt)
            continue
        exact_match = any(d == ex_dt and _matches(action_type, split_ratio, r) for d, r in series)
        if exact_match:
            new_dates.append(ex_dt)
            continue
        after = [(d, r) for d, r in series if d > ex_dt][:max_forward_trading_days]
        matched_dt = next(
            (d for d, r in after if _matches(action_type, split_ratio, r)),
            ex_dt,
        )
        new_dates.append(matched_dt)

    aligned["ex_date"] = new_dates
    return (
        aligned.drop_duplicates(subset=["ex_date", "security_code", "action_type"], keep="last")
        .sort_values(["ex_date", "security_code", "action_type"])
        .reset_index(drop=True)
    )


def check_unexplained_adj_factor_jumps(
    market_frame: pd.DataFrame,
    corporate_actions_frame: pd.DataFrame | None,
    *,
    tol: float = 1e-4,
) -> list[str]:
    """Return warning strings whenever adj_factor jumps without a matching corporate_actions row."""
    if market_frame.empty or "adj_factor" not in market_frame.columns:
        return []
    known_events: set[tuple[str, str]] = set()
    if (
        corporate_actions_frame is not None
        and not corporate_actions_frame.empty
        and {"security_code", "ex_date"}.issubset(corporate_actions_frame.columns)
    ):
        for row in corporate_actions_frame.itertuples(index=False):
            ex_dt = pd.Timestamp(getattr(row, "ex_date")).date().isoformat()
            known_events.add((str(getattr(row, "security_code")).strip().upper(), ex_dt))

    ordered = market_frame.copy()
    ordered["trade_date"] = normalize_trade_date(ordered["trade_date"])
    ordered = ordered.sort_values(["security_code", "trade_date"]).reset_index(drop=True)
    warnings: list[str] = []
    for code, grp in ordered.groupby("security_code", sort=True):
        code_norm = str(code).strip().upper()
        factors = pd.to_numeric(grp["adj_factor"], errors="coerce").to_list()
        dates = grp["trade_date"].to_list()
        for idx in range(1, len(dates)):
            prev_f = factors[idx - 1]
            curr_f = factors[idx]
            if not math.isfinite(prev_f) or not math.isfinite(curr_f) or prev_f <= 0 or curr_f <= 0:
                continue
            ratio = curr_f / prev_f
            if abs(ratio - 1.0) <= tol:
                continue
            ex_str = pd.Timestamp(dates[idx]).date().isoformat()
            if (code_norm, ex_str) not in known_events:
                warnings.append(
                    f"corporate_action_unexplained_adj_jump:{code_norm}@{ex_str}:ratio={ratio:.6f}"
                )
    return warnings


def reconstruct_clean_adj_factor_from_qfq(
    raw_frame: pd.DataFrame,
    qfq_frame: pd.DataFrame,
    *,
    split_down_threshold: float = -0.35,
    split_up_threshold: float = 0.70,
    max_qfq_ret_for_split: float = 0.22,
    min_div_rmb: float = 0.004,
) -> pd.DataFrame:
    """Reconstruct exact multiplicative ``adj_factor`` from raw + additive-QFQ closes.

    Many public Chinese market feeds (including Tencent ``qfq``) adjust dividends
    additively (``qfq[t] = raw[t] / future_splits[t] - future_divs[t]``). Taking
    naive ``qfq / raw`` ratios drifts severely over 10+ year histories for high-yield
    ETFs. This helper isolates true splits first, removes future splits from ``raw``
    to recover a piecewise-constant dividend step function ``raw_s - qfq``, and
    converts each real split and ex-dividend jump into an exact multiplicative factor.
    """
    if raw_frame.empty or "close" not in raw_frame.columns:
        out = raw_frame.copy()
        out["adj_factor"] = pd.Series(1.0, index=out.index, dtype="float64")
        return out
    raw_part = raw_frame.copy()
    raw_part["trade_date"] = normalize_trade_date(raw_part["trade_date"])
    raw_part = (
        raw_part.sort_values("trade_date")
        .drop_duplicates("trade_date", keep="last")
        .reset_index(drop=True)
    )
    if qfq_frame is None or qfq_frame.empty:
        raw_part["adj_factor"] = 1.0
        return raw_part
    qfq_part = qfq_frame[["trade_date", "close"]].copy()
    qfq_part["trade_date"] = normalize_trade_date(qfq_part["trade_date"])
    qfq_part = qfq_part.drop_duplicates("trade_date", keep="last").rename(
        columns={"close": "_qfq_close"}
    )
    merged = raw_part.merge(qfq_part, on="trade_date", how="left")
    c = pd.to_numeric(merged["close"], errors="coerce").to_numpy(dtype=float)
    q = pd.to_numeric(merged["_qfq_close"], errors="coerce").to_numpy(dtype=float)
    n = len(merged)

    splits: dict[int, float] = {}
    for i in range(1, n):
        if not (math.isfinite(c[i - 1]) and math.isfinite(c[i]) and c[i - 1] > 0 and c[i] > 0):
            continue
        rr = c[i] / c[i - 1] - 1.0
        has_q = math.isfinite(q[i - 1]) and math.isfinite(q[i]) and q[i - 1] > 0 and q[i] > 0
        qr = (q[i] / q[i - 1] - 1.0) if has_q else 0.0
        if (rr < split_down_threshold or rr > split_up_threshold) and (
            not has_q or abs(qr) < max_qfq_ret_for_split
        ):
            exact_mult = (c[i - 1] / c[i]) * (1.0 + qr) if has_q else (c[i - 1] / c[i])
            if exact_mult > 1.5 and abs(exact_mult - round(exact_mult)) < 0.12:
                mult = float(round(exact_mult))
            elif exact_mult < 0.65 and abs(1.0 / exact_mult - round(1.0 / exact_mult)) < 0.12:
                mult = 1.0 / float(round(1.0 / exact_mult))
            else:
                mult = float(exact_mult)
            splits[i] = mult

    fut_split = [1.0] * n
    running = 1.0
    for i in range(n - 1, -1, -1):
        fut_split[i] = running
        if i in splits:
            running *= splits[i]
    raw_s = [c[i] / fut_split[i] if fut_split[i] > 0 else c[i] for i in range(n)]

    divs: dict[int, tuple[float, float]] = {}
    for i in range(1, n):
        if i in splits:
            continue
        if not (math.isfinite(q[i - 1]) and math.isfinite(q[i]) and math.isfinite(raw_s[i - 1])):
            continue
        dv = (raw_s[i - 1] - q[i - 1]) - (raw_s[i] - q[i])
        if min_div_rmb < dv < 0.25 * raw_s[i - 1]:
            divs[i] = (float(dv), float(raw_s[i - 1]))

    adj = [1.0] * n
    for i in range(1, n):
        cur = adj[i - 1]
        if i in splits:
            cur *= splits[i]
        if i in divs:
            dv, rprev = divs[i]
            if rprev > dv > 0:
                cur *= rprev / (rprev - dv)
        adj[i] = round(cur, 10)

    out = merged.drop(columns=["_qfq_close"])
    out["adj_factor"] = adj
    return out


def validate_adjusted_return_bounds(
    market_frame: pd.DataFrame,
    *,
    max_abs_daily_ret: float = 0.22,
) -> list[str]:
    """Check that adjusted close daily returns ``close * adj_factor`` stay within bounds.

    Returns human-readable anomaly descriptions for any bar whose absolute daily
    adjusted return exceeds ``max_abs_daily_ret`` (default 22%, above ChiNext/STAR 20% limit).
    """
    if market_frame.empty or "close" not in market_frame.columns:
        return []
    frame = market_frame.copy()
    frame["trade_date"] = normalize_trade_date(frame["trade_date"])
    if "adj_factor" not in frame.columns:
        frame["adj_factor"] = 1.0
    if "security_code" not in frame.columns:
        frame["security_code"] = "_single"
    frame = frame.sort_values(["security_code", "trade_date"]).reset_index(drop=True)
    anomalies: list[str] = []
    for code, grp in frame.groupby("security_code", sort=True):
        adj_c = pd.to_numeric(grp["close"], errors="coerce") * pd.to_numeric(
            grp["adj_factor"], errors="coerce"
        )
        rets = adj_c.pct_change(fill_method=None)
        dates = grp["trade_date"].to_list()
        for dt, r in zip(dates, rets.to_list(), strict=False):
            if r is not None and math.isfinite(r) and abs(r) > max_abs_daily_ret:
                anomalies.append(
                    f"adjusted_return_bound_breach:{code}:{pd.Timestamp(dt).date()}:{r:+.4f}"
                )
    return anomalies


__all__ = [
    "CORPORATE_ACTION_COLUMNS",
    "_synthesize_missing_corporate_actions_from_adj_factor",
    "align_corporate_actions_ex_dates",
    "anchor_adj_factor",
    "check_unexplained_adj_factor_jumps",
    "compute_multiplicative_adj_factor",
    "derive_corporate_actions_from_adj_factor",
    "reconstruct_clean_adj_factor_from_qfq",
    "resolve_corporate_actions_per_symbol",
    "resolve_effective_corporate_actions",
    "resolve_price_basis",
    "synthesize_missing_corporate_actions_from_adj_factor",
    "validate_adjusted_return_bounds",
]
