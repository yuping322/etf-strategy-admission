"""Backward-compatible facade re-exporting L2 research portfolio backtest API."""

from __future__ import annotations

from ..research.backtest import (
    _atomic_write_text,
    _effective_open_prices,
    _load_optional_dataset,
    _safe_dataset,
    _sha256_file,
    _target_df_to_weights,
    run_portfolio_backtest,
)

__all__ = [
    "_atomic_write_text",
    "_effective_open_prices",
    "_load_optional_dataset",
    "_safe_dataset",
    "_sha256_file",
    "_target_df_to_weights",
    "run_portfolio_backtest",
]
