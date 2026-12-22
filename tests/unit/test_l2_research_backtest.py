"""Unit tests for L2 research backtest pipeline and portfolio review refactoring."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
import pytest

from etf_strategy_admission.portfolio import backtest as portfolio_backtest_facade
from etf_strategy_admission.research import (
    combo_marginal,
    combo_marginal_grid,
    pnl_overlap,
    run_portfolio_backtest,
    weight_overlap,
)
from etf_strategy_admission.research.backtest.alignment import _safe_dataset
from etf_strategy_admission.research.backtest.summary import atomic_write_parquet
from etf_strategy_admission.research.review import portfolio as research_review_portfolio
from etf_strategy_admission.review import portfolio as review_portfolio_facade
from etf_strategy_admission.review.metrics import metrics as review_metrics_fn


class _StubProvider:
    def __init__(self, handler: Any) -> None:
        self._handler = handler

    def dataset(self, name: str, start: str, end: str) -> pd.DataFrame:
        return self._handler(name, start, end)


class _NoDatasetProvider:
    pass


def test_safe_dataset_returns_none_when_missing_or_empty() -> None:
    assert _safe_dataset(_NoDatasetProvider(), "regime_daily", "2025-01-01", "2025-01-10") is None  # type: ignore[arg-type]

    def raise_fnf(_name: str, _s: str, _e: str) -> pd.DataFrame:
        raise FileNotFoundError("dataset not present")

    def raise_key(_name: str, _s: str, _e: str) -> pd.DataFrame:
        raise KeyError("regime_daily")

    def return_empty(_name: str, _s: str, _e: str) -> pd.DataFrame:
        return pd.DataFrame()

    start, end = "2025-01-01", "2025-01-10"
    assert _safe_dataset(_StubProvider(raise_fnf), "regime_daily", start, end) is None  # type: ignore[arg-type]
    assert _safe_dataset(_StubProvider(raise_key), "regime_daily", start, end) is None  # type: ignore[arg-type]
    assert _safe_dataset(_StubProvider(return_empty), "regime_daily", start, end) is None  # type: ignore[arg-type]


def test_safe_dataset_raises_on_corrupt_parquet_and_io_errors(tmp_path: Path) -> None:
    corrupt_file = tmp_path / "corrupt.parquet"
    corrupt_file.write_bytes(b"NOT_A_VALID_PARQUET_FILE")

    def read_corrupt(_name: str, _s: str, _e: str) -> pd.DataFrame:
        return pd.read_parquet(corrupt_file)

    with pytest.raises((pa.ArrowInvalid, pa.ArrowException, OSError)):
        _safe_dataset(_StubProvider(read_corrupt), "regime_daily", "2025-01-01", "2025-01-10")  # type: ignore[arg-type]

    def raise_permission(_name: str, _s: str, _e: str) -> pd.DataFrame:
        raise PermissionError("access denied")

    with pytest.raises(PermissionError, match="access denied"):
        _safe_dataset(_StubProvider(raise_permission), "regime_daily", "2025-01-01", "2025-01-10")  # type: ignore[arg-type]


def test_safe_dataset_returns_copy_when_present() -> None:
    original = pd.DataFrame({"trade_date": ["2025-01-02"], "value": [42.0]})

    def return_frame(_name: str, _s: str, _e: str) -> pd.DataFrame:
        return original

    loaded = _safe_dataset(_StubProvider(return_frame), "regime_daily", "2025-01-01", "2025-01-10")  # type: ignore[arg-type]
    assert loaded is not None
    assert loaded is not original
    pd.testing.assert_frame_equal(loaded, original)


def test_atomic_write_parquet_roundtrip_and_no_temp_leftovers(tmp_path: Path) -> None:
    df = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
    out = tmp_path / "nested" / "artifact.parquet"
    atomic_write_parquet(df, out)
    pd.testing.assert_frame_equal(pd.read_parquet(out), df)
    assert list(out.parent.iterdir()) == [out]


def test_facades_reexport_l2_research_symbols() -> None:
    assert portfolio_backtest_facade.run_portfolio_backtest is run_portfolio_backtest
    assert portfolio_backtest_facade._safe_dataset is _safe_dataset
    assert review_portfolio_facade.combo_marginal is combo_marginal
    assert review_portfolio_facade.combo_marginal_grid is combo_marginal_grid
    assert review_portfolio_facade.pnl_overlap is pnl_overlap
    assert review_portfolio_facade.weight_overlap is weight_overlap
    assert not hasattr(research_review_portfolio, "_sharpe")
    assert not hasattr(research_review_portfolio, "_drawdown")


def test_combo_marginal_delegates_to_review_metrics() -> None:
    dates = pd.date_range("2026-01-02", periods=5, freq="B")
    base = pd.DataFrame({"trade_date": dates, "net_return": [0.01, -0.02, 0.015, -0.005, 0.01]})
    cand = pd.DataFrame({"trade_date": dates, "net_return": [0.005, 0.01, -0.005, 0.02, 0.0]})
    res = combo_marginal(base, cand, candidate_weight=0.20)
    assert res["evidence_status"] == "ok"

    base_stats = review_metrics_fn(pd.DataFrame({"net_return": base["net_return"]}))
    combo_ret = 0.80 * base["net_return"] + 0.20 * cand["net_return"]
    combo_stats = review_metrics_fn(pd.DataFrame({"net_return": combo_ret}))
    assert res["delta_sharpe"] == pytest.approx(combo_stats["sharpe"] - base_stats["sharpe"])
    assert res["delta_max_drawdown"] == pytest.approx(
        combo_stats["max_drawdown"] - base_stats["max_drawdown"]
    )


def test_research_package_never_imports_forbidden_layers() -> None:
    forbidden = {"runtime", "daily_paper", "forward", "cli"}
    research_root = (
        Path(__file__).resolve().parents[2] / "src" / "etf_strategy_admission" / "research"
    )
    py_files = sorted(research_root.rglob("*.py"))
    assert py_files, "expected python modules under research/"

    violations: list[str] = []
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = set(alias.name.split("."))
                    if parts & forbidden:
                        violations.append(f"{path}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                parts = set(node.module.split("."))
                if parts & forbidden:
                    violations.append(f"{path}: from {node.module} import ...")
    assert violations == [], f"forbidden imports found in research/: {violations}"
