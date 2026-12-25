"""Multi-strategy portfolio allocator, hard risk capping, and net execution (F-06)."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from ..accounting import TargetWeightAccount
from ..execution import execute_rebalance
from ..execution.contracts import ExecutionResult
from ..models import ExecutionScenario
from .enhancements import (
    apply_vol_target_bond_overlay,
    compute_meta_strategy_weights,
    compute_offensive_sleeve_crash_vol_scale,
)

SCHEMA_VERSION = "portfolio_policy/1.0"
SUPPORTED_ALLOCATION_MODES = frozenset(
    {"static_weight", "static_weights", "fixed_weight", "hrp", "inv_vol"}
)


def _coerce_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or pd.isna(value):
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "y"}


def _is_equity_instrument(row: object) -> bool:
    is_eq = getattr(row, "is_equity", None)
    if is_eq is not None and pd.notna(is_eq):
        return _coerce_bool(is_eq)
    asset_class = getattr(row, "asset_class", None)
    if asset_class is not None and pd.notna(asset_class) and str(asset_class).strip():
        return str(asset_class).strip().lower() in {
            "equity",
            "stock",
            "domestic_equity",
            "cross_border_equity",
        }
    product_type = getattr(row, "product_type", None)
    if product_type is not None and pd.notna(product_type) and str(product_type).strip():
        pt = str(product_type).strip().lower()
        if pt in {"domestic_equity", "equity", "stock", "cross_border_equity"}:
            return True
        if pt in {"bond", "money", "cash", "commodity", "reit"}:
            return False
    sleeve = getattr(row, "sleeve", None)
    if sleeve is not None and pd.notna(sleeve) and str(sleeve).strip():
        sl = str(sleeve).strip().lower()
        if sl in {
            "broad_style",
            "sector_theme",
            "equity",
            "stock",
            "dividend",
            "growth",
            "value",
            "style",
        }:
            return True
    return False


def _is_cross_border_instrument(row: object) -> bool:
    cb = getattr(row, "cross_border", None)
    if cb is not None and pd.notna(cb):
        return _coerce_bool(cb)
    product_type = getattr(row, "product_type", None)
    if product_type is not None and pd.notna(product_type):
        if str(product_type).strip().lower() == "cross_border":
            return True
    sleeve = getattr(row, "sleeve", None)
    if sleeve is not None and pd.notna(sleeve):
        if str(sleeve).strip().lower() == "cross_border":
            return True
    return False


def _is_defensive_parking_instrument(row: object) -> bool:
    """Return True for safe-haven bond/money-market parking ETFs."""
    ce = getattr(row, "cash_equivalent", None)
    if ce is not None and pd.notna(ce) and _coerce_bool(ce):
        return True
    product_type = getattr(row, "product_type", None)
    if product_type is not None and pd.notna(product_type):
        if str(product_type).strip().lower() in {"bond", "money", "cash"}:
            return True
    sector = getattr(row, "sector", None)
    if sector is not None and pd.notna(sector):
        if str(sector).strip().lower() in {"government_bond", "money_market"}:
            return True
    return False


@dataclass(frozen=True)
class StrategyWeightSpec:
    strategy_id: str
    version: str
    weight: float

    def __post_init__(self) -> None:
        if not math.isfinite(self.weight) or self.weight < 0 or self.weight > 1.0 + 1e-12:
            raise ValueError(f"strategy weight out of [0, 1]: {self.weight}")


@dataclass(frozen=True)
class PortfolioRiskLimits:
    max_gross_exposure: float = 1.0
    max_single_instrument_weight: float = 1.0
    max_sector_weight: float = 1.0
    max_clone_group_weight: float = 1.0
    min_cash_buffer: float = 0.0
    max_sleeve_weight: float = 1.0
    max_equity_weight: float = 1.0
    max_cross_border_weight: float = 1.0
    exempt_defensive_from_concentration_caps: bool = False

    def __post_init__(self) -> None:
        for name, val in (
            ("max_gross_exposure", self.max_gross_exposure),
            ("max_single_instrument_weight", self.max_single_instrument_weight),
            ("max_sector_weight", self.max_sector_weight),
            ("max_clone_group_weight", self.max_clone_group_weight),
            ("min_cash_buffer", self.min_cash_buffer),
            ("max_sleeve_weight", self.max_sleeve_weight),
            ("max_equity_weight", self.max_equity_weight),
            ("max_cross_border_weight", self.max_cross_border_weight),
        ):
            if not math.isfinite(val) or val < 0 or val > 1.0 + 1e-12:
                raise ValueError(f"{name} must be in [0, 1]: {val}")


@dataclass(frozen=True)
class PortfolioPolicy:
    schema_version: str
    portfolio_id: str
    allocation_mode: str
    strategy_weights: tuple[StrategyWeightSpec, ...]
    risk_limits: PortfolioRiskLimits
    breach_policy: str = "cap_and_park_cash"
    meta_weighting: Mapping[str, object] = field(default_factory=dict)
    vol_target_overlay: Mapping[str, object] = field(default_factory=dict)
    offensive_sleeve_crash_vol_cap: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(f"unsupported portfolio policy schema: {self.schema_version}")
        if self.allocation_mode not in SUPPORTED_ALLOCATION_MODES:
            raise ValueError(f"unsupported allocation_mode: {self.allocation_mode}")
        if self.breach_policy not in {"cap_and_park_cash", "reject"}:
            raise ValueError(f"unsupported breach_policy: {self.breach_policy}")
        if not self.strategy_weights:
            raise ValueError("portfolio policy requires at least one strategy weight")
        if sum(item.weight for item in self.strategy_weights) > 1.0 + 1e-12:
            raise ValueError("sum of strategy_weights exceeds 1.0")


@dataclass(frozen=True)
class RiskBreachRecord:
    rule_id: str
    scope: str
    observed_weight: float
    limit_weight: float
    action: str


@dataclass(frozen=True)
class PortfolioAggregationResult:
    portfolio_id: str
    status: str
    raw_weights: Mapping[str, float]
    target_weights: Mapping[str, float]
    cash_weight: float
    attribution_by_code: Mapping[str, Mapping[str, float]]
    breaches: tuple[RiskBreachRecord, ...] = field(default_factory=tuple)
    post_cap_attribution_by_code: Mapping[str, Mapping[str, float]] = field(default_factory=dict)


def load_portfolio_policy(path: str | Path) -> PortfolioPolicy:
    policy_path = Path(path).expanduser().resolve()
    raw = yaml.safe_load(policy_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError("portfolio policy must be a mapping")
    weights = tuple(
        StrategyWeightSpec(
            strategy_id=str(item["strategy_id"]),
            version=str(item["version"]),
            weight=float(item["weight"]),
        )
        for item in (raw.get("strategy_weights") or [])
    )
    limits_raw = raw.get("risk_limits") or raw.get("limits") or {}
    limits = PortfolioRiskLimits(
        max_gross_exposure=float(
            limits_raw.get("max_gross_exposure", limits_raw.get("max_total_exposure", 1.0))
        ),
        max_single_instrument_weight=float(
            limits_raw.get(
                "max_single_instrument_weight",
                limits_raw.get("max_single_etf_weight", 1.0),
            )
        ),
        max_sector_weight=float(limits_raw.get("max_sector_weight", 1.0)),
        max_clone_group_weight=float(limits_raw.get("max_clone_group_weight", 1.0)),
        min_cash_buffer=float(limits_raw.get("min_cash_buffer", 0.0)),
        max_sleeve_weight=float(limits_raw.get("max_sleeve_weight", 1.0)),
        max_equity_weight=float(limits_raw.get("max_equity_weight", 1.0)),
        max_cross_border_weight=float(limits_raw.get("max_cross_border_weight", 1.0)),
        exempt_defensive_from_concentration_caps=_coerce_bool(
            limits_raw.get("exempt_defensive_from_concentration_caps", False)
        ),
    )
    raw_meta = raw.get("meta_weighting")
    meta_weighting: dict[str, object] = (
        {str(k): v for k, v in raw_meta.items()} if isinstance(raw_meta, Mapping) else {}
    )
    raw_overlay = raw.get("vol_target_overlay")
    vol_target_overlay: dict[str, object] = (
        {str(k): v for k, v in raw_overlay.items()} if isinstance(raw_overlay, Mapping) else {}
    )
    raw_crash_cap = raw.get("offensive_sleeve_crash_vol_cap")
    offensive_sleeve_crash_vol_cap: dict[str, object] = (
        {str(k): v for k, v in raw_crash_cap.items()} if isinstance(raw_crash_cap, Mapping) else {}
    )
    return PortfolioPolicy(
        schema_version=str(raw.get("schema_version", "")),
        portfolio_id=str(raw.get("portfolio_id", "")),
        allocation_mode=str(raw.get("allocation_mode", "static_weight")),
        strategy_weights=weights,
        risk_limits=limits,
        breach_policy=str(raw.get("breach_policy", "cap_and_park_cash")),
        meta_weighting=meta_weighting,
        vol_target_overlay=vol_target_overlay,
        offensive_sleeve_crash_vol_cap=offensive_sleeve_crash_vol_cap,
    )


class PortfolioAllocator:
    """Three-stage multi-strategy portfolio aggregator and net-order executor."""

    def __init__(self, policy: PortfolioPolicy) -> None:
        self.policy = policy

    def _resolve_strategy_weights(
        self,
        strategy_returns_pit: pd.DataFrame | None,
    ) -> dict[tuple[str, str], float]:
        static_weights = {
            (spec.strategy_id, spec.version): spec.weight for spec in self.policy.strategy_weights
        }
        if (
            self.policy.allocation_mode not in {"hrp", "inv_vol"}
            or strategy_returns_pit is None
            or strategy_returns_pit.empty
        ):
            return static_weights

        # Match columns to (strategy_id, version), "strategy_id/version", or unique strategy_id.
        id_counts: dict[str, int] = {}
        for spec in self.policy.strategy_weights:
            id_counts[spec.strategy_id] = id_counts.get(spec.strategy_id, 0) + 1

        col_lookup: dict[tuple[str, str], object] = {}
        available_cols = set(strategy_returns_pit.columns)
        for spec in self.policy.strategy_weights:
            key = (spec.strategy_id, spec.version)
            label = f"{spec.strategy_id}/{spec.version}"
            if key in available_cols:
                col_lookup[key] = key
            elif label in available_cols:
                col_lookup[key] = label
            elif id_counts.get(spec.strategy_id, 0) == 1 and spec.strategy_id in available_cols:
                col_lookup[key] = spec.strategy_id

        if len(col_lookup) != len(self.policy.strategy_weights):
            return static_weights

        meta_cfg = self.policy.meta_weighting or {}
        raw_lookback = meta_cfg.get("lookback", 60)
        lookback = max(2, int(raw_lookback)) if isinstance(raw_lookback, (int, float, str)) else 60
        raw_min_hist = meta_cfg.get("min_history", 5)
        min_history = (
            max(2, int(raw_min_hist)) if isinstance(raw_min_hist, (int, float, str)) else 5
        )
        raw_min_w = meta_cfg.get("min_weight", 0.0)
        min_weight = float(raw_min_w) if isinstance(raw_min_w, (int, float, str)) else 0.0
        raw_max_w = meta_cfg.get("max_weight", 1.0)
        max_weight = float(raw_max_w) if isinstance(raw_max_w, (int, float, str)) else 1.0

        ordered_keys = [(spec.strategy_id, spec.version) for spec in self.policy.strategy_weights]
        matched = pd.DataFrame(
            {
                key: pd.to_numeric(strategy_returns_pit[col_lookup[key]], errors="coerce")
                for key in ordered_keys
            },
            index=strategy_returns_pit.index,
        )
        for key in ordered_keys:
            col_vals = matched[key].to_numpy(dtype=float)
            if int(np.isfinite(col_vals).sum()) < min_history:
                return static_weights

        computed = compute_meta_strategy_weights(
            matched,
            method=self.policy.allocation_mode,
            lookback=lookback,
            min_weight=min_weight,
            max_weight=max_weight,
        )
        if computed.empty:
            return static_weights

        total_budget = sum(static_weights.values())
        if total_budget <= 0.0:
            return static_weights

        resolved: dict[tuple[str, str], float] = {}
        comp_sum = 0.0
        for key in ordered_keys:
            val = float(computed.get(key, 0.0))
            if not math.isfinite(val) or val < 0.0:
                return static_weights
            resolved[key] = val
            comp_sum += val
        if comp_sum <= 1e-12:
            return static_weights
        if comp_sum <= 1.0 + 1e-12:
            return {key: val * total_budget for key, val in resolved.items()}
        return {key: (val / comp_sum) * total_budget for key, val in resolved.items()}

    def _apply_offensive_crash_vol_cap(
        self,
        effective_weights: dict[tuple[str, str], float],
        strategy_returns_pit: pd.DataFrame | None,
    ) -> dict[tuple[str, str], float]:
        cfg = self.policy.offensive_sleeve_crash_vol_cap or {}
        if (
            not _coerce_bool(cfg.get("enabled", False))
            or strategy_returns_pit is None
            or strategy_returns_pit.empty
        ):
            return effective_weights

        raw_exempt = cfg.get("exempt_strategy_ids") or ()
        exempt_ids = (
            {str(x).strip() for x in raw_exempt}
            if isinstance(raw_exempt, (list, tuple, set, frozenset))
            else {str(raw_exempt).strip()}
        )
        off_keys = [
            key
            for key, w in effective_weights.items()
            if key[0] not in exempt_ids and float(w) > 0.0
        ]
        if not off_keys:
            return effective_weights

        id_counts: dict[str, int] = {}
        for spec in self.policy.strategy_weights:
            id_counts[spec.strategy_id] = id_counts.get(spec.strategy_id, 0) + 1

        available_cols = set(strategy_returns_pit.columns)
        col_lookup: dict[tuple[str, str], object] = {}
        for key in off_keys:
            label = f"{key[0]}/{key[1]}"
            if key in available_cols:
                col_lookup[key] = key
            elif label in available_cols:
                col_lookup[key] = label
            elif id_counts.get(key[0], 0) == 1 and key[0] in available_cols:
                col_lookup[key] = key[0]

        if len(col_lookup) != len(off_keys):
            return effective_weights

        off_weight_sum = sum(float(effective_weights[k]) for k in off_keys)
        if off_weight_sum <= 1e-12:
            return effective_weights

        matched = pd.DataFrame(
            {
                k: pd.to_numeric(strategy_returns_pit[col_lookup[k]], errors="coerce")
                for k in off_keys
            },
            index=strategy_returns_pit.index,
        ).dropna(how="any")
        if matched.empty:
            return effective_weights

        norm_w = pd.Series(
            {k: float(effective_weights[k]) / off_weight_sum for k in off_keys},
            dtype=float,
        )
        off_ret = matched.mul(norm_w, axis=1).sum(axis=1)

        def _f(name: str, default: float) -> float:
            val = cfg.get(name, default)
            if isinstance(val, bool) or not isinstance(val, (int, float, str)):
                return default
            try:
                parsed = float(val)
            except ValueError:
                return default
            return parsed if math.isfinite(parsed) else default

        def _i(name: str, default: int) -> int:
            val = cfg.get(name, default)
            if isinstance(val, bool) or not isinstance(val, (int, float, str)):
                return default
            try:
                parsed = float(val)
            except ValueError:
                return default
            return int(parsed) if math.isfinite(parsed) else default

        scale = compute_offensive_sleeve_crash_vol_scale(
            off_ret,
            target_vol=_f("target_vol", 0.09),
            vol_lookback=_i("vol_lookback", 30),
            ma_lookback=_i("ma_lookback", 30),
            short_return_lookback=_i("short_return_lookback", 10),
            min_scale=_f("min_scale", 0.20),
            min_history=_i("min_history", 15),
        )
        if not math.isfinite(scale) or scale >= 1.0 - 1e-12:
            return effective_weights

        off_key_set = set(off_keys)
        return {
            key: (float(w) * scale if key in off_key_set else float(w))
            for key, w in effective_weights.items()
        }

    def aggregate(
        self,
        strategy_targets: Mapping[tuple[str, str], Mapping[str, float]],
        instrument_master: pd.DataFrame | None = None,
        *,
        strategy_returns_pit: pd.DataFrame | None = None,
        realized_ann_vol: float | None = None,
        as_of_date: date | pd.Timestamp | str | None = None,
    ) -> PortfolioAggregationResult:
        # Stage 1: weighted synthesis and attribution
        effective_strategy_weights = self._resolve_strategy_weights(strategy_returns_pit)
        effective_strategy_weights = self._apply_offensive_crash_vol_cap(
            effective_strategy_weights,
            strategy_returns_pit,
        )
        raw_weights: dict[str, float] = {}
        attribution: dict[str, dict[str, float]] = {}
        for spec in self.policy.strategy_weights:
            key = (spec.strategy_id, spec.version)
            eff_weight = effective_strategy_weights[key]
            sub_targets = strategy_targets.get(key) or {}
            label = f"{spec.strategy_id}/{spec.version}"
            sub_total = 0.0
            for code, weight in sub_targets.items():
                w = float(weight)
                if not math.isfinite(w) or w < 0:
                    raise ValueError(
                        f"invalid non-finite or negative target weight for {label}/{code}: {weight}"
                    )
                sub_total += w
                if w == 0.0:
                    continue
                contrib = eff_weight * w
                raw_weights[code] = raw_weights.get(code, 0.0) + contrib
                attribution.setdefault(code, {})[label] = (
                    attribution.setdefault(code, {}).get(label, 0.0) + contrib
                )
            if sub_total > 1.0 + 1e-12:
                raise ValueError(
                    f"sub-strategy {label} target weight sum exceeds 1.0: {sub_total:.6f}"
                )

        # Stage 1b: optional vol-target bond overlay (applied BEFORE Stage-2 hard risk limits)
        overlay_cfg = self.policy.vol_target_overlay or {}
        if (
            _coerce_bool(overlay_cfg.get("enabled", False))
            and realized_ann_vol is not None
            and raw_weights
        ):
            raw_tv = overlay_cfg.get("target_vol", 0.10)
            target_vol = float(raw_tv) if isinstance(raw_tv, (int, float, str)) else 0.10
            raw_vf = overlay_cfg.get("vol_floor", 0.05)
            vol_floor = float(raw_vf) if isinstance(raw_vf, (int, float, str)) else 0.05
            raw_ms = overlay_cfg.get("max_scale", 1.0)
            max_scale = float(raw_ms) if isinstance(raw_ms, (int, float, str)) else 1.0
            raw_def = overlay_cfg.get("defensive_code", "511010.SH")
            defensive_code = (
                str(raw_def).strip() if raw_def is not None and str(raw_def).strip() else None
            )
            if (
                defensive_code is not None
                and instrument_master is not None
                and not instrument_master.empty
                and "security_code" in instrument_master.columns
            ):
                def_rows = instrument_master.loc[
                    instrument_master["security_code"].astype(str).str.strip().eq(defensive_code)
                ]
                if def_rows.empty:
                    defensive_code = None
                else:
                    delist_cols = [
                        c for c in ("delisting_date", "delist_date") if c in def_rows.columns
                    ]
                    if delist_cols:
                        as_of_ts = (
                            pd.Timestamp(as_of_date).normalize() if as_of_date is not None else None
                        )
                        is_active = pd.Series(True, index=def_rows.index, dtype=bool)
                        for dcol in delist_cols:
                            delist_ts = pd.to_datetime(
                                def_rows[dcol], errors="coerce"
                            ).dt.normalize()
                            if as_of_ts is not None:
                                is_active = is_active & (delist_ts.isna() | delist_ts.gt(as_of_ts))
                            else:
                                is_active = is_active & delist_ts.isna()
                        if not is_active.any():
                            defensive_code = None
            raw_msw = overlay_cfg.get(
                "max_single_weight",
                self.policy.risk_limits.max_single_instrument_weight,
            )
            max_single_weight = (
                float(raw_msw)
                if isinstance(raw_msw, (int, float, str))
                else self.policy.risk_limits.max_single_instrument_weight
            )
            pre_overlay_weights = dict(raw_weights)
            adjusted_weights, _ = apply_vol_target_bond_overlay(
                raw_weights,
                realized_ann_vol,
                target_vol=target_vol,
                vol_floor=vol_floor,
                max_scale=max_scale,
                defensive_code=defensive_code,
                max_single_weight=max_single_weight,
            )
            new_attribution: dict[str, dict[str, float]] = {}
            for code, adj_w in adjusted_weights.items():
                prev_w = pre_overlay_weights.get(code, 0.0)
                if prev_w > 1e-12 and code in attribution:
                    is_def_boost = (
                        defensive_code is not None and code == defensive_code and adj_w > prev_w
                    )
                    scale_ratio = min(adj_w, prev_w) / prev_w if is_def_boost else adj_w / prev_w
                    code_attr = {lbl: c * scale_ratio for lbl, c in attribution[code].items()}
                    added = adj_w - sum(code_attr.values())
                    if added > 1e-12:
                        code_attr["__vol_target_overlay__"] = added
                    new_attribution[code] = code_attr
                else:
                    new_attribution[code] = {"__vol_target_overlay__": adj_w}
            raw_weights = adjusted_weights
            attribution = new_attribution

        # Build metadata lookups for clone_group_id, sector, sleeve, equity, cross_border
        clone_map: dict[str, str] = {}
        sector_map: dict[str, str] = {}
        sleeve_map: dict[str, str] = {}
        equity_map: dict[str, bool] = {}
        cross_border_map: dict[str, bool] = {}
        defensive_map: dict[str, bool] = {}
        if (
            instrument_master is not None
            and not instrument_master.empty
            and "security_code" in instrument_master.columns
        ):
            for row in instrument_master.itertuples():
                code = str(row.security_code)
                clone = getattr(row, "clone_group_id", None)
                if pd.notna(clone) and str(clone).strip():
                    clone_map[code] = str(clone).strip()
                sleeve = getattr(row, "sleeve", None)
                if sleeve is not None and pd.notna(sleeve) and str(sleeve).strip():
                    sleeve_map[code] = str(sleeve).strip()
                sector = getattr(row, "sector", None)
                if pd.isna(sector) if sector is not None else True:
                    sector = sleeve
                if sector is not None and pd.notna(sector) and str(sector).strip():
                    sector_map[code] = str(sector).strip()
                equity_map[code] = _is_equity_instrument(row)
                cross_border_map[code] = _is_cross_border_instrument(row)
                defensive_map[code] = _is_defensive_parking_instrument(row)

        # Stage 2: hard risk controls
        weights = dict(raw_weights)
        breaches: list[RiskBreachRecord] = []
        limits = self.policy.risk_limits
        action = "CAPPED" if self.policy.breach_policy == "cap_and_park_cash" else "REJECTED"

        exempt_def = bool(limits.exempt_defensive_from_concentration_caps)

        # 2a. Single instrument cap
        for code in sorted(weights):
            if exempt_def and defensive_map.get(code, False):
                continue
            if weights[code] > limits.max_single_instrument_weight + 1e-12:
                breaches.append(
                    RiskBreachRecord(
                        rule_id="MAX_SINGLE_INSTRUMENT_WEIGHT",
                        scope=code,
                        observed_weight=weights[code],
                        limit_weight=limits.max_single_instrument_weight,
                        action=action,
                    )
                )
                if self.policy.breach_policy == "cap_and_park_cash":
                    weights[code] = limits.max_single_instrument_weight

        # 2b. Clone group cap
        clone_groups: dict[str, list[str]] = {}
        for code in sorted(weights):
            if exempt_def and defensive_map.get(code, False):
                continue
            group = clone_map.get(code, code)
            clone_groups.setdefault(group, []).append(code)
        for group, members in clone_groups.items():
            group_total = sum(weights[c] for c in members)
            if group_total > limits.max_clone_group_weight + 1e-12:
                breaches.append(
                    RiskBreachRecord(
                        rule_id="MAX_CLONE_GROUP_WEIGHT",
                        scope=group,
                        observed_weight=group_total,
                        limit_weight=limits.max_clone_group_weight,
                        action=action,
                    )
                )
                if self.policy.breach_policy == "cap_and_park_cash" and group_total > 0:
                    scale = limits.max_clone_group_weight / group_total
                    for c in members:
                        weights[c] *= scale

        # 2c. Sector cap
        sectors: dict[str, list[str]] = {}
        for code in sorted(weights):
            if exempt_def and defensive_map.get(code, False):
                continue
            sec = sector_map.get(code)
            if sec:
                sectors.setdefault(sec, []).append(code)
        for sec, members in sectors.items():
            sec_total = sum(weights[c] for c in members)
            if sec_total > limits.max_sector_weight + 1e-12:
                breaches.append(
                    RiskBreachRecord(
                        rule_id="MAX_SECTOR_WEIGHT",
                        scope=sec,
                        observed_weight=sec_total,
                        limit_weight=limits.max_sector_weight,
                        action=action,
                    )
                )
                if self.policy.breach_policy == "cap_and_park_cash" and sec_total > 0:
                    scale = limits.max_sector_weight / sec_total
                    for c in members:
                        weights[c] *= scale

        # 2d. Sleeve cap
        sleeves: dict[str, list[str]] = {}
        for code in sorted(weights):
            sl = sleeve_map.get(code)
            if sl:
                sleeves.setdefault(sl, []).append(code)
        for sl, members in sleeves.items():
            sl_total = sum(weights[c] for c in members)
            if sl_total > limits.max_sleeve_weight + 1e-12:
                breaches.append(
                    RiskBreachRecord(
                        rule_id="MAX_SLEEVE_WEIGHT",
                        scope=sl,
                        observed_weight=sl_total,
                        limit_weight=limits.max_sleeve_weight,
                        action=action,
                    )
                )
                if self.policy.breach_policy == "cap_and_park_cash" and sl_total > 0:
                    scale = limits.max_sleeve_weight / sl_total
                    for c in members:
                        weights[c] *= scale

        # 2e. Equity exposure cap
        equity_members = [c for c in sorted(weights) if equity_map.get(c, False)]
        if equity_members:
            eq_total = sum(weights[c] for c in equity_members)
            if eq_total > limits.max_equity_weight + 1e-12:
                breaches.append(
                    RiskBreachRecord(
                        rule_id="MAX_EQUITY_WEIGHT",
                        scope="equity",
                        observed_weight=eq_total,
                        limit_weight=limits.max_equity_weight,
                        action=action,
                    )
                )
                if self.policy.breach_policy == "cap_and_park_cash" and eq_total > 0:
                    scale = limits.max_equity_weight / eq_total
                    for c in equity_members:
                        weights[c] *= scale

        # 2f. Cross-border exposure cap
        cb_members = [c for c in sorted(weights) if cross_border_map.get(c, False)]
        if cb_members:
            cb_total = sum(weights[c] for c in cb_members)
            if cb_total > limits.max_cross_border_weight + 1e-12:
                breaches.append(
                    RiskBreachRecord(
                        rule_id="MAX_CROSS_BORDER_WEIGHT",
                        scope="cross_border",
                        observed_weight=cb_total,
                        limit_weight=limits.max_cross_border_weight,
                        action=action,
                    )
                )
                if self.policy.breach_policy == "cap_and_park_cash" and cb_total > 0:
                    scale = limits.max_cross_border_weight / cb_total
                    for c in cb_members:
                        weights[c] *= scale

        # 2g. Gross exposure & minimum cash buffer
        effective_max_gross = min(limits.max_gross_exposure, 1.0 - limits.min_cash_buffer)
        gross_total = sum(weights.values())
        if gross_total > effective_max_gross + 1e-12:
            breaches.append(
                RiskBreachRecord(
                    rule_id="MAX_GROSS_OR_CASH_BUFFER",
                    scope="portfolio",
                    observed_weight=gross_total,
                    limit_weight=effective_max_gross,
                    action=action,
                )
            )
            if self.policy.breach_policy == "cap_and_park_cash" and gross_total > 0:
                scale = effective_max_gross / gross_total
                for c in weights:
                    weights[c] *= scale

        if breaches and self.policy.breach_policy == "reject":
            return PortfolioAggregationResult(
                portfolio_id=self.policy.portfolio_id,
                status="REJECTED",
                raw_weights=raw_weights,
                target_weights={},
                cash_weight=1.0,
                attribution_by_code=attribution,
                breaches=tuple(breaches),
            )

        cleaned = {code: w for code, w in weights.items() if w > 1e-12}
        post_cap_attribution: dict[str, dict[str, float]] = {}
        for code, target_w in cleaned.items():
            raw_w = raw_weights.get(code, 0.0)
            ratio = (target_w / raw_w) if raw_w > 1e-12 else 0.0
            post_cap_attribution[code] = {
                label: contrib * ratio for label, contrib in attribution.get(code, {}).items()
            }
        cash_weight = max(0.0, 1.0 - sum(cleaned.values()))
        return PortfolioAggregationResult(
            portfolio_id=self.policy.portfolio_id,
            status="CAPPED" if breaches else "READY",
            raw_weights=raw_weights,
            target_weights=cleaned,
            cash_weight=cash_weight,
            attribution_by_code=attribution,
            breaches=tuple(breaches),
            post_cap_attribution_by_code=post_cap_attribution,
        )

    def execute_net_rebalance(
        self,
        *,
        account: TargetWeightAccount,
        run_id: str,
        intent_id: str,
        trade_date: pd.Timestamp,
        current_prices: Mapping[str, float],
        execution_bars: pd.DataFrame,
        aggregation: PortfolioAggregationResult,
        scenario: ExecutionScenario,
        instrument_master: pd.DataFrame,
    ) -> ExecutionResult:
        """Stage 3: execute net portfolio target weights through unified simulator."""
        if aggregation.status == "REJECTED":
            raise ValueError(
                f"refusing to execute rejected portfolio aggregation: {aggregation.breaches}"
            )
        nav = float(account.cash or 0.0) + sum(
            sh * account.effective_price(code, current_prices)
            for code, sh in account.holdings.items()
        )
        result = execute_rebalance(
            run_id=run_id,
            strategy_id=self.policy.portfolio_id,
            strategy_version="portfolio_v1",
            intent_id=intent_id,
            trade_date=trade_date,
            current_prices=current_prices,
            execution_bars=execution_bars,
            target_weights=aggregation.target_weights,
            current_holdings=account.holdings,
            cash=float(account.cash or 0.0),
            scenario=scenario,
            nav=nav,
            instrument_master=instrument_master,
            locked_shares=account.locked_shares,
        )
        account.apply_execution(
            result.records,
            result.cash_after,
            result.holdings_after,
            instrument_master=instrument_master,
        )
        return result
