"""Regression coverage for additive adjustment drift in paper accounting."""

import pandas as pd

from etf_strategy_admission.runner import synthesize_missing_corporate_actions_from_adj_factor


def test_synthetic_ca_skips_additive_hfq_drift_when_existing_ca_present() -> None:
    """With authoritative existing_ca, only missing major splits may be synthesized."""
    prices = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "trade_date": "2024-01-02",
                "close": 3.5,
                "adj_factor": 1.0,
            },
            {
                "security_code": "510300.SH",
                "trade_date": "2024-01-03",
                "close": 3.4,
                "adj_factor": 1.0005,
            },
            {
                "security_code": "510300.SH",
                "trade_date": "2024-01-04",
                "close": 3.6,
                "adj_factor": 1.0,
            },
            {
                "security_code": "510300.SH",
                "trade_date": "2024-01-05",
                "close": 3.2,
                "adj_factor": 1.012,
            },
            {
                "security_code": "510300.SH",
                "trade_date": "2024-01-08",
                "close": 3.5,
                "adj_factor": 0.99988,
            },
            {
                "security_code": "513100.SH",
                "trade_date": "2024-01-02",
                "close": 5.0,
                "adj_factor": 1.0,
            },
            {
                "security_code": "513100.SH",
                "trade_date": "2024-01-03",
                "close": 1.0,
                "adj_factor": 5.0,
            },
        ]
    )
    existing_ca = pd.DataFrame(
        [
            {
                "ex_date": pd.Timestamp("2024-01-02"),
                "security_code": "510880.SH",
                "action_type": "cash_dividend",
                "cash_per_share": 0.1,
                "split_ratio": 1.0,
            }
        ]
    )
    out = synthesize_missing_corporate_actions_from_adj_factor(
        prices, existing_ca, price_basis="raw_with_adj_factor"
    )
    assert out is not None
    assert len(out) == 2
    synth_row = out.iloc[1]
    assert synth_row["security_code"] == "513100.SH"
    assert synth_row["action_type"] == "split"
    assert abs(float(synth_row["split_ratio"]) - 5.0) < 1e-9


def test_synthetic_ca_fallback_when_existing_ca_empty() -> None:
    """When existing_ca is absent, ignore sub-1.5% drift and sub-20% downward jitter."""
    prices = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "trade_date": "2024-01-02",
                "close": 4.0,
                "adj_factor": 1.0,
            },
            # Small upward jitter (0.8%) -> ignored
            {
                "security_code": "510300.SH",
                "trade_date": "2024-01-03",
                "close": 3.9,
                "adj_factor": 1.008,
            },
            # Small downward jitter (-1.5%) -> never reverse_split
            {
                "security_code": "510300.SH",
                "trade_date": "2024-01-04",
                "close": 4.0,
                "adj_factor": 0.9929,
            },
            # Real dividend (+3.5% jump) -> synthesized as cash_dividend
            {
                "security_code": "510880.SH",
                "trade_date": "2024-01-02",
                "close": 3.0,
                "adj_factor": 1.0,
            },
            {
                "security_code": "510880.SH",
                "trade_date": "2024-01-03",
                "close": 2.9,
                "adj_factor": 1.035,
            },
            # Real split (5:1) -> synthesized as split
            {
                "security_code": "513100.SH",
                "trade_date": "2024-01-02",
                "close": 5.0,
                "adj_factor": 1.0,
            },
            {
                "security_code": "513100.SH",
                "trade_date": "2024-01-03",
                "close": 1.0,
                "adj_factor": 5.0,
            },
        ]
    )
    out = synthesize_missing_corporate_actions_from_adj_factor(
        prices, None, price_basis="raw_with_adj_factor"
    )
    assert out is not None and len(out) == 2
    by_code = {str(r["security_code"]): r for _, r in out.iterrows()}
    assert by_code["510880.SH"]["action_type"] == "cash_dividend"
    assert abs(float(by_code["510880.SH"]["cash_per_share"]) - 3.0 * (1.0 - 1.0 / 1.035)) < 1e-6
    assert by_code["513100.SH"]["action_type"] == "split"
    assert abs(float(by_code["513100.SH"]["split_ratio"]) - 5.0) < 1e-9
