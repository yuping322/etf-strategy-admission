from __future__ import annotations

import sys
import types

import pandas as pd

from etf_strategy_admission.data.analysis_v2_provider import AnalysisV2ETFProvider
from etf_strategy_admission.integrations.analysis_v2_bridge import (
    load_analysis_v2_benchmark,
    load_analysis_v2_dataset,
    load_etf_instrument_master,
    load_etf_market_panel,
)


def test_analysis_v2_wide_etf_panel_is_normalized() -> None:
    dates = pd.date_range("2026-01-02", periods=2, freq="B")
    wide = pd.DataFrame(
        {
            "open_510300.SH": [4.0, 4.1],
            "close_510300.SH": [4.05, 4.15],
            "amount_510300.SH": [1000.0, 1200.0],
        },
        index=dates,
    )
    provider = AnalysisV2ETFProvider(
        instrument_loader=lambda: pd.DataFrame(
            {
                "security_code": ["510300.SH"],
                "listing_date": ["2015-01-01"],
                "asset_type": ["etf"],
                "sleeve": ["broad_style"],
                "tracking_index_id": ["CSI300"],
                "clone_group_id": ["CSI300"],
            }
        ),
        market_loader=lambda _start, _end: wide,
    )
    prices = provider.prices("2026-01-02", "2026-01-05")
    assert prices[["trade_date", "security_code"]].drop_duplicates().shape == (2, 2)
    assert prices["close"].tolist() == [4.05, 4.15]


def test_analysis_v2_panel_dict_is_normalized() -> None:
    dates = pd.date_range("2026-01-02", periods=2, freq="B")
    panels = {
        "open": pd.DataFrame({"510300.SH": [4.0, 4.1]}, index=dates),
        "close": pd.DataFrame({"510300.SH": [4.05, 4.15]}, index=dates),
        "amount": pd.DataFrame({"510300.SH": [1000.0, 1200.0]}, index=dates),
    }
    provider = AnalysisV2ETFProvider(
        instrument_loader=lambda: pd.DataFrame(
            {
                "security_code": ["510300.SH"],
                "listing_date": ["2015-01-01"],
                "asset_type": ["etf"],
                "sleeve": ["broad_style"],
                "tracking_index_id": ["CSI300"],
                "clone_group_id": ["CSI300"],
            }
        ),
        market_loader=lambda _start, _end: panels,
    )
    prices = provider.prices("2026-01-02", "2026-01-05")
    assert prices["security_code"].unique().tolist() == ["510300.SH"]
    assert prices["open"].tolist() == [4.0, 4.1]


def test_analysis_v2_current_public_etf_bridge(monkeypatch) -> None:
    dates = pd.date_range("2026-01-02", periods=2, freq="B")
    panels = {
        "close": pd.DataFrame({"510300.SH": [4.0, 4.1]}, index=dates),
        "open": pd.DataFrame({"510300.SH": [4.0, 4.1]}, index=dates),
    }

    class Source:
        def get_etf_list(self) -> pd.DataFrame:
            return pd.DataFrame(
                {
                    "代码": ["510300"],
                    "名称": ["沪深300ETF"],
                    "上市日期": ["2015-01-01"],
                    "跟踪指数代码": ["000300.SH"],
                }
            )

    analysis_module = types.ModuleType("analysis_v2")
    data_module = types.ModuleType("analysis_v2.data")
    pool_module = types.ModuleType("analysis_v2.data.etf_pool")
    data_module.get_data_source = lambda: Source()
    pool_module.load_etf_ohlcv_panel = lambda **_: panels
    monkeypatch.setitem(sys.modules, "analysis_v2", analysis_module)
    monkeypatch.setitem(sys.modules, "analysis_v2.data", data_module)
    monkeypatch.setitem(sys.modules, "analysis_v2.data.etf_pool", pool_module)

    master = load_etf_instrument_master()
    assert master.iloc[0]["security_code"] == "510300"
    assert master.iloc[0]["tracking_index_id"] == "000300.SH"
    assert set(load_etf_market_panel("2026-01-02", "2026-01-05")) == {"close", "open"}


def test_analysis_v2_provider_accepts_declared_dataset_loader() -> None:
    provider = AnalysisV2ETFProvider.from_public_api(
        instrument_loader=lambda: pd.DataFrame(
            {
                "security_code": ["510300.SH"],
                "listing_date": ["2015-01-01"],
                "asset_type": ["etf"],
                "sleeve": ["broad_style"],
                "tracking_index_id": ["CSI300"],
                "clone_group_id": ["CSI300"],
            }
        ),
        dataset_loader=lambda name, _start, _end: pd.DataFrame({"dataset": [name]}),
    )
    loaded = provider.dataset("etf_nav_iopv", "2026-01-01", "2026-01-02")
    assert loaded is not None
    assert loaded.iloc[0]["dataset"] == "etf_nav_iopv"


def test_analysis_v2_public_optional_loaders_are_normalized(monkeypatch) -> None:
    api_module = types.ModuleType("analysis_v2.api")
    api_module.load_benchmark_returns = lambda *_args: pd.DataFrame(
        {"date": ["2026-01-02"], "return": [0.01]}
    )
    api_module.load_etf_dataset = lambda name, *_args: pd.DataFrame(
        {"dataset": [name], "trade_date": ["2026-01-02"]}
    )
    root_module = types.ModuleType("analysis_v2")
    root_module.api = api_module
    monkeypatch.setitem(sys.modules, "analysis_v2", root_module)
    monkeypatch.setitem(sys.modules, "analysis_v2.api", api_module)

    benchmark = load_analysis_v2_benchmark("cash", "2026-01-01", "2026-01-03")
    assert benchmark.to_dict("records") == [
        {"trade_date": pd.Timestamp("2026-01-02"), "benchmark_return": 0.01}
    ]
    dataset = load_analysis_v2_dataset("etf_nav_iopv", "2026-01-01", "2026-01-03")
    assert dataset is not None
    assert dataset.iloc[0]["dataset"] == "etf_nav_iopv"
