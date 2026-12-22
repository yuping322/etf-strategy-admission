"""Unit tests for Gate G1: causal index total-return splicing and stress windows."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.data.splice import (
    FLAG_LISTING_BIAS_ALERT,
    FLAG_PROXY_UNVERIFIED,
    SpliceConfig,
    build_spliced_price_panel,
    evaluate_g1_splice_stress,
)


def test_causal_backward_ratio_splice_math_and_drag() -> None:
    idx_dates = pd.bdate_range("2016-10-31", "2016-11-10")
    # Constant +1% daily index return
    idx_close = 1000.0 * (1.01 ** np.arange(len(idx_dates)))
    index_prices = pd.DataFrame(
        {
            "trade_date": idx_dates,
            "security_code": "000852.SH",
            "open": idx_close,
            "high": idx_close * 1.005,
            "low": idx_close * 0.995,
            "close": idx_close,
        }
    )

    listing_date = pd.Timestamp("2016-11-04")
    etf_dates = idx_dates[idx_dates >= listing_date]
    etf_prices = pd.DataFrame(
        {
            "trade_date": etf_dates,
            "security_code": "512100.SH",
            "open": 2.0,
            "high": 2.02,
            "low": 1.98,
            "close": 2.0 * (1.005 ** np.arange(len(etf_dates))),
            "amount": 1e7,
        }
    )

    meta = {
        "512100.SH": {
            "listing_date": "2016-11-04",
            "product_type": "domestic_equity",
            "tracking_index": {"code": "000852.SH"},
        }
    }
    cfg = SpliceConfig(annual_drag_bps={"domestic_equity": 60.0})
    panel, receipt = build_spliced_price_panel(etf_prices, index_prices, meta, config=cfg)

    assert receipt["status"] == "PASS"
    assert "512100.SH" in receipt["spliced_symbols"]
    assert receipt["proxy_unverified"] == []

    sym_panel = panel[panel["security_code"] == "512100.SH"].sort_values("trade_date")
    pre = sym_panel[sym_panel["trade_date"] < listing_date]
    post = sym_panel[sym_panel["trade_date"] >= listing_date]
    assert len(pre) == 4
    assert pre["is_spliced"].all()
    assert (~post["is_spliced"]).all()

    # Verify exact single-step backward drag math: P_t / P_{t-1} - 1 == 0.01 - 60/10000/252
    daily_drag = 60.0 / 10000.0 / 252.0
    expected_ret = 0.01 - daily_drag
    anchor_close = float(post.iloc[0]["close"])
    prev_close = float(pre.iloc[-1]["close"])
    assert (anchor_close / prev_close - 1.0) == pytest.approx(expected_ret, rel=1e-9)

    # No-lookahead property: perturbing post-listing ETF prices after listing_date
    # must NOT alter pre-listing synthetic returns.
    etf_perturbed = etf_prices.copy()
    etf_perturbed.loc[etf_perturbed["trade_date"] > listing_date, "close"] *= 3.0
    panel2, _ = build_spliced_price_panel(etf_perturbed, index_prices, meta, config=cfg)
    pre2 = panel2[(panel2["security_code"] == "512100.SH") & (panel2["trade_date"] < listing_date)]
    np.testing.assert_allclose(pre["close"].to_numpy(), pre2["close"].to_numpy(), rtol=1e-12)


def test_late_listed_etf_missing_proxy_triggers_proxy_unverified() -> None:
    early_dates = pd.bdate_range("2015-01-05", "2017-01-10")
    late_dates = pd.bdate_range("2016-11-04", "2017-01-10")
    etf_prices = pd.concat(
        [
            pd.DataFrame({"trade_date": early_dates, "security_code": "510300.SH", "close": 3.0}),
            pd.DataFrame({"trade_date": late_dates, "security_code": "512100.SH", "close": 2.0}),
        ],
        ignore_index=True,
    )
    meta = {
        "510300.SH": {"listing_date": "2012-05-28", "product_type": "domestic_equity"},
        "512100.SH": {"listing_date": "2016-11-04", "product_type": "domestic_equity"},
    }
    _, receipt = build_spliced_price_panel(
        etf_prices, pd.DataFrame(columns=["trade_date", "security_code", "close"]), meta
    )

    assert receipt["status"] == "WATCH"
    assert FLAG_PROXY_UNVERIFIED in receipt["flags"]
    assert "512100.SH" in receipt["proxy_unverified"]


def test_2015_crash_blindspot_triggers_listing_bias_and_reject() -> None:
    dates = pd.bdate_range("2015-01-05", "2024-03-01")
    rets = np.full(len(dates), 0.0004, dtype=float)
    crash_2015 = (dates >= pd.Timestamp("2015-06-12")) & (dates <= pd.Timestamp("2016-01-29"))
    rets[crash_2015] = -0.0045  # ~-50% crash during 2015 window

    spliced_daily = pd.DataFrame({"trade_date": dates, "net_return": rets})
    post_2016 = dates >= pd.Timestamp("2016-11-04")
    etf_only_daily = pd.DataFrame({"trade_date": dates[post_2016], "net_return": rets[post_2016]})

    result = evaluate_g1_splice_stress(
        spliced_daily=spliced_daily,
        etf_only_daily=etf_only_daily,
        strategy_profile="offensive",
        proxy_receipt={"status": "PASS", "flags": [], "proxy_unverified": []},
    )

    assert result["status"] == "REJECT"
    assert FLAG_LISTING_BIAS_ALERT in result["flags"]
    assert "STRESS_BREACH:crash_2015" in result["flags"]
    assert result["windows"]["crash_2015"]["status"] == "REJECT"


def test_clean_strategy_passes_all_four_stress_windows() -> None:
    dates = pd.bdate_range("2015-01-05", "2024-03-01")
    rng = np.random.default_rng(7)
    rets = rng.normal(0.0003, 0.0025, size=len(dates))
    spliced_daily = pd.DataFrame({"trade_date": dates, "net_return": rets})

    result = evaluate_g1_splice_stress(
        spliced_daily=spliced_daily,
        etf_only_daily=spliced_daily,
        strategy_profile="defensive",
        proxy_receipt={"status": "PASS", "flags": [], "proxy_unverified": []},
    )

    assert result["status"] == "PASS"
    assert result["flags"] == []
    for win_id in ("crash_2015", "bear_2018", "dual_2022", "micro_2024"):
        assert result["windows"][win_id]["status"] == "PASS"


def test_spliced_panel_passes_validate_price_panel_contract() -> None:
    from etf_strategy_admission.data.contracts import validate_price_panel

    idx_dates = pd.bdate_range("2016-10-31", "2016-11-10")
    idx_close = 1000.0 * (1.005 ** np.arange(len(idx_dates)))
    index_prices = pd.DataFrame(
        {"trade_date": idx_dates, "security_code": "000852.SH", "close": idx_close}
    )
    etf_dates = idx_dates[idx_dates >= pd.Timestamp("2016-11-04")]
    etf_prices = pd.DataFrame(
        {
            "trade_date": etf_dates,
            "security_code": "512100.SH",
            "open": 2.0,
            "high": 2.05,
            "low": 1.95,
            "close": 2.0 * (1.002 ** np.arange(len(etf_dates))),
            "amount": 5e7,
            "volume": 2.5e7,
            "adj_factor": 1.25,
            "known_at": pd.to_datetime(etf_dates).tz_localize("Asia/Shanghai")
            + pd.Timedelta(hours=15, minutes=5),
        }
    )
    meta = {
        "512100.SH": {
            "listing_date": "2016-11-04",
            "product_type": "domestic_equity",
            "proxy_index_code": "000852.SH",
        }
    }
    panel, receipt = build_spliced_price_panel(etf_prices, index_prices, meta)
    assert receipt["status"] == "PASS"
    validate_price_panel(panel.drop(columns=["is_spliced"]))
    spliced_rows = panel[panel["is_spliced"]]
    assert np.allclose(spliced_rows["adj_factor"].to_numpy(dtype=float), 1.25)
    assert (spliced_rows["amount"] > 0).all()
    assert spliced_rows["known_at"].notna().all()


def test_anchor_gap_handling_and_dr007_annualized_rate_pct() -> None:
    # Gap of 2 days (<= 5): keep proxy dates[-1]
    idx_dates = pd.bdate_range("2016-10-28", "2016-11-02")
    index_prices = pd.DataFrame(
        {"trade_date": idx_dates, "security_code": "000852.SH", "close": 1000.0}
    )
    etf_dates = pd.bdate_range("2016-11-04", "2016-11-10")
    etf_prices = pd.DataFrame({"trade_date": etf_dates, "security_code": "512100.SH", "close": 2.0})
    meta = {
        "512100.SH": {
            "listing_date": "2016-11-04",
            "product_type": "domestic_equity",
            "proxy_index_code": "000852.SH",
        }
    }
    panel_gap_ok, receipt_ok = build_spliced_price_panel(etf_prices, index_prices, meta)
    assert receipt_ok["symbols"]["512100.SH"]["status"] == "SPLICED"
    assert pd.Timestamp("2016-11-02") in set(panel_gap_ok["trade_date"])

    # Gap > 5 days: fail closed to PROXY_UNVERIFIED
    stale_idx = pd.DataFrame(
        {
            "trade_date": pd.bdate_range("2016-10-10", "2016-10-20"),
            "security_code": "000852.SH",
            "close": 1000.0,
        }
    )
    _, receipt_stale = build_spliced_price_panel(etf_prices, stale_idx, meta)
    assert receipt_stale["status"] == "WATCH"
    assert FLAG_PROXY_UNVERIFIED in receipt_stale["flags"]

    # DR007 annualized rate % (e.g. 2.52% annualized -> 0.0001 daily gross return)
    dr_dates = pd.bdate_range("2016-11-01", "2016-11-04")
    dr_df = pd.DataFrame({"trade_date": dr_dates, "security_code": "DR007", "close": 2.52})
    mmf_df = pd.DataFrame(
        {
            "trade_date": pd.bdate_range("2016-11-04", "2016-11-08"),
            "security_code": "511880.SH",
            "close": 100.0,
        }
    )
    mmf_meta = {
        "511880.SH": {
            "listing_date": "2016-11-04",
            "proxy_index_code": "DR007",
            "proxy_series_type": "annualized_rate_pct",
            "annual_drag_bps": 0.0,
        }
    }
    mmf_panel, mmf_receipt = build_spliced_price_panel(mmf_df, dr_df, mmf_meta)
    assert mmf_receipt["symbols"]["511880.SH"]["status"] == "SPLICED"
    pre_mmf = mmf_panel[mmf_panel["is_spliced"]].sort_values("trade_date")
    step_ret = (
        float(mmf_panel[~mmf_panel["is_spliced"]].sort_values("trade_date").iloc[0]["close"])
        / float(pre_mmf.iloc[-1]["close"])
        - 1.0
    )
    assert step_ret == pytest.approx(2.52 / 100.0 / 252.0, rel=1e-9)


def test_g1_fail_closed_on_empty_missing_windows_wipeout_and_inf() -> None:
    empty_res = evaluate_g1_splice_stress(
        spliced_daily=pd.DataFrame(columns=["trade_date", "net_return"]),
        etf_only_daily=None,
        strategy_profile="defensive",
        proxy_receipt={},
    )
    assert empty_res["status"] == "WATCH"
    assert "EMPTY_SPLICED_EQUITY" in empty_res["flags"]

    short_dates = pd.bdate_range("2024-05-01", periods=20)
    short_res = evaluate_g1_splice_stress(
        spliced_daily=pd.DataFrame({"trade_date": short_dates, "net_return": 0.0002}),
        etf_only_daily=None,
        strategy_profile="defensive",
        proxy_receipt={},
    )
    assert short_res["status"] == "WATCH"
    assert any(str(f).startswith("STRESS_WINDOW_MISSING:") for f in short_res["flags"])

    dates = pd.bdate_range("2015-01-05", "2024-03-01")
    eq = np.ones(len(dates), dtype=float)
    eq[dates == pd.Timestamp("2015-08-03")] = 0.0
    wipeout_res = evaluate_g1_splice_stress(
        spliced_daily=pd.DataFrame({"trade_date": dates, "equity": eq}),
        etf_only_daily=None,
        strategy_profile="offensive",
        proxy_receipt={},
    )
    assert wipeout_res["status"] == "REJECT"
    assert wipeout_res["metrics"]["spliced_mdd"] == pytest.approx(-1.0)
    assert wipeout_res["windows"]["crash_2015"]["mdd"] == pytest.approx(-1.0)

    inf_eq = np.ones(len(dates), dtype=float)
    inf_eq[10] = np.inf
    inf_res = evaluate_g1_splice_stress(
        spliced_daily=pd.DataFrame({"trade_date": dates, "equity": inf_eq}),
        etf_only_daily=None,
        strategy_profile="defensive",
        proxy_receipt={},
    )
    assert inf_res["status"] == "BLOCKED"
    assert "NON_FINITE_EQUITY" in inf_res["flags"]
