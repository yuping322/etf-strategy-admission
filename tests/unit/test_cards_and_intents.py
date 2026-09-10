from __future__ import annotations

from datetime import datetime

import pandas as pd
import pytest

from etf_strategy_admission.cards import load_card, validate_card
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.intent.validation import validate_intents
from etf_strategy_admission.models import DecisionContext
from etf_strategy_admission.runner_support import fixture_provider
from etf_strategy_admission.runtime_spec import build_runtime_spec
from etf_strategy_admission.strategy_api import StrategyRequest
from strategies.etf_momentum_rsrs.fixtures.etf_momentum_rsrs_fixture import generate_intent


def _runtime_and_context():
    provider = fixture_provider()
    card = load_card(
        "strategies/etf_momentum_rsrs/fixtures/etf_momentum_rsrs_fixture/strategy.yaml"
    )
    runtime = build_runtime_spec(card, allocation=1.0, profile_id="fixture", mode="admission")
    context = DecisionContext(
        run_id="test",
        as_of_date=pd.Timestamp("2026-01-02").date(),
        known_cutoff=datetime(2026, 1, 2, 15, 0),
        decision_at=datetime(2026, 1, 2, 15, 30),
        effective_from=datetime(2026, 1, 5, 9, 30),
        mode="admission",
        data_snapshot_id="fixture",
    )
    return provider, runtime, context


def _intent(provider, runtime, context):
    view = StrategyDataView(
        provider.prices("2026-01-02", "2026-01-02"),
        provider.instrument_master(),
        pd.Timestamp(context.as_of_date),
        pd.Timestamp(context.known_cutoff),
    )
    return generate_intent(StrategyRequest(runtime=runtime, context=context, data=view)).intents


def test_fixture_card_and_intent_are_valid() -> None:
    provider, runtime, context = _runtime_and_context()
    intent = _intent(provider, runtime, context)
    result = validate_intents(
        intent, runtime=runtime, context=context, instruments=provider.instrument_master()
    )
    assert result.rejected.empty
    assert result.valid["target_weight"].sum() == pytest.approx(1.0)
    assert result.valid["signal_instance"].eq("close").all()


def test_card_rejects_invalid_risk_budget_bounds() -> None:
    card = load_card(
        "strategies/etf_momentum_rsrs/fixtures/etf_momentum_rsrs_fixture/strategy.yaml"
    )
    raw = dict(card.raw)
    raw["risk_budget"] = dict(card.risk_budget)
    raw["risk_budget"]["max_single_etf_weight"] = 1.1
    with pytest.raises(ValueError, match="max_single_etf_weight"):
        validate_card(raw)


def test_future_known_at_is_rejected() -> None:
    provider, runtime, context = _runtime_and_context()
    intent = _intent(provider, runtime, context)
    intent["known_at"] = pd.Timestamp("2026-01-05 10:00")
    result = validate_intents(
        intent, runtime=runtime, context=context, instruments=provider.instrument_master()
    )
    assert "PIT_LEAK" in set(result.rejected["rule_id"])


def test_unknown_etf_is_rejected() -> None:
    provider, runtime, context = _runtime_and_context()
    intent = _intent(provider, runtime, context)
    intent.loc[0, "security_code"] = "999999.SH"
    result = validate_intents(
        intent, runtime=runtime, context=context, instruments=provider.instrument_master()
    )
    assert "UNKNOWN_ETF" in set(result.rejected["rule_id"])


def test_effective_master_rows_are_not_valid_at_earlier_as_of() -> None:
    provider, runtime, context = _runtime_and_context()
    intent = _intent(provider, runtime, context)
    instruments = provider.instrument_master().copy()
    instruments["effective_from"] = pd.Timestamp("2026-01-03")
    result = validate_intents(intent, runtime=runtime, context=context, instruments=instruments)
    assert "UNKNOWN_ETF" in set(result.rejected["rule_id"])
