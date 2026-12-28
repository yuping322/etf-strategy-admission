"""Regression tests for Round 8 targeted red-team hardening (R8-01 through R8-11)."""

from __future__ import annotations

import importlib
import subprocess
import warnings
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from etf_strategy_admission.cards import load_card
from etf_strategy_admission.data.bundle import (
    _verify_corporate_action_integrity,
    verify_bundle_manifest,
    write_bundle_manifest,
)
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.intent.validation import validate_intents
from etf_strategy_admission.models import DecisionContext
from etf_strategy_admission.runtime_spec import build_runtime_spec
from etf_strategy_admission.strategy_api import StrategyRequest
from tests.strategy_lab_support import strategy_bundle_dir

REPO_ROOT = Path(__file__).resolve().parents[2]
NEW_STRATS = (
    "etf_cta_donchian",
    "etf_qdii_premium_guard",
    "etf_trend_risk_parity",
    "etf_vol_target_tsmom",
)


def _make_ctx(as_of: pd.Timestamp) -> DecisionContext:
    return DecisionContext(
        run_id="r8_test",
        as_of_date=as_of.date(),
        known_cutoff=as_of + pd.Timedelta(hours=15),
        decision_at=as_of + pd.Timedelta(hours=15),
        effective_from=as_of + pd.Timedelta(days=1, hours=9, minutes=30),
        mode="admission",
        data_snapshot_id="r8_snap",
    )


def _sample_universe() -> pd.DataFrame:
    codes = [
        "510300.SH",
        "510500.SH",
        "513100.SH",
        "513500.SH",
        "518880.SH",
        "511010.SH",
        "511880.SH",
    ]
    return pd.DataFrame(
        {
            "security_code": codes,
            "listing_date": ["2018-01-01"] * len(codes),
            "delisting_date": [None] * len(codes),
            "asset_type": ["etf"] * len(codes),
            "sleeve": [
                "broad_style",
                "broad_style",
                "cross_border",
                "cross_border",
                "commodity",
                "defensive",
                "defensive",
            ],
            "tracking_index_id": ["CSI300", "CSI500", "NDX", "SPX", "GOLD", "BOND", "CASH"],
            "clone_group_id": codes,
        }
    )


def _build_panel(
    mode: str,
) -> tuple[pd.DatetimeIndex, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    dates = pd.bdate_range("2025-01-02", periods=200)
    inst = _sample_universe()
    rng = np.random.default_rng(7)
    rows: list[dict[str, object]] = []
    nav_rows: list[dict[str, object]] = []
    for idx_c, code in enumerate(inst["security_code"].astype(str).tolist()):
        if mode == "bear":
            close = 5.0 * np.exp(np.cumsum(rng.normal(-0.003, 0.01, len(dates))))
        else:
            drift = 0.002 + 0.0005 * idx_c
            close = 2.0 * np.exp(np.cumsum(rng.normal(drift, 0.012, len(dates))))
        if mode == "inf":
            close[-5] = np.inf
        for dt, px in zip(dates, close, strict=True):
            rows.append(
                {
                    "trade_date": dt,
                    "security_code": code,
                    "open": float(px),
                    "high": float(px) * 1.01,
                    "low": float(px) * 0.99,
                    "close": float(px),
                    "amount": 5e7,
                }
            )
            nav_val = float(px) * (1.03 if dt == dates[-3] else 1.0 + rng.normal(0.0, 0.008))
            if mode == "bad_nav":
                nav_val = 0.0 if dt == dates[-3] else -1.0
            nav_rows.append(
                {
                    "trade_date": dt,
                    "security_code": code,
                    "nav": nav_val,
                    "iopv": nav_val,
                }
            )
    return dates, inst, pd.DataFrame(rows), pd.DataFrame(nav_rows)


def test_r8_01_bundle_symlink_escape_is_blocked(tmp_path: Path) -> None:
    root = tmp_path / "bundle"
    root.mkdir()
    outside = tmp_path / "secret.parquet"
    pd.DataFrame(
        {
            "ex_date": ["2026-01-02"],
            "security_code": ["510300.SH"],
            "action_type": ["cash_dividend"],
            "cash_per_share": [0.05],
        }
    ).to_parquet(outside, index=False)
    pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "listing_date": ["2015-01-01"],
            "delisting_date": [None],
            "asset_type": ["etf"],
            "sleeve": ["broad_style"],
            "tracking_index_id": ["CSI300"],
            "clone_group_id": ["510300.SH"],
        }
    ).to_parquet(root / "instrument_master.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": pd.to_datetime(["2026-01-02", "2026-01-05"]),
            "security_code": ["510300.SH", "510300.SH"],
            "open": [4.0, 4.0],
            "close": [4.0, 4.0],
            "amount": [1e7, 1e7],
            "adj_factor": [1.0, 1.0],
            "known_at": [
                pd.Timestamp("2026-01-02 20:30", tz="Asia/Shanghai"),
                pd.Timestamp("2026-01-05 20:30", tz="Asia/Shanghai"),
            ],
        }
    ).to_parquet(root / "etf_market_daily.parquet", index=False)
    (root / "corporate_actions.parquet").symlink_to(outside)

    write_bundle_manifest(
        root,
        source_provider="test",
        source_version="1",
        price_basis="raw_with_adj_factor",
    )
    ver = verify_bundle_manifest(root)
    assert ver["status"] == "BLOCK"
    assert any("bundle_symlink_escape" in issue for issue in ver["issues"])


