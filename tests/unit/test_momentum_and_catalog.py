from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from etf_strategy_admission.cards import load_card
from etf_strategy_admission.data.catalog import DataCatalog, DatasetSpec, load_dataset_specs
from etf_strategy_admission.data.requirements import DataRequirements, load_data_requirements
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.models import DecisionContext
from etf_strategy_admission.profiles import load_profile
from etf_strategy_admission.runner import _profile_history_issues, _should_rebalance
from etf_strategy_admission.runner_support import fixture_provider
from etf_strategy_admission.runtime_spec import _merge_signal_config, build_runtime_spec
from etf_strategy_admission.strategy_api import StrategyRequest
from tests.fixtures.strategies.etf_momentum_r2_fixture import generate_intent
from tests.strategy_lab_support import strategy_bundle_dir


def test_catalog_fingerprint_changes_when_price_changes() -> None:
    provider = fixture_provider()
    catalog = DataCatalog(
        provider,
        datasets=(DatasetSpec("prices", "1.0", "T_close"),),
    )
    first = catalog.freeze("2026-01-02", "2026-01-22")
    provider.price_panel.loc[0, "close"] += 0.01
    second = catalog.freeze("2026-01-02", "2026-01-22")
    assert first.fingerprint != second.fingerprint


def test_r2_builder_does_not_use_future_prices(tmp_path) -> None:
    provider = fixture_provider()
    project_root = Path(__file__).parents[2]
    card = load_card(
        project_root / "tests/fixtures/strategies/etf_momentum_r2_fixture/strategy.yaml"
    )
    runtime = build_runtime_spec(card, allocation=1.0, profile_id="fixture", mode="admission")
    context = DecisionContext(
        run_id="test",
        as_of_date=pd.Timestamp("2026-01-08").date(),
        known_cutoff=pd.Timestamp("2026-01-08 15:00"),
        decision_at=pd.Timestamp("2026-01-08 15:00"),
        effective_from=pd.Timestamp("2026-01-09 09:30"),
        mode="admission",
        data_snapshot_id="snapshot_test",
    )
    before_view = StrategyDataView(
        provider.prices("2026-01-02", "2026-01-08"),
        provider.instrument_master(),
        pd.Timestamp(context.as_of_date),
        pd.Timestamp(context.known_cutoff),
    )
    after_data = provider.prices("2026-01-02", "2026-01-22")
    after_view = StrategyDataView(
        after_data[after_data["trade_date"].le(pd.Timestamp(context.as_of_date))],
        provider.instrument_master(),
        pd.Timestamp(context.as_of_date),
        pd.Timestamp(context.known_cutoff),
    )
    before = generate_intent(
        StrategyRequest(runtime=runtime, context=context, data=before_view)
    ).intents
    after = generate_intent(
        StrategyRequest(runtime=runtime, context=context, data=after_view)
    ).intents
    assert before["security_code"].tolist() == after["security_code"].tolist()


@pytest.mark.requires_strategy_lab
def test_plain_momentum_return_ranks_return_and_low_volatility() -> None:
    from etf_strategy_lab.strategies.etf_momentum_return.etf_momentum_return import (
        rank_momentum_return,
    )
    dates = pd.date_range("2026-01-01", periods=25, freq="B")
    prices = pd.DataFrame(
        {
            "trade_date": list(dates) * 2,
            "security_code": ["A"] * 25 + ["B"] * 25,
            "close": list(range(100, 125))
            + [
                100,
                101,
                99,
                102,
                98,
                103,
                97,
                104,
                96,
                105,
                95,
                106,
                94,
                107,
                93,
                108,
                92,
                109,
                91,
                110,
                90,
                111,
                89,
                112,
                88,
            ],
        }
    )
    universe = pd.DataFrame(
        {
            "security_code": ["A", "B"],
            "sleeve": ["broad_style", "broad_style"],
            "tracking_index_id": ["IDX_A", "IDX_B"],
            "clone_group_id": ["A", "B"],
        }
    )
    ranked = rank_momentum_return(
        prices,
        universe,
        lookback=20,
        volatility_window=20,
        allocation_volatility_window=20,
        return_rank_weight=0.7,
        low_vol_rank_weight=0.3,
    )
    assert (
        ranked.set_index("security_code").loc["A", "score_raw"]
        > ranked.set_index("security_code").loc["B", "score_raw"]
    )
    assert (
        ranked.set_index("security_code").loc["A", "volatility"]
        < ranked.set_index("security_code").loc["B", "volatility"]
    )


