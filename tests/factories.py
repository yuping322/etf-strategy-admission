from __future__ import annotations

import importlib.util
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd

from etf_strategy_admission.cards import load_card
from etf_strategy_admission.data.bundle import write_bundle_manifest
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.profiles import load_profile
from etf_strategy_admission.runner_support import fixture_registry
from etf_strategy_admission.runtime_spec import build_runtime_spec
from etf_strategy_admission.strategy_api import DecisionContext, StrategyRequest

REPO_ROOT = Path(__file__).resolve().parents[1]

DEFAULT_TEST_CODES: tuple[str, ...] = (
    "510300.SH",
    "510500.SH",
    "513100.SH",
    "518880.SH",
    "511010.SH",
)


def load_strategy_module(
    rel_path: str | Path,
    mod_name: str,
    *,
    repo_root: Path = REPO_ROOT,
) -> ModuleType:
    """Dynamically load a strategy Python module from a repo-relative path."""
    path = Path(rel_path)
    full_path = path if path.is_absolute() else repo_root / path
    spec = importlib.util.spec_from_file_location(mod_name, full_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {full_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _infer_sleeve(code: str) -> str:
    if code.startswith("511"):
        return "defensive"
    if code.startswith(("518", "51017")):
        return "commodity"
    if code.startswith(("513", "159920")):
        return "diversifier"
    return "broad_style"


def build_synthetic_bundle(
    root: Path,
    *,
    dates: pd.DatetimeIndex,
    codes: Sequence[str] = DEFAULT_TEST_CODES,
    seed: int = 20261218,
    bundle_id: str = "synthetic_test_bundle",
    price_basis: str = "raw_with_adj_factor",
    include_macro: bool = False,
    include_val: bool = False,
    include_option: bool = False,
) -> Path:
    """Write a deterministic synthetic Parquet bundle and manifest under ``root``."""
    root.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)

    inst_rows: list[dict[str, Any]] = []
    for i, code in enumerate(codes):
        inst_rows.append(
            {
                "security_code": code,
                "listing_date": "2015-01-01",
                "delisting_date": pd.NaT,
                "asset_type": "etf",
                "sleeve": _infer_sleeve(code),
                "tracking_index_id": f"IDX_{i}",
                "clone_group_id": f"CG_{code}",
                "settlement_cycle": "T+0" if code.startswith(("511", "518", "513")) else "T+1",
                "cross_border": code.startswith(("513", "159920")),
                "cash_equivalent": False,
                "product_type": "bond" if code.startswith("511") else "domestic_equity",
                "effective_from": pd.Timestamp("2015-01-01"),
                "effective_to": pd.Timestamp("2099-12-31"),
            }
        )
    pd.DataFrame(inst_rows).to_parquet(root / "instrument_master.parquet", index=False)

    mkt_rows: list[dict[str, Any]] = []
    for code in codes:
        drift, vol = (0.00012, 0.0011) if code.startswith("511") else (0.0005, 0.011)
        rets = drift + rng.normal(0.0, vol, size=len(dates))
        closes = 10.0 * np.cumprod(1.0 + rets)
        for j, dt in enumerate(dates):
            close = float(max(0.5, closes[j]))
            open_px = float(max(0.5, closes[j - 1])) if j > 0 else close
            mkt_rows.append(
                {
                    "trade_date": dt,
                    "security_code": code,
                    "open": open_px,
                    "high": max(open_px, close) * 1.005,
                    "low": min(open_px, close) * 0.995,
                    "close": close,
                    "volume": 1_000_000.0,
                    "amount": 100_000_000.0,
                    "adj_factor": 1.0,
                    "paused": False,
                    "known_at": pd.Timestamp(f"{dt.date().isoformat()} 16:00:00+08:00"),
                }
            )
    pd.DataFrame(mkt_rows).to_parquet(root / "etf_market_daily.parquet", index=False)

    if include_macro:
        macro_rows = [
            {
                "trade_date": dt,
                "cn_10y": float(2.4 + 0.2 * np.sin(j / 25.0)),
                "cn_2y": float(1.8 + 0.1 * np.cos(j / 25.0)),
                "cn_10y_2y_spread": float(0.6 + 0.2 * np.sin(j / 25.0) - 0.1 * np.cos(j / 25.0)),
                "us_10y": float(4.1 + 0.15 * np.sin(j / 30.0)),
                "usd_cnh": float(7.15 + 0.08 * np.sin(j / 20.0)),
                "shibor_3m": float(2.1 - 0.001 * j),
                "known_at": pd.Timestamp(f"{dt.date().isoformat()} 22:00:00+08:00"),
            }
            for j, dt in enumerate(dates)
        ]
        pd.DataFrame(macro_rows).to_parquet(root / "macro_bond_yield.parquet", index=False)

    if include_val:
        val_rows = [
            {
                "trade_date": dt,
                "pe_ttm": float(12.0 + 1.5 * np.sin(j / 30.0)),
                "pb": 1.35,
                "known_at": pd.Timestamp(f"{dt.date().isoformat()} 20:00:00+08:00"),
            }
            for j, dt in enumerate(dates)
        ]
        pd.DataFrame(val_rows).to_parquet(root / "index_valuation.parquet", index=False)

    if include_option:
        opt_rows = [
            {
                "trade_date": dt,
                "underlying_code": "510300.SH",
                "atm_iv": float(0.20 + 0.04 * np.sin(j / 15.0)),
                "skew_25d": float(0.02 + 0.015 * np.cos(j / 15.0)),
                "pcr_oi": float(0.85 + 0.10 * np.sin(j / 20.0)),
                "known_at": pd.Timestamp(f"{dt.date().isoformat()} 16:30:00+08:00"),
            }
            for j, dt in enumerate(dates)
            if j % 5 == 0 or j == len(dates) - 1
        ]
        pd.DataFrame(opt_rows).to_parquet(root / "etf_option_iv_surface.parquet", index=False)

    write_bundle_manifest(root, bundle_id=bundle_id, price_basis=price_basis)
    return root


def make_request(
    *,
    strategy_id: str,
    bundle_dir: Path | None = None,
    profile_id: str = "test",
    strategy_version: str = "v1",
    decision_ts: pd.Timestamp | None = None,
    signal_config: Mapping[str, Any] | None = None,
    universe: pd.DataFrame | None = None,
    prices: pd.DataFrame | None = None,
    extra_datasets: Mapping[str, pd.DataFrame] | None = None,
    max_single: float = 1.0,
    mode: str = "backtest",
    data_snapshot_id: str = "test_snap",
    repo_root: Path = REPO_ROOT,
) -> StrategyRequest:
    """Build a ``StrategyRequest`` from either a Parquet bundle or in-memory frames.

    When ``bundle_dir`` is provided, loads the registered strategy card/profile and
    constructs a real ``StrategyDataView`` filtered at ``decision_ts``.
    Otherwise, builds a lightweight ``SimpleNamespace``-backed request from
    ``universe``, ``prices``, and ``signal_config``.
    """
    if bundle_dir is not None:
        if decision_ts is None:
            raise ValueError("decision_ts is required when bundle_dir is provided")
        registry = fixture_registry(repo_root)
        entry = registry.resolve(strategy_id, strategy_version)
        card = load_card(entry.card_path)
        profile_path = entry.profile_path(profile_id)
        if profile_path is None or not profile_path.exists():
            raise FileNotFoundError(
                f"Profile {profile_id!r} not found for {strategy_id}/{strategy_version}"
            )
        profile = load_profile(
            profile_path,
            strategy_id=strategy_id,
            strategy_version=strategy_version,
            profile_id=profile_id,
        )
        runtime = build_runtime_spec(
            card,
            allocation=1.0,
            profile_id=profile_id,
            mode=mode,
            profile=profile,
            strategy_entrypoint=entry.strategy_entrypoint,
        )
        inst = pd.read_parquet(bundle_dir / "instrument_master.parquet")
        mkt = pd.read_parquet(bundle_dir / "etf_market_daily.parquet")
        mkt = mkt.loc[pd.to_datetime(mkt["trade_date"]) <= decision_ts].copy()

        known_cutoff = pd.Timestamp(f"{decision_ts.date().isoformat()} 16:00:00+08:00")
        cutoff_utc = known_cutoff.tz_convert("UTC")
        opt_frames: dict[str, pd.DataFrame] = {}
        for ds_name in ("macro_bond_yield", "index_valuation", "etf_option_iv_surface"):
            ds_path = bundle_dir / f"{ds_name}.parquet"
            if ds_path.exists():
                df = pd.read_parquet(ds_path)
                df = df.loc[pd.to_datetime(df["trade_date"]) <= decision_ts].copy()
                if "known_at" in df.columns:
                    df = df.loc[pd.to_datetime(df["known_at"], utc=True) <= cutoff_utc].copy()
                opt_frames[ds_name] = df

        decision_dt = datetime(
            decision_ts.year,
            decision_ts.month,
            decision_ts.day,
            15,
            0,
            tzinfo=timezone.utc,
        )
        view = StrategyDataView(
            _price_frame=mkt,
            _instrument_frame=inst,
            as_of=decision_ts,
            known_cutoff=known_cutoff,
            _dataset_frames=opt_frames,
        )
        ctx = DecisionContext(
            run_id=f"test_{strategy_id}",
            as_of_date=decision_ts.date(),
            known_cutoff=decision_dt,
            decision_at=decision_dt,
            effective_from=decision_dt,
            mode=mode,
            data_snapshot_id=data_snapshot_id,
        )
        return StrategyRequest(context=ctx, runtime=runtime, data=view)

    if universe is None or prices is None:
        raise ValueError("universe and prices are required when bundle_dir is None")

    extras = dict(extra_datasets or {})
    as_of_ts = pd.Timestamp(decision_ts) if decision_ts is not None else pd.Timestamp("2025-06-30")
    as_of_str = as_of_ts.date().isoformat()

    def _dataset(name: str) -> pd.DataFrame:
        if name in extras:
            return extras[name].copy()
        raise KeyError(name)

    data = SimpleNamespace(
        universe=lambda: universe.copy(),
        history=lambda codes, fields=None: prices[
            prices["security_code"].isin(list(codes))
        ].copy(),
        dataset=_dataset,
    )
    runtime = SimpleNamespace(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        profile_id=profile_id,
        runtime_spec_hash="test_hash",
        max_single_etf_weight=max_single,
        max_sleeve_weight=1.0,
        signal_config=dict(signal_config or {}),
        risk_budget={},
        rebalance_config={"frequency": "monthly"},
    )
    context = SimpleNamespace(
        as_of_date=as_of_ts.date(),
        effective_from=(as_of_ts + pd.Timedelta(days=1)).date(),
        known_cutoff=pd.Timestamp(f"{as_of_str} 15:00:00+08:00"),
        decision_at=pd.Timestamp(f"{as_of_str} 15:05:00+08:00"),
        data_snapshot_id=data_snapshot_id,
        decision_time="T_close",
        run_id=f"test_{strategy_id}",
        mode=mode,
    )
    return SimpleNamespace(data=data, runtime=runtime, context=context)  # type: ignore[return-value]
