"""L2 multi-strategy portfolio backtest package."""

from __future__ import annotations

from .alignment import (
    AlignedMarketData,
    _load_optional_dataset,
    _safe_dataset,
    align_market_data,
    build_point_in_time_frames,
    compute_decision_timestamps,
)
from .execution import (
    _effective_open_prices,
    effective_open_prices,
    extract_day_prices,
    settle_account_day,
)
from .pipeline import run_portfolio_backtest
from .summary import (
    _atomic_write_text,
    _sha256_file,
    atomic_write_parquet,
    atomic_write_text,
    sha256_file,
    write_backtest_artifacts,
)
from .weights import (
    SubStrategyState,
    _target_df_to_weights,
    aggregate_day_weights,
    build_strategy_returns_pit,
    compute_realized_ann_vol,
    evaluate_sub_strategy_signal,
    resolve_sub_strategies,
    target_df_to_weights,
)

__all__ = [
    "AlignedMarketData",
    "SubStrategyState",
    "_atomic_write_text",
    "_effective_open_prices",
    "_load_optional_dataset",
    "_safe_dataset",
    "_sha256_file",
    "_target_df_to_weights",
    "aggregate_day_weights",
    "align_market_data",
    "atomic_write_parquet",
    "atomic_write_text",
    "build_point_in_time_frames",
    "build_strategy_returns_pit",
    "compute_decision_timestamps",
    "compute_realized_ann_vol",
    "effective_open_prices",
    "evaluate_sub_strategy_signal",
    "extract_day_prices",
    "resolve_sub_strategies",
    "run_portfolio_backtest",
    "settle_account_day",
    "sha256_file",
    "target_df_to_weights",
    "write_backtest_artifacts",
]