@pytest.mark.requires_strategy_lab
def test_plain_momentum_allocation_volatility_uses_shared_calendar() -> None:
    from etf_strategy_lab.strategies.etf_momentum_return.etf_momentum_return import (
        rank_momentum_return,
    )
    dates = pd.date_range("2026-01-01", periods=30, freq="B")
    prices = pd.DataFrame(
        {
            "trade_date": list(dates) + list(dates.delete(20)),
            "security_code": ["A"] * len(dates) + ["B"] * (len(dates) - 1),
            "close": list(range(100, 130)) + list(range(100, 129)),
        }
    )
    universe = pd.DataFrame(
        {
            "security_code": ["A", "B"],
            "sleeve": ["broad_style", "broad_style"],
            "tracking_index_id": ["IDX_A", "IDX_B"],
            "clone_group_id": ["A", "B"],
        }
    )
    ranked = rank_momentum_return(
        prices,
        universe,
        lookback=5,
        volatility_window=5,
        allocation_volatility_window=20,
        return_rank_weight=0.7,
        low_vol_rank_weight=0.3,
    ).set_index("security_code")
    panel = prices.pivot(index="trade_date", columns="security_code", values="close").sort_index()
    expected = panel.ffill().pct_change(fill_method=None).tail(20)["B"].std()
    assert ranked.loc["B", "allocation_volatility"] == pytest.approx(expected)


@pytest.mark.requires_strategy_lab
def test_catalog_and_profile_are_versioned() -> None:
    project_root = Path(__file__).parents[2]
    specs = load_dataset_specs(project_root / "config/data_catalog.yaml")
    assert {item.logical_name for item in specs} >= {"etf_market_daily", "etf_instrument_master"}
    profile = load_profile(
        strategy_bundle_dir("etf_momentum_r2") / "profiles/fixture_v1.yaml",
        strategy_id="etf_momentum_r2",
        strategy_version="v1",
        profile_id="fixture_v1",
    )
    assert profile.sha256


def test_strategy_data_view_rejects_future_rows() -> None:
    provider = fixture_provider()
    prices = provider.prices("2026-01-02", "2026-01-22")
    with pytest.raises(ValueError, match="future prices"):
        StrategyDataView(
            prices,
            provider.instrument_master(),
            pd.Timestamp("2026-01-08"),
            pd.Timestamp("2026-01-08 15:00"),
        )
    bounded = prices[prices["trade_date"].le(pd.Timestamp("2026-01-08"))]
    view = StrategyDataView(
        bounded,
        provider.instrument_master(),
        pd.Timestamp("2026-01-08"),
        pd.Timestamp("2026-01-08 15:00"),
    )
    assert pd.to_datetime(view.prices()["trade_date"]).max() <= pd.Timestamp("2026-01-08")


def test_strategy_data_view_rejects_future_known_at_and_filters_effective_master() -> None:
    provider = fixture_provider()
    prices = provider.prices("2026-01-02", "2026-01-08")
    instruments = provider.instrument_master().copy()
    instruments["effective_from"] = pd.Timestamp("2026-01-09")
    instruments.loc[0, "effective_from"] = pd.Timestamp("2026-01-01")
    view = StrategyDataView(
        prices,
        instruments,
        pd.Timestamp("2026-01-08"),
        pd.Timestamp("2026-01-08 15:00"),
    )
    assert len(view.instrument_master()) == 1
    future = prices.assign(known_at=pd.Timestamp("2026-01-09 09:30"))
    with pytest.raises(ValueError, match="future known_at"):
        StrategyDataView(
            future,
            provider.instrument_master(),
            pd.Timestamp("2026-01-08"),
            pd.Timestamp("2026-01-08 15:00"),
        )


def test_strategy_data_view_only_exposes_declared_fields() -> None:
    provider = fixture_provider()
    prices = provider.prices("2026-01-02", "2026-01-08")
    view = StrategyDataView(
        prices,
        provider.instrument_master(),
        pd.Timestamp("2026-01-08"),
        pd.Timestamp("2026-01-08 15:00"),
        _allowed_fields={"etf_market_daily": ("close",)},
    )
    assert set(view.prices().columns) == {"trade_date", "security_code", "close"}
    with pytest.raises(KeyError, match="missing field"):
        view.field("etf_market_daily", "amount")


