"""Multi-strategy portfolio allocator, hard risk capping, and net execution (F-06)."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd
import yaml

from ..accounting import TargetWeightAccount
from ..execution import execute_rebalance
from ..execution.contracts import ExecutionResult
from ..models import ExecutionScenario

SCHEMA_VERSION = "portfolio_policy/1.0"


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

    def __post_init__(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(f"unsupported portfolio policy schema: {self.schema_version}")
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
    )
    return PortfolioPolicy(
        schema_version=str(raw.get("schema_version", "")),
        portfolio_id=str(raw.get("portfolio_id", "")),
        allocation_mode=str(raw.get("allocation_mode", "static_weight")),
        strategy_weights=weights,
        risk_limits=limits,
        breach_policy=str(raw.get("breach_policy", "cap_and_park_cash")),
    )


class PortfolioAllocator:
    """Three-stage multi-strategy portfolio aggregator and net-order executor."""

    def __init__(self, policy: PortfolioPolicy) -> None:
        self.policy = policy

    def aggregate(
        self,
        strategy_targets: Mapping[tuple[str, str], Mapping[str, float]],
        instrument_master: pd.DataFrame | None = None,
    ) -> PortfolioAggregationResult:
        # Stage 1: weighted synthesis and attribution
        raw_weights: dict[str, float] = {}
        attribution: dict[str, dict[str, float]] = {}
        for spec in self.policy.strategy_weights:
            key = (spec.strategy_id, spec.version)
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
                contrib = spec.weight * w
                raw_weights[code] = raw_weights.get(code, 0.0) + contrib
                attribution.setdefault(code, {})[label] = (
                    attribution.setdefault(code, {}).get(label, 0.0) + contrib
                )
            if sub_total > 1.0 + 1e-12:
                raise ValueError(
                    f"sub-strategy {label} target weight sum exceeds 1.0: {sub_total:.6f}"
                )

        # Build metadata lookups for clone_group_id, sector, sleeve, equity, cross_border
        clone_map: dict[str, str] = {}
        sector_map: dict[str, str] = {}
        sleeve_map: dict[str, str] = {}
        equity_map: dict[str, bool] = {}
        cross_border_map: dict[str, bool] = {}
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

        # Stage 2: hard risk controls
        weights = dict(raw_weights)
        breaches: list[RiskBreachRecord] = []
        limits = self.policy.risk_limits
        action = "CAPPED" if self.policy.breach_policy == "cap_and_park_cash" else "REJECTED"

        # 2a. Single instrument cap
        for code in sorted(weights):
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
