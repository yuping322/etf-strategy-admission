from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.config import AdmissionConfig, StrategyAllocation
from etf_strategy_admission.data.bundle import write_bundle_manifest
from etf_strategy_admission.data.parquet_provider import ParquetETFProvider
from etf_strategy_admission.models import ExecutionScenario
from etf_strategy_admission.registry import discover_installed_strategy_registry
from etf_strategy_admission.runner import evaluate_config


@pytest.mark.requires_strategy_lab
def test_source_profiles_run_through_parquet_catalog(tmp_path: Path) -> None:
    root = Path(__file__).parents[2]
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    periods = 120
    dates = pd.date_range("2024-01-02", periods=periods, freq="B")
    codes = ["510300.SH", "512880.SH", "511880.SH"]
    pd.DataFrame(
        {
            "security_code": codes,
            "listing_date": ["2010-01-01"] * 3,
            "delisting_date": [None] * 3,
            "asset_type": ["etf"] * 3,
            "sleeve": ["broad_style", "sector_theme", "defensive"],
            "tracking_index_id": ["CSI300", "BANK", "CASH"],
            "clone_group_id": ["CSI300", "BANK", "CASH"],
        }
    ).to_parquet(bundle / "instrument_master.parquet", index=False)
    daily: list[dict[str, object]] = []
    intraday: list[dict[str, object]] = []
    for number, code in enumerate(codes):
        values = 100.0 * np.exp(
            np.linspace(0, 0.3 + number * 0.1, periods)
            + 0.02 * np.sin(np.arange(periods) / (7.0 + number))
        )
        for trade_date, close in zip(dates, values, strict=True):
            daily.append(
                {
                    "trade_date": trade_date,
                    "security_code": code,
                    "open": close,
                    "close": close,
                    "amount": 100_000_000.0,
                }
            )
            intraday.append(
                {
                    "trade_date": trade_date,
                    "security_code": code,
                    "close": close,
                    "frequency": "30m",
                }
            )
    pd.DataFrame(daily).to_parquet(bundle / "etf_market_daily.parquet", index=False)
    pd.DataFrame(intraday).to_parquet(bundle / "etf_market_intraday.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": np.tile(dates, len(codes)),
            "security_code": np.repeat(codes, len(dates)),
            "nav": np.repeat([110.0, 110.0, 100.0], len(dates)),
            "iopv": np.repeat([110.0, 110.0, 100.0], len(dates)),
        }
    ).to_parquet(bundle / "nav_iopv.parquet", index=False)
    index_rows = []
    for code in ["000300.XSHG", "000905.XSHG"]:
        values = np.linspace(3000, 3500, periods) * (1.0 + 0.01 * np.sin(np.arange(periods) / 9.0))
        index_rows.extend(
            {
                "trade_date": trade_date,
                "security_code": code,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
            }
            for trade_date, close in zip(dates, values, strict=True)
        )
    pd.DataFrame(index_rows).to_parquet(bundle / "index_market_daily.parquet", index=False)
    write_bundle_manifest(bundle, source_provider="integration_fixture", source_version="1")
    provider = ParquetETFProvider(bundle, require_manifest=True)
    config = AdmissionConfig(
        schema_version="etf_admission_config/1.0",
        run_id="source_profile_parquet",
        mode="admission",
        start=str(dates[0].date()),
        end=str(dates[-1].date()),
        as_of=pd.Timestamp(dates[-1]).to_pydatetime(),
        output_root=tmp_path / "runs",
        allocations=(
            StrategyAllocation("etf_bbi_broad", "v1", 0.34, "jk2bt_v1"),
            StrategyAllocation("etf_industry_rotation", "v1", 0.33, "jk2bt_v1"),
            StrategyAllocation("etf_premium_discount", "v1", 0.33, "jk2bt_v1"),
        ),
        primary_scenario="base",
        scenarios=(ExecutionScenario("base", participation_rate=0.5, min_trade_notional=100),),
        benchmark_id="cash",
        strict=True,
        decision_rule_set="etf_admission_rules_v1",
        fail_closed=True,
    )
    result = evaluate_config(
        config,
        project_root=root,
        provider=provider,
        registry=discover_installed_strategy_registry(provider.instrument_master()),
    )
    decisions = pd.read_csv(result / "decision_table.csv")
    assert set(decisions["strategy_id"]) == {
        "etf_bbi_broad",
        "etf_industry_rotation",
        "etf_premium_discount",
    }
    # C6 fail-closed: v1 config without v2 evaluation_rule_board yields DataBlocked
    assert set(decisions["admission_decision"]) == {"DataBlocked"}
    assert set(decisions["hard_block_codes"]) == {"empty_evaluation_rule_board"}