@pytest.mark.parametrize("sid", NEW_STRATS)
@pytest.mark.parametrize("mode", ["bull", "bear"])
@pytest.mark.requires_strategy_lab
def test_r8_02_03_novel_strategies_respect_max_sleeve_weight(sid: str, mode: str) -> None:
    dates, inst, px, nav = _build_panel(mode)
    as_of = dates[-1]
    ctx = _make_ctx(as_of)
    card = load_card(strategy_bundle_dir(sid) / "strategy.yaml")
    rt = replace(
        build_runtime_spec(card, allocation=1.0, profile_id="default", mode="admission"),
        max_single_etf_weight=0.25,
        max_sleeve_weight=0.35,
    )
    mod = importlib.import_module(f"etf_strategy_lab.strategies.{sid}.{sid}")
    view = StrategyDataView(
        px, inst, as_of, ctx.known_cutoff, _dataset_frames={"etf_nav_iopv": nav}
    )
    res = mod.generate_intent(StrategyRequest(runtime=rt, context=ctx, data=view))
    if not res.intents.empty and res.status == "READY":
        sleeve_max = float(res.intents.groupby("sleeve")["target_weight"].sum().max())
        assert sleeve_max <= 0.35 + 1e-6
        val = validate_intents(
            res.intents,
            runtime=rt,
            context=ctx,
            instruments=inst,
            cash_target_weight=res.snapshot.cash_target_weight if res.snapshot else None,
        )
        assert val.rejected.empty


@pytest.mark.parametrize("sid", NEW_STRATS)
@pytest.mark.requires_strategy_lab
def test_r8_04_novel_strategies_guard_inf_without_runtime_warning(sid: str) -> None:
    dates, inst, px, nav = _build_panel("inf")
    as_of = dates[-1]
    ctx = _make_ctx(as_of)
    card = load_card(strategy_bundle_dir(sid) / "strategy.yaml")
    rt = build_runtime_spec(card, allocation=1.0, profile_id="default", mode="admission")
    mod = importlib.import_module(f"etf_strategy_lab.strategies.{sid}.{sid}")
    view = StrategyDataView(
        px, inst, as_of, ctx.known_cutoff, _dataset_frames={"etf_nav_iopv": nav}
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        try:
            res = mod.generate_intent(StrategyRequest(runtime=rt, context=ctx, data=view))
        except ValueError as exc:
            assert "etf_market_daily contains invalid" in str(exc)
            return
    assert res.status == "NO_REBALANCE"


@pytest.mark.requires_strategy_lab
def test_r8_05_qdii_rejects_nonpositive_nav_and_returns_no_rebalance() -> None:
    dates, inst, px, nav = _build_panel("bad_nav")
    as_of = dates[-1]
    ctx = _make_ctx(as_of)
    card = load_card(strategy_bundle_dir("etf_qdii_premium_guard") / "strategy.yaml")
    rt = build_runtime_spec(card, allocation=1.0, profile_id="default", mode="admission")
    mod = importlib.import_module(
        "etf_strategy_lab.strategies.etf_qdii_premium_guard.etf_qdii_premium_guard"
    )
    view = StrategyDataView(
        px, inst, as_of, ctx.known_cutoff, _dataset_frames={"etf_nav_iopv": nav}
    )
    res = mod.generate_intent(StrategyRequest(runtime=rt, context=ctx, data=view))
    assert res.status == "NO_REBALANCE"
    assert "INSUFFICIENT_QDII_HISTORY" in res.reason_codes


def test_r8_06_corporate_action_integrity_deduplicates_trade_dates() -> None:
    market = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(["2026-01-02", "2026-01-05", "2026-01-05"]),
            "security_code": ["510300.SH", "510300.SH", "510300.SH"],
            "open": [4.0, 3.95, 3.95],
            "close": [4.0, 3.95, 3.95],
            "adj_factor": [1.0, 1.0126, 1.0126],
        }
    )
    ca = pd.DataFrame(
        {
            "ex_date": [pd.Timestamp("2026-01-05")],
            "security_code": ["510300.SH"],
            "action_type": ["cash_dividend"],
            "cash_per_share": [0.05],
        }
    )
    assert _verify_corporate_action_integrity(market, ca) == []


def test_r8_07_08_10_shell_script_guards() -> None:
    proc = subprocess.run(
        ["bash", str(REPO_ROOT / "tools/run_gha_combo_paper.sh"), "--combo"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "missing value for argument" in proc.stderr

    for rel in ("tools/run_daily_paper_cron.sh", "tools/run_personal_forward_cron.sh"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "read -r -a _target_universes" in text
        assert "_target_universes=(${ETF_ADMISSION_UNIVERSES})" not in text

    pf_text = (REPO_ROOT / "tools/run_personal_forward_cron.sh").read_text(encoding="utf-8")
    assert "CORRUPT_MANIFEST" in pf_text
