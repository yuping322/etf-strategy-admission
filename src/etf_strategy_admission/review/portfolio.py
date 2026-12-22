"""Backward-compatible facade re-exporting L2 research portfolio review diagnostics."""

from __future__ import annotations

from ..research.review.portfolio import (
    _normalize_trade_date,
    combo_marginal,
    combo_marginal_grid,
    pnl_overlap,
    weight_overlap,
)

__all__ = [
    "_normalize_trade_date",
    "combo_marginal",
    "combo_marginal_grid",
    "pnl_overlap",
    "weight_overlap",
]
