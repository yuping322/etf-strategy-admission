"""Unit and contract tests for strategies admitted from analysis_v2 audit.

Covers:
1. etf_lowvol_trend_beta (v1: lowvol_trend_v1 & lowvol_trend_exfi_v1)
2. etf_dual_ma_gated (v1: dual_ma_bond_park_v1)
3. etf_usd_trend_gated (v1: usd_trend_gated_v1)
4. etf_momentum_rsrs (dampened_rsrs_v2 profile)
5. etf_epo_lowcorr (r2_monthly_v2 profile)
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.runner_support import fixture_registry
from etf_strategy_admission.strategy_api import StrategyRequest
from tests.strategy_lab_support import strategy_bundle_dir

pytestmark = pytest.mark.requires_strategy_lab


def _load_strategy_module(rel_path: str, mod_name: str):
    root = Path(__file__).parents[2]
    spec = importlib.util.spec_from_file_location(mod_name, root / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_universe(codes_sleeves: list[tuple[str, str]]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "security_code": code,
                "listing_date": pd.Timestamp("2015-01-01"),
                "delisting_date": pd.NaT,
                "asset_type": "ETF",
                "sleeve": sleeve,
                "tracking_index_id": f"IDX_{code}",
                "clone_group_id": f"CG_{code}",
            }
            for code, sleeve in codes_sleeves
        ]
    )


def _make_prices(dates: pd.DatetimeIndex, curves: dict[str, np.ndarray]) -> pd.DataFrame:
    rows = []
    for code, vals in curves.items():
        for dt, px in zip(dates, vals, strict=True):
            rows.append(
                {
                    "trade_date": dt,
                    "security_code": code,
                    "open": float(px),
                    "high": float(px * 1.01),
                    "low": float(px * 0.99),
                    "close": float(px),
                    "amount": 1e8,
                }
            )
    return pd.DataFrame(rows)


def _make_request(
    *,
    strategy_id: str,
    signal_config: dict,
    universe: pd.DataFrame,
    prices: pd.DataFrame,
    extra_datasets: dict[str, pd.DataFrame] | None = None,
    as_of: str = "2025-06-30",
    max_single: float = 1.0,
) -> StrategyRequest:
    extras = dict(extra_datasets or {})

    def _dataset(name: str) -> pd.DataFrame:
        if name in extras:
            return extras[name].copy()
        raise KeyError(name)

    data = SimpleNamespace(
        universe=lambda: universe.copy(),
        history=lambda codes, fields=None: prices[prices["security_code"].isin(list(codes))].copy(),
        dataset=_dataset,
    )
    as_of_ts = pd.Timestamp(as_of)
    runtime = SimpleNamespace(
        strategy_id=strategy_id,
        strategy_version="v1",
        profile_id="test",
        runtime_spec_hash="test_hash",
        max_single_etf_weight=max_single,
        max_sleeve_weight=1.0,
        signal_config=signal_config,
        risk_budget={},
        rebalance_config={"frequency": "monthly"},
    )
    context = SimpleNamespace(
        as_of_date=as_of_ts.date(),
        effective_from=(as_of_ts + pd.Timedelta(days=1)).date(),
        known_cutoff=pd.Timestamp(f"{as_of} 15:00:00+08:00"),
        decision_at=pd.Timestamp(f"{as_of} 15:05:00+08:00"),
        data_snapshot_id="test_snap",
        decision_time="T_close",
        run_id="test_run",
        mode="backtest",
    )
    return SimpleNamespace(data=data, runtime=runtime, context=context)  # type: ignore[return-value]


def test_all_new_strategies_registered_in_fixture_registry() -> None:
    root = Path(__file__).parents[2]
    ids = {item.strategy_id for item in fixture_registry(root).list()}
    assert "etf_lowvol_trend_beta" in ids
    assert "etf_dual_ma_gated" in ids
    assert "etf_usd_trend_gated" in ids


def test_lowvol_trend_beta_signed_r2_penalizes_downtrend_and_drops_unlisted() -> None:
    mod = _load_strategy_module(
        str(strategy_bundle_dir("etf_lowvol_trend_beta") / "etf_lowvol_trend_beta.py"),
        "etf_lowvol_trend_beta_test",
    )
    dates = pd.bdate_range("2025-01-02", periods=40)
    t = np.arange(40, dtype=float)
    uni = _make_universe(
        [
            ("510300.SH", "broad_style"),  # smooth uptrend
            ("510500.SH", "broad_style"),  # smooth downtrend (must be penalized!)
            ("511010.SH", "defensive"),  # low-vol slight uptrend
            ("518880.SH", "diversifier"),  # choppy uptrend
            ("588000.SH", "broad_style"),  # unlisted (no prices -> must be dropped!)
        ]
    )
    prices = _make_prices(
        dates,
        {
            "510300.SH": 1.0 * np.exp(0.004 * t + 0.003 * np.sin(t)),
            "510500.SH": 1.0 * np.exp(-0.004 * t + 0.008 * np.cos(t)),
            "511010.SH": 1.0 * np.exp(0.0005 * t + 0.0005 * np.sin(t)),
            "518880.SH": 1.0 * np.exp(0.003 * t + 0.02 * np.sin(t)),
        },
    )
    req = _make_request(
        strategy_id="etf_lowvol_trend_beta",
        signal_config={"lookback_days": 20, "top_n": 2, "vol_weight": 0.5, "trend_weight": 0.5},
        universe=uni,
        prices=prices,
        as_of=str(dates[-1].date()),
    )
    res = mod.generate_intent(req)
    assert res.status == "READY"
    held = set(res.intents["security_code"].astype(str))
    assert "588000.SH" not in held
    assert "510500.SH" not in held
    assert "510300.SH" in held

    req_exfi = _make_request(
        strategy_id="etf_lowvol_trend_beta",
        signal_config={
            "lookback_days": 20,
            "top_n": 2,
            "vol_weight": 0.5,
            "trend_weight": 0.5,
            "exclude_defensive_sleeves": True,
        },
        universe=uni,
        prices=prices,
        as_of=str(dates[-1].date()),
    )
    res_exfi = mod.generate_intent(req_exfi)
    assert "511010.SH" not in set(res_exfi.intents["security_code"].astype(str))


def test_dual_ma_gated_switches_between_risk_on_and_bond_parking() -> None:
    mod = _load_strategy_module(
        str(strategy_bundle_dir("etf_dual_ma_gated") / "etf_dual_ma_gated.py"),
        "etf_dual_ma_gated_test",
    )
    dates = pd.bdate_range("2025-01-02", periods=80)
    t = np.arange(80, dtype=float)
    uni = _make_universe(
        [
            ("510300.SH", "broad_style"),
            ("510500.SH", "broad_style"),
            ("511010.SH", "defensive"),
        ]
    )
    idx_down = pd.DataFrame(
        {
            "trade_date": dates,
            "security_code": "000300.SH",
            "high": 4000.0 * np.exp(-0.003 * t) * 1.01,
            "low": 4000.0 * np.exp(-0.003 * t) * 0.99,
            "close": 4000.0 * np.exp(-0.003 * t),
        }
    )
    prices = _make_prices(
        dates,
        {
            "510300.SH": 4.0 * np.exp(-0.003 * t),
            "510500.SH": 5.0 * np.exp(-0.002 * t),
            "511010.SH": 100.0 * np.exp(0.0002 * t),
        },
    )
    req_off = _make_request(
        strategy_id="etf_dual_ma_gated",
        signal_config={
            "momentum_window": 20,
            "fast_ma_window": 20,
            "slow_ma_window": 60,
            "top_n": 2,
            "reference_security": "000300.SH",
            "defensive_parking_code": "511010.SH",
        },
        universe=uni,
        prices=prices,
        extra_datasets={"index_market_daily": idx_down},
        as_of=str(dates[-1].date()),
    )
    res_off = mod.generate_intent(req_off)
    assert res_off.status == "READY"
    assert res_off.intents["security_code"].astype(str).tolist() == ["511010.SH"]

    idx_up = pd.DataFrame(
        {
            "trade_date": dates,
            "security_code": "000300.SH",
            "high": 4000.0 * np.exp(0.003 * t) * 1.01,
            "low": 4000.0 * np.exp(0.003 * t) * 0.99,
            "close": 4000.0 * np.exp(0.003 * t),
        }
    )
    req_on = _make_request(
        strategy_id="etf_dual_ma_gated",
        signal_config={
            "momentum_window": 20,
            "fast_ma_window": 20,
            "slow_ma_window": 60,
            "top_n": 2,
            "reference_security": "000300.SH",
            "defensive_parking_code": "511010.SH",
        },
        universe=uni,
        prices=prices,
        extra_datasets={"index_market_daily": idx_up},
        as_of=str(dates[-1].date()),
    )
    res_on = mod.generate_intent(req_on)
    assert res_on.status == "READY"
    assert len(res_on.intents) == 2


def test_usd_trend_gated_blocks_missing_fx_and_parks_on_usd_strength() -> None:
    mod = _load_strategy_module(
        str(strategy_bundle_dir("etf_usd_trend_gated") / "etf_usd_trend_gated.py"),
        "etf_usd_trend_gated_test",
    )
    dates = pd.bdate_range("2025-01-02", periods=100)
    t = np.arange(100, dtype=float)
    uni = _make_universe(
        [
            ("510300.SH", "broad_style"),
            ("510500.SH", "broad_style"),
            ("511010.SH", "defensive"),
        ]
    )
    prices = _make_prices(
        dates,
        {
            "510300.SH": 4.0 * np.exp(0.002 * t),
            "510500.SH": 5.0 * np.exp(0.001 * t),
            "511010.SH": 100.0 * np.exp(0.0002 * t),
        },
    )
    req_missing = _make_request(
        strategy_id="etf_usd_trend_gated",
        signal_config={
            "momentum_window": 20,
            "fx_trend_window": 20,
            "fx_zscore_window": 40,
            "fx_zscore_min_periods": 20,
            "zscore_threshold": 0.5,
            "defensive_parking_code": "511010.SH",
        },
        universe=uni,
        prices=prices,
        as_of=str(dates[-1].date()),
    )
    res_missing = mod.generate_intent(req_missing)
    assert res_missing.status == "DATA_BLOCKED"

    usdcny = 7.0 + 0.001 * np.sin(t) + np.where(t > 75, 0.02 * (t - 75), 0.0)
    fx_df = pd.DataFrame({"trade_date": dates, "usdcny": usdcny})
    req_off = _make_request(
        strategy_id="etf_usd_trend_gated",
        signal_config={
            "momentum_window": 20,
            "fx_trend_window": 20,
            "fx_zscore_window": 40,
            "fx_zscore_min_periods": 20,
            "zscore_threshold": 0.5,
            "defensive_parking_code": "511010.SH",
        },
        universe=uni,
        prices=prices,
        extra_datasets={"macro_fx_usdcny": fx_df},
        as_of=str(dates[-1].date()),
    )
    res_off = mod.generate_intent(req_off)
    assert res_off.status == "READY"
    assert res_off.intents["security_code"].astype(str).tolist() == ["511010.SH"]


def test_dampened_rsrs_v2_and_r2_epo_monthly_v2_profiles_execute_cleanly() -> None:
    rsrs_mod = _load_strategy_module(
        str(strategy_bundle_dir("etf_momentum_rsrs") / "etf_momentum_rsrs.py"),
        "etf_momentum_rsrs_v2_test",
    )
    epo_mod = _load_strategy_module(
        str(strategy_bundle_dir("etf_epo_lowcorr") / "etf_epo_lowcorr.py"),
        "etf_epo_lowcorr_v2_test",
    )
    dates = pd.bdate_range("2024-01-02", periods=150)
    t = np.arange(150, dtype=float)
    uni = _make_universe(
        [
            ("510300.SH", "broad_style"),
            ("510500.SH", "broad_style"),
            ("159915.SZ", "broad_style"),
            ("511010.SH", "defensive"),
        ]
    )
    prices = _make_prices(
        dates,
        {
            "510300.SH": 4.0 * np.exp(0.002 * t + 0.005 * np.sin(t)),
            "510500.SH": 5.0 * np.exp(0.003 * t + 0.006 * np.cos(t)),
            "159915.SZ": 2.0 * np.exp(0.001 * t + 0.007 * np.sin(0.5 * t)),
            "511010.SH": 100.0 * np.exp(0.0001 * t),
        },
    )
    idx_rows = []
    for idx_code, drift in [("000300.SH", 0.002), ("000905.SH", 0.003), ("399006.SZ", 0.001)]:
        base = 3000.0 * np.exp(drift * t)
        for i, dt in enumerate(dates):
            idx_rows.append(
                {
                    "trade_date": dt,
                    "security_code": idx_code,
                    "low": float(base[i] * 0.99),
                    "high": float(base[i] * (1.01 + 0.002 * (i / 150.0))),
                    "close": float(base[i]),
                }
            )
    idx_df = pd.DataFrame(idx_rows)

    req_rsrs = _make_request(
        strategy_id="etf_momentum_rsrs",
        signal_config={
            "implementation": "dampened_rsrs_v2",
            "momentum_days": 29,
            "rsrs_window": 18,
            "rsrs_zscore_window": 60,
            "rsrs_min_periods": 30,
            "buy_threshold": 0.7,
            "defensive_parking_code": "511010.SH",
        },
        universe=uni,
        prices=prices,
        extra_datasets={"index_market_daily": idx_df},
        as_of=str(dates[-1].date()),
    )
    res_rsrs = rsrs_mod.generate_intent(req_rsrs)
    assert res_rsrs.status == "READY"
    assert abs(float(res_rsrs.intents["target_weight"].sum()) - 1.0) < 1e-9

    req_epo = _make_request(
        strategy_id="etf_epo_lowcorr",
        signal_config={
            "implementation": "r2_epo_monthly_v2",
            "lookback_days": 25,
            "covariance_window": 60,
            "epo_anchor_weight": 0.6,
            "top_n": 3,
        },
        universe=uni,
        prices=prices,
        as_of=str(dates[-1].date()),
        max_single=0.5,
    )
    res_epo = epo_mod.generate_intent(req_epo)
    assert res_epo.status == "READY"
    assert len(res_epo.intents) >= 2
    assert bool((res_epo.intents["target_weight"] <= 0.5 + 1e-9).all())


def test_macro_fx_usdcny_bundle_provider_and_fetcher_failover(tmp_path: Path, monkeypatch) -> None:
    """macro_fx_usdcny passes manifest, loads via ParquetETFProvider, and fails over to FRED."""
    import importlib.util

    from etf_strategy_admission.data.bundle import (
        OPTIONAL_TABLES,
        verify_bundle_manifest,
        write_bundle_manifest,
    )
    from etf_strategy_admission.data.contracts import PLATFORM_OPTIONAL_DATASETS
    from etf_strategy_admission.data.parquet_provider import ParquetETFProvider

    assert "macro_fx_usdcny" in OPTIONAL_TABLES
    assert "macro_fx_usdcny" in PLATFORM_OPTIONAL_DATASETS

    repo_root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "fetch_macro_datasets_akshare",
        repo_root / "scripts" / "fetch_macro_datasets_akshare.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # 1. SAFE per-100-USD scaling + strict PIT known_at
    raw_safe = pd.DataFrame(
        {
            "trade_date": ["2024-01-02", "2024-01-03", "2024-01-03"],
            "usdcny": [708.50, 709.10, 709.80],
        }
    )
    norm_safe = mod._normalize_usdcny_frame(raw_safe, start_ts=pd.Timestamp("2024-01-02"))
    assert len(norm_safe) == 2
    assert abs(float(norm_safe.iloc[0]["usdcny"]) - 7.085) < 1e-6
    assert abs(float(norm_safe.iloc[1]["usdcny"]) - 7.098) < 1e-6
    assert pd.Timestamp(norm_safe.iloc[0]["known_at"]) == pd.Timestamp("2024-01-03 08:00:00+08:00")

    # 2. Automatic failover from AkShare SAFE to FRED DEXCHUS
    def _boom():
        raise RuntimeError("simulated akshare outage")

    def _mock_fred():
        return pd.DataFrame(
            {
                "trade_date": ["2024-01-02", "2024-01-03"],
                "usdcny": [7.141, 7.152],
            }
        )

    monkeypatch.setattr(mod, "_fetch_usdcny_akshare_safe", _boom)
    monkeypatch.setattr(mod, "_fetch_usdcny_fred_dexchus", _mock_fred)
    fx_df = mod.fetch_macro_fx_usdcny(start_date="20240101", source="auto")
    assert len(fx_df) == 2
    assert abs(float(fx_df.iloc[-1]["usdcny"]) - 7.152) < 1e-6

    # 3. Bundle manifest + ParquetETFProvider end-to-end
    instruments = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2012-05-28",
                "asset_type": "etf",
                "product_type": "domestic_equity",
                "currency": "CNY",
                "sleeve": "a_broad",
                "tracking_index_id": "csi300",
                "clone_group_id": "csi300",
                "settlement_cycle": "T+1",
                "cross_border": False,
                "cash_equivalent": False,
            }
        ]
    )
    dates = pd.to_datetime(["2024-01-02", "2024-01-03"])
    prices = pd.DataFrame(
        {
            "trade_date": dates,
            "security_code": "510300.SH",
            "open": [3.50, 3.52],
            "high": [3.55, 3.56],
            "low": [3.48, 3.50],
            "close": [3.52, 3.54],
            "volume": [100000.0, 100000.0],
            "amount": [350000.0, 350000.0],
            "adj_factor": [1.0, 1.0],
            "paused": [False, False],
        }
    )
    instruments.to_parquet(tmp_path / "instrument_master.parquet", index=False)
    prices.to_parquet(tmp_path / "etf_market_daily.parquet", index=False)
    fx_df.to_parquet(tmp_path / "macro_fx_usdcny.parquet", index=False)

    write_bundle_manifest(tmp_path, source_provider="test", price_basis="raw_with_adj_factor")
    receipt = verify_bundle_manifest(tmp_path)
    assert receipt["status"] == "PASS", receipt

    provider = ParquetETFProvider(tmp_path, require_manifest=True)
    loaded_fx = provider.dataset("macro_fx_usdcny", "2024-01-01", "2024-01-10")
    assert loaded_fx is not None and len(loaded_fx) == 2


def test_combo_j_and_k_configs_and_release_integrity() -> None:
    """COMBO J and COMBO K policies/daily-paper configs must be valid and registered."""
    import importlib.util

    import yaml

    repo_root = Path(__file__).resolve().parents[2]
    for combo in ("combo_j", "combo_k"):
        pol = yaml.safe_load(
            (repo_root / "config" / f"portfolio_policy_{combo}.yaml").read_text(encoding="utf-8")
        )
        dp = yaml.safe_load(
            (repo_root / "config" / f"daily_paper_{combo}.yaml").read_text(encoding="utf-8")
        )
        assert pol["schema_version"] == "portfolio_policy/1.0"
        assert dp["schema_version"] == "etf_daily_paper/1.0"
        assert dp["portfolio_policy"] == f"portfolio_policy_{combo}.yaml"
        pol_w = sum(float(s["weight"]) for s in pol["strategy_weights"])
        dp_w = sum(float(s["allocation"]) for s in dp["strategies"])
        assert abs(pol_w - 1.0) < 1e-6, f"{combo} policy weights sum to {pol_w}"
        assert abs(dp_w - 1.0) < 1e-6, f"{combo} daily_paper allocations sum to {dp_w}"

    spec = importlib.util.spec_from_file_location(
        "release_integrity", repo_root / "tools" / "release_integrity.py"
    )
    assert spec is not None and spec.loader is not None
    ri = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ri)
    cfg_names = {item[0] for item in ri.CONFIG_SCHEMA_SPECS}
    assert "portfolio_policy_combo_j.yaml" in cfg_names
    assert "portfolio_policy_combo_k.yaml" in cfg_names
