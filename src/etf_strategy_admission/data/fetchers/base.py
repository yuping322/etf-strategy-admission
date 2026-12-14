"""Base protocols, universe symbol resolution, and continuity checks (F-03)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import pandas as pd
import yaml


class MarketDataFetcher(Protocol):
    source_id: str

    def fetch_daily(
        self,
        security_code: str,
        start: str,
        end: str,
        *,
        include_ohlc: bool = False,
    ) -> pd.DataFrame: ...


@dataclass(frozen=True)
class FetchResult:
    security_code: str
    frame: pd.DataFrame
    source_id: str
    retries: int = 0
    failover_used: bool = False
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class UniverseSymbolPlan:
    universe_names: tuple[str, ...]
    tradable_codes: tuple[str, ...]
    signal_only_codes: tuple[str, ...]
    all_codes: tuple[str, ...]
    registry_digest: str


def to_tencent_symbol(security_code: str) -> str:
    code, _, suffix = security_code.strip().upper().partition(".")
    if suffix in {"SH", "XSHG"}:
        return f"sh{code}"
    if suffix in {"SZ", "XSHE"}:
        return f"sz{code}"
    raise ValueError(f"unsupported exchange suffix for security_code: {security_code}")


def to_eastmoney_secid(security_code: str) -> str:
    code, _, suffix = security_code.strip().upper().partition(".")
    if suffix in {"SH", "XSHG"}:
        return f"1.{code}"
    if suffix in {"SZ", "XSHE"}:
        return f"0.{code}"
    raise ValueError(f"unsupported exchange suffix for security_code: {security_code}")


def resolve_universe_symbols(
    universe_config_path: str | Path,
    universe_names: list[str] | tuple[str, ...] | None = None,
) -> UniverseSymbolPlan:
    path = Path(universe_config_path).expanduser().resolve()
    raw_bytes = path.read_bytes()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    raw = yaml.safe_load(raw_bytes.decode("utf-8")) or {}
    if not isinstance(raw, dict) or raw.get("schema_version") != "universe_registry/1.0":
        raise ValueError(f"unsupported universe registry schema in {path}")
    universes = raw.get("universes")
    if not isinstance(universes, dict) or not universes:
        raise ValueError(f"universe registry has no universes in {path}")

    if not universe_names or list(universe_names) == ["all"]:
        selected = sorted(universes.keys())
    else:
        missing = [name for name in universe_names if name not in universes]
        if missing:
            raise ValueError(f"unknown universe names in {path}: {missing}")
        selected = list(dict.fromkeys(universe_names))

    tradable: list[str] = []
    signal_only: list[str] = []
    for name in selected:
        entry = universes[name] or {}
        for code in entry.get("tradable_codes") or []:
            if str(code) not in tradable:
                tradable.append(str(code))
        for code in entry.get("signal_only_codes") or []:
            if str(code) not in signal_only:
                signal_only.append(str(code))

    all_codes = list(dict.fromkeys([*tradable, *signal_only]))
    return UniverseSymbolPlan(
        universe_names=tuple(selected),
        tradable_codes=tuple(tradable),
        signal_only_codes=tuple(signal_only),
        all_codes=tuple(all_codes),
        registry_digest=digest,
    )


def validate_price_continuity(
    prev_close: float | None,
    frame: pd.DataFrame,
    *,
    max_jump_pct: float = 0.25,
) -> list[str]:
    """Check fetched daily close series for abnormal single-day jumps."""
    if frame.empty or "close" not in frame.columns:
        return []
    ordered = frame.sort_values("trade_date") if "trade_date" in frame.columns else frame
    closes = pd.to_numeric(ordered["close"], errors="coerce").dropna().tolist()
    if not closes:
        return []
    warnings: list[str] = []
    anchor = prev_close
    for idx, close_val in enumerate(closes):
        if anchor is not None and anchor > 0:
            jump = abs(close_val / anchor - 1.0)
            if jump > max_jump_pct:
                warnings.append(
                    f"price_jump_exceeds_{int(max_jump_pct * 100)}pct:"
                    f"row={idx}:prev={anchor:.6f}:curr={close_val:.6f}:jump={jump:.4f}"
                )
        anchor = close_val
    return warnings
