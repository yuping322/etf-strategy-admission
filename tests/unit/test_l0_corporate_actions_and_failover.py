"""Unit tests for Track 3 L0 corporate_actions consolidation, failover split, and atomic writes."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.data import corporate_actions as ca_mod
from etf_strategy_admission.data.export import atomic_write_parquet
from etf_strategy_admission.data.fetchers import eastmoney_parser, failover, sources
from etf_strategy_admission.data.universe import (
    SCHEMA_VERSION,
    build_membership,
    membership_hash,
    write_membership,
)


def test_failover_reexports_all_split_module_symbols() -> None:
    expected_from_ca = [
        "CORPORATE_ACTION_COLUMNS",
        "align_corporate_actions_ex_dates",
        "anchor_adj_factor",
        "check_unexplained_adj_factor_jumps",
        "compute_multiplicative_adj_factor",
        "derive_corporate_actions_from_adj_factor",
        "reconstruct_clean_adj_factor_from_qfq",
        "resolve_corporate_actions_per_symbol",
        "synthesize_missing_corporate_actions_from_adj_factor",
        "validate_adjusted_return_bounds",
    ]
    for name in expected_from_ca:
        assert getattr(failover, name) is getattr(ca_mod, name), name

    expected_from_parser = [
        "DEFAULT_EASTMONEY_CORP_ACTIONS_ENDPOINT",
        "_EASTMONEY_FQT",
        "parse_eastmoney_corporate_actions_html",
        "parse_eastmoney_kline_rows",
    ]
    for name in expected_from_parser:
        assert getattr(failover, name) is getattr(eastmoney_parser, name), name

    expected_from_sources = [
        "DEFAULT_EASTMONEY_KLINE_ENDPOINT",
        "DEFAULT_TENCENT_ENDPOINT",
        "EASTMONEY_KLINE_ENDPOINT_FALLBACKS",
        "EastmoneyKlineFetcher",
        "PurchasedExportFetcher",
        "TencentFqklineFetcher",
        "fetch_corporate_actions",
    ]
    for name in expected_from_sources:
        assert getattr(failover, name) is getattr(sources, name), name

    assert callable(failover._call_fetcher_daily)
    assert callable(failover.fetch_dual_basis_daily)
    assert isinstance(failover.FailoverMarketDataFetcher, type)


def test_synthesize_missing_corporate_actions_fail_closed_guard() -> None:
    prices = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "trade_date": "2026-01-02",
                "close": 4.0,
                "adj_factor": 1.0,
            },
            {
                "security_code": "510300.SH",
                "trade_date": "2026-01-05",
                "close": 2.0,
                "adj_factor": 2.0,
            },
            {
                "security_code": "510300.SH",
                "trade_date": "2026-01-06",
                "close": 1.98,
                "adj_factor": 2.02,
            },
        ]
    )
    existing = pd.DataFrame(
        [
            {
                "ex_date": pd.Timestamp("2026-01-05"),
                "security_code": "510300.SH",
                "action_type": "split",
                "cash_per_share": 0.0,
                "split_ratio": 2.0,
            }
        ]
    )

    # Non-raw_with_adj_factor price_basis must fail closed and return existing_ca untouched.
    blocked = ca_mod.synthesize_missing_corporate_actions_from_adj_factor(
        prices, existing, price_basis="qfq_legacy"
    )
    assert blocked is existing

    # With non-empty existing_ca, small drift (+1%) is ignored (len stays 1).
    no_drift = ca_mod.synthesize_missing_corporate_actions_from_adj_factor(
        prices, existing, price_basis="raw_with_adj_factor"
    )
    assert no_drift is not None
    assert len(no_drift) == 1

    # With non-empty existing_ca, missing major split (ratio == 2.0) is still synthesized.
    split_extra = pd.concat(
        [
            prices,
            pd.DataFrame(
                [
                    {
                        "security_code": "513100.SH",
                        "trade_date": "2024-01-02",
                        "close": 4.0,
                        "adj_factor": 1.0,
                    },
                    {
                        "security_code": "513100.SH",
                        "trade_date": "2024-01-03",
                        "close": 2.0,
                        "adj_factor": 2.0,
                    },
                ]
            ),
        ],
        ignore_index=True,
    )
    with_split = ca_mod.synthesize_missing_corporate_actions_from_adj_factor(
        split_extra, existing, price_basis="raw_with_adj_factor"
    )
    assert with_split is not None
    assert len(with_split) == 2
    assert with_split.iloc[1]["security_code"] == "513100.SH"
    assert with_split.iloc[1]["action_type"] == "split"
    assert float(with_split.iloc[1]["split_ratio"]) == pytest.approx(2.0)

    # Without existing_ca, a >= 1.5% jump (2.0 -> 2.08) is synthesized as cash_dividend.
    div_prices = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "trade_date": "2026-01-05",
                "close": 2.0,
                "adj_factor": 2.0,
            },
            {
                "security_code": "510300.SH",
                "trade_date": "2026-01-06",
                "close": 1.92,
                "adj_factor": 2.08,
            },
        ]
    )
    synthesized = ca_mod.synthesize_missing_corporate_actions_from_adj_factor(
        div_prices, None, price_basis="raw_with_adj_factor"
    )
    assert synthesized is not None
    assert len(synthesized) == 1
    div_row = synthesized.iloc[0]
    assert div_row["action_type"] == "cash_dividend"
    assert pd.Timestamp(div_row["ex_date"]) == pd.Timestamp("2026-01-06")
    assert div_row["cash_per_share"] == pytest.approx(2.0 * (1.0 - 2.0 / 2.08))


def test_parse_eastmoney_kline_rows_normalization() -> None:
    klines = [
        "2026-01-02,1.00,1.02,1.03,0.99,1000,102000.0",
        "2026-01-05,1.02,1.05,1.06,1.01,1500,157500.0",
        "bad-row",
        "2026-01-06,1.05,1.04,1.06,1.03,900,93600.0",
    ]
    df = eastmoney_parser.parse_eastmoney_kline_rows(
        klines, "510300.SH", "2026-01-02", "2026-01-05", include_ohlc=True
    )
    assert list(df.columns) == ["trade_date", "open", "close", "high", "low", "volume", "amount"]
    assert len(df) == 2
    assert df["close"].tolist() == [1.02, 1.05]

    with pytest.raises(RuntimeError, match="no valid kline rows"):
        eastmoney_parser.parse_eastmoney_kline_rows(
            ["invalid"], "510300.SH", "2026-01-01", "2026-01-10"
        )


def test_atomic_write_parquet_and_cleanup_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "nested" / "sample.parquet"
    original = pd.DataFrame({"a": [1, 2], "b": ["x", "y"]})
    written = atomic_write_parquet(original, target, index=False)
    assert written == target
    assert target.is_file()
    assert list(target.parent.glob("*.tmp")) == []
    pd.testing.assert_frame_equal(pd.read_parquet(target), original)

    def _boom(self: pd.DataFrame, path: object, index: bool = False) -> None:
        Path(str(path)).write_bytes(b"partial")
        raise OSError("simulated disk failure")

    monkeypatch.setattr(pd.DataFrame, "to_parquet", _boom)
    with pytest.raises(OSError, match="simulated disk failure"):
        atomic_write_parquet(pd.DataFrame({"a": [9]}), target, index=False)

    monkeypatch.undo()
    assert list(target.parent.glob("*.tmp")) == []
    pd.testing.assert_frame_equal(pd.read_parquet(target), original)


def test_write_membership_is_atomic(tmp_path: Path) -> None:
    instruments = pd.DataFrame({"security_code": ["510300.SH", "510500.SH"]})
    membership = build_membership(
        instruments,
        universe_id="test_univ",
        tradable_codes={"510300.SH", "510500.SH"},
    )
    assert membership["schema_version"].eq(SCHEMA_VERSION).all()
    out_path = tmp_path / "membership.parquet"
    digest = write_membership(membership, out_path)
    assert digest == membership_hash(membership)
    assert out_path.is_file()
    assert list(tmp_path.glob("*.tmp")) == []