def test_catalog_uses_loaded_frames_without_rereading_provider() -> None:
    provider = fixture_provider()
    calls = {"instrument": 0, "prices": 0}
    original_instrument = provider.instrument_master
    original_prices = provider.prices

    def instrument() -> pd.DataFrame:
        calls["instrument"] += 1
        return original_instrument()

    def prices(start: str, end: str) -> pd.DataFrame:
        calls["prices"] += 1
        return original_prices(start, end)

    provider.instrument_master = instrument  # type: ignore[method-assign]
    provider.prices = prices  # type: ignore[method-assign]
    catalog = DataCatalog(
        provider,
        datasets=load_dataset_specs(Path(__file__).parents[2] / "config/data_catalog.yaml"),
    )
    frames = catalog.load_frames("2026-01-02", "2026-01-22")
    catalog.freeze("2026-01-02", "2026-01-22", frames=frames)
    assert calls == {"instrument": 1, "prices": 1}


def test_requirements_validate_logical_extra_dataset() -> None:
    requirements = DataRequirements(
        "demo",
        "v1",
        {
            "datasets": [
                {
                    "logical_name": "etf_nav_iopv",
                    "fields": ["nav", "iopv"],
                    "required": True,
                }
            ],
            "pit": {},
        },
        "demo",
    )
    frame = pd.DataFrame({"trade_date": ["2026-01-02"], "nav": [1.0]})
    assert requirements.validate(frames={"etf_nav_iopv": frame}) == [
        "etf_nav_iopv:missing_fields:iopv"
    ]


def test_requirements_block_empty_required_dataset() -> None:
    requirements = DataRequirements(
        "demo",
        "v1",
        {
            "datasets": [
                {
                    "logical_name": "etf_nav_iopv",
                    "fields": ["nav"],
                    "required": True,
                }
            ],
            "pit": {},
        },
        "demo",
    )
    assert requirements.validate(frames={"etf_nav_iopv": pd.DataFrame(columns=["nav"])}) == [
        "etf_nav_iopv:dataset_empty"
    ]


def test_requirement_loader_requires_known_at_policy(tmp_path) -> None:
    path = tmp_path / "requirements.yaml"
    path.write_text(
        """
schema_version: strategy_data_requirements/1.0
strategy_id: demo
strategy_version: v1
datasets:
  - {logical_name: etf_market_daily, fields: [close], required: true}
factors: []
pit: {allow_future_rows: false}
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="known_at_policy"):
        load_data_requirements(path, strategy_id="demo", strategy_version="v1")


@pytest.mark.requires_strategy_lab
def test_data_requirements_report_missing_required_fields() -> None:
    provider = fixture_provider()
    requirements = load_data_requirements(
        strategy_bundle_dir("etf_momentum_r2") / "data_requirements.yaml",
        strategy_id="etf_momentum_r2",
        strategy_version="v1",
    )
    issues = requirements.validate(
        prices=provider.prices("2026-01-02", "2026-01-22").drop(columns=["amount"]),
        instruments=provider.instrument_master(),
    )
    assert "etf_market_daily:missing_fields:amount" in issues


def test_profile_rebalance_is_part_of_runtime_signal_config() -> None:
    merged = _merge_signal_config(
        {"rebalance": {"type": "daily"}},
        {"rebalance": {"frequency": "weekly", "weekday": 3}},
    )
    assert merged["rebalance"] == {"weekday": 3, "type": "weekly"}


def test_rebalance_hold_days_blocks_holiday_gap_shorter_than_source_interval() -> None:
    runtime = SimpleNamespace(signal_config={"rebalance": {"type": "weekly", "hold_days": 5}})
    assert not _should_rebalance(
        runtime,
        pd.Timestamp("2020-10-12"),
        pd.Timestamp("2020-10-09"),
    )


@pytest.mark.requires_strategy_lab
def test_jk2bt_profiles_declare_non_core_data_requirements() -> None:
    profile = load_profile(
        strategy_bundle_dir("etf_momentum_rsrs") / "profiles/jk2bt_v1.yaml",
        strategy_id="etf_momentum_rsrs",
        strategy_version="v1",
        profile_id="jk2bt_v1",
    )
    assert profile.required_datasets == ("index_market_daily",)
    assert profile.required_history_sessions["index_market_daily"] == 1100


def test_profile_history_gate_fails_closed_for_short_warmup() -> None:
    frame = pd.DataFrame(
        {
            "trade_date": pd.date_range("2026-01-01", periods=3, freq="B"),
            "security_code": ["000300.XSHG"] * 3,
            "close": [1.0, 1.01, 1.02],
        }
    )
    issues = _profile_history_issues({"index_market_daily": 1100}, {"index_market_daily": frame})
    assert issues == ["index_market_daily:profile_min_history_sessions:1100"]
