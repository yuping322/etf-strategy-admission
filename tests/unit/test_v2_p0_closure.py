"""Unit and integration tests for Batch 32 P0 framework closure (WP1~WP4)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib
import json
import sys
import urllib.parse
from dataclasses import replace
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
import yaml

from etf_strategy_admission.config import StrategyAllocation
from etf_strategy_admission.daily_paper import (
    DailyPaperConfig,
    _settle_one_v4,
    load_daily_config,
    run_daily_paper,
)
from etf_strategy_admission.daily_report import render_daily_report
from etf_strategy_admission.data.bundle import verify_bundle_manifest, write_bundle_manifest
from etf_strategy_admission.data.fetchers import (
    FailoverMarketDataFetcher,
    derive_corporate_actions_from_adj_factor,
    fetch_dual_basis_daily,
    load_instrument_catalog,
    resolve_catalog_entries,
)
from etf_strategy_admission.data.parquet_provider import ParquetETFProvider
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.forward import load_forward_state, write_forward_plan_v4
from etf_strategy_admission.models import ExecutionScenario
from etf_strategy_admission.registry import discover_installed_strategy_registry
from etf_strategy_admission.runner_support import fixture_provider

REPO_ROOT = Path(__file__).resolve().parents[2]


class _FakeDualFetcher:
    def __init__(
        self,
        source_id: str,
        *,
        fail: bool = False,
        dividend_on: str | None = None,
        split_on: str | None = None,
    ) -> None:
        self.source_id = source_id
        self.fail = fail
        self.dividend_on = dividend_on
        self.split_on = split_on

    def fetch_daily(
        self,
        security_code: str,
        start: str,
        end: str,
        *,
        include_ohlc: bool = False,
        adjust: str = "qfq",
    ) -> pd.DataFrame:
        if self.fail:
            raise RuntimeError(f"{self.source_id} simulated outage")
        dates = pd.bdate_range(start, end)
        rows = []
        factor = 1.0
        for idx, dt in enumerate(dates):
            d_str = dt.date().isoformat()
            raw_close = 4.0 + idx * 0.01
            if self.dividend_on and d_str >= self.dividend_on:
                # 0.20 cash dividend on ex-date -> raw price drops by 5% when prev ~ 4.0
                if d_str == self.dividend_on:
                    factor *= 1.0 / (1.0 - 0.20 / (4.0 + (idx - 1) * 0.01))
                raw_close = (4.0 + idx * 0.01) - 0.20
            if self.split_on and d_str >= self.split_on:
                if d_str == self.split_on:
                    factor *= 2.0
                raw_close /= 2.0
            close_val = raw_close * factor if adjust == "hfq" else raw_close
            open_val = close_val
            rows.append(
                {
                    "trade_date": dt,
                    "open": round(open_val, 6),
                    "close": round(close_val, 6),
                    "high": round(close_val * 1.01, 6),
                    "low": round(close_val * 0.99, 6),
                    "volume": 100000.0,
                    "amount": round(100000.0 * 100.0 * close_val, 2),
                }
            )
        cols = (
            ["trade_date", "open", "close", "high", "low", "volume", "amount"]
            if include_ohlc
            else ["trade_date", "open", "close", "amount"]
        )
        return pd.DataFrame(rows)[cols]


# ---------------------------------------------------------------------------
# WP1: Config-driven instrument catalog + Failover in incremental updater
# ---------------------------------------------------------------------------


def test_wp1_instrument_catalog_loads_repo_config() -> None:
    catalog = load_instrument_catalog(REPO_ROOT / "config" / "instrument_catalog.yaml")
    assert len(catalog.entries) == 50
    assert catalog.entries["510300.SH"].settlement_cycle == "T+1"
    assert catalog.entries["510300.SH"].tracking_index is not None
    assert catalog.entries["510300.SH"].tracking_index.code == "000300.SH"
    assert catalog.entries["518880.SH"].settlement_cycle == "T+0"
    assert catalog.entries["518880.SH"].tracking_index is None
    assert catalog.entries["510880.SH"].settlement_cycle == "T+1"
    assert catalog.entries["511010.SH"].settlement_cycle == "T+0"


def test_wp1_catalog_missing_symbol_fails_closed(tmp_path: Path) -> None:
    uni = tmp_path / "universes.yaml"
    uni.write_text(
        yaml.safe_dump(
            {
                "schema_version": "universe_registry/1.0",
                "universes": {
                    "custom": {"tradable_codes": ["510300.SH", "599999.SH"]},
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="599999.SH"):
        resolve_catalog_entries(uni, REPO_ROOT / "config" / "instrument_catalog.yaml")


def test_wp1_expand_universe_zero_python_changes_and_failover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    fetch_mod = importlib.import_module("fetch_tencent_etf_bundle")

    uni = tmp_path / "universes.yaml"
    uni.write_text(
        yaml.safe_dump(
            {
                "schema_version": "universe_registry/1.0",
                "universes": {
                    "dividend_pool": {"tradable_codes": ["510300.SH", "510880.SH"]},
                },
            }
        ),
        encoding="utf-8",
    )
    cat = tmp_path / "catalog.yaml"
    cat.write_text(
        yaml.safe_dump(
            {
                "schema_version": "instrument_catalog/1.0",
                "instruments": {
                    "510300.SH": {
                        "sleeve": "broad_style",
                        "clone_group_id": "CSI300",
                        "settlement_cycle": "T+1",
                        "tracking_index": {"code": "000300.SH", "index_id": "CSI300"},
                    },
                    "510880.SH": {
                        "sleeve": "dividend",
                        "clone_group_id": "DIVIDEND",
                        "settlement_cycle": "T+1",
                        "tracking_index": {"code": "000015.SH", "index_id": "SSE_DIVIDEND"},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        fetch_mod,
        "fetch_nav",
        lambda code, start, end, **kw: pd.DataFrame(
            {
                "trade_date": pd.bdate_range(start, end),
                "security_code": code,
                "nav": 4.0,
                "iopv": float("nan"),
                "nav_source": "fixture_nav",
            }
        ),
    )

    failover = FailoverMarketDataFetcher(
        [
            _FakeDualFetcher("tencent_fqkline", fail=True),
            _FakeDualFetcher("eastmoney_kline", dividend_on="2026-08-05"),
        ],
        max_retries=1,
        backoff_base=0.0,
    )
    out = tmp_path / "bundle_expanded"
    fetch_mod.write_bundle(
        out,
        "2026-08-03",
        "2026-08-07",
        universe_config=uni,
        catalog_config=cat,
        price_basis="raw_with_adj_factor",
        failover_fetcher=failover,
    )
    bars = pd.read_parquet(out / "etf_market_daily.parquet")
    assert (bars["high"] >= bars["close"]).all()
    assert (bars["low"] <= bars["close"]).all()
    receipt = verify_bundle_manifest(out)
    assert receipt["status"] == "PASS", receipt
    assert receipt["price_basis"] == "raw_with_adj_factor"

    provider = ParquetETFProvider(out, require_manifest=True)
    assert provider.price_basis == "raw_with_adj_factor"
    master = provider.instrument_master()
    assert set(master["security_code"]) == {"510300.SH", "510880.SH"}
    assert "settlement_cycle" in master.columns
    ca = provider.dataset("corporate_actions", "2026-08-03", "2026-08-07")
    assert ca is not None and not ca.empty
    assert (ca["action_type"] == "cash_dividend").all()

    audit = json.loads((out / "fetch_audit.json").read_text(encoding="utf-8"))
    assert audit["sources"]["510880.SH"]["failover_used"] is True
    assert audit["sources"]["510880.SH"]["source_id"] == "eastmoney_kline"


# ---------------------------------------------------------------------------
# WP2: Dual-basis pricing, anti-double-count verification, HFQ StrategyDataView
# ---------------------------------------------------------------------------


def test_wp2_dual_basis_derives_dividend_and_split() -> None:
    failover = FailoverMarketDataFetcher(
        [_FakeDualFetcher("eastmoney_kline", dividend_on="2026-08-05", split_on="2026-08-07")],
        max_retries=1,
        backoff_base=0.0,
    )
    res = fetch_dual_basis_daily(failover, "510300.SH", "2026-08-03", "2026-08-10")
    df = res.frame.copy()
    df.insert(1, "security_code", "510300.SH")
    ca = derive_corporate_actions_from_adj_factor(df)
    types = dict(zip(ca["ex_date"].dt.strftime("%Y-%m-%d"), ca["action_type"]))
    assert types["2026-08-05"] == "cash_dividend"
    assert types["2026-08-07"] == "split"
    div_row = ca.loc[ca["action_type"] == "cash_dividend"].iloc[0]
    assert abs(float(div_row["cash_per_share"]) - 0.20) < 1e-3
    split_row = ca.loc[ca["action_type"] == "split"].iloc[0]
    assert abs(float(split_row["split_ratio"]) - 2.0) < 1e-3


def test_wp2_manifest_blocks_qfq_legacy_with_corporate_actions(tmp_path: Path) -> None:
    pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2018-01-02",
                "delisting_date": None,
                "asset_type": "etf",
                "sleeve": "broad_style",
                "tracking_index_id": "CSI300",
                "clone_group_id": "CSI300",
                "cross_border": False,
                "cash_equivalent": False,
            }
        ]
    ).to_parquet(tmp_path / "instrument_master.parquet", index=False)
    pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.0,
                "amount": 1e8,
            }
        ]
    ).to_parquet(tmp_path / "etf_market_daily.parquet", index=False)
    pd.DataFrame(
        [
            {
                "ex_date": pd.Timestamp("2026-08-03"),
                "security_code": "510300.SH",
                "action_type": "cash_dividend",
                "cash_per_share": 0.1,
                "split_ratio": 1.0,
            }
        ]
    ).to_parquet(tmp_path / "corporate_actions.parquet", index=False)
    write_bundle_manifest(tmp_path, price_basis="qfq_legacy")
    receipt = verify_bundle_manifest(tmp_path)
    assert receipt["status"] == "BLOCK"
    assert "qfq_legacy_conflicts_with_corporate_actions" in receipt["issues"]


def test_wp2_strategy_data_view_hfq_vs_raw_and_daily_paper_dividend(tmp_path: Path) -> None:
    prices = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.0,
                "amount": 1e8,
                "adj_factor": 1.0,
            },
            {
                "trade_date": pd.Timestamp("2026-08-04"),
                "security_code": "510300.SH",
                "open": 3.8,
                "close": 3.8,
                "amount": 1e8,
                "adj_factor": 4.0 / 3.8,
            },
        ]
    )
    instruments = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2018-01-02",
                "delisting_date": None,
                "asset_type": "etf",
                "sleeve": "broad_style",
                "tracking_index_id": "CSI300",
                "clone_group_id": "CSI300",
                "settlement_cycle": "T+1",
            }
        ]
    )
    view = StrategyDataView(
        prices,
        instruments,
        as_of=pd.Timestamp("2026-08-04"),
        known_cutoff=pd.Timestamp("2026-08-04 20:30:00+08:00"),
    )
    hfq = view.prices()
    assert abs(float(hfq.iloc[1]["close"]) - 4.0) < 1e-6
    assert abs(float(hfq.iloc[1]["raw_close"]) - 3.8) < 1e-6
    raw = view.prices(price_mode="raw")
    assert abs(float(raw.iloc[1]["close"]) - 3.8) < 1e-6

    # Verify daily_paper._settle_one_v4 applies cash dividend before settlement NAV
    book_root = tmp_path / "paper"
    target = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "510300.SH",
                "target_weight": 0.4,
                "exposure_multiplier": 1.0,
                "strategy_id": "test_strat",
                "strategy_version": "v1",
                "intent_id": "test_strat_2026-08-03",
            }
        ]
    )
    session_dir = write_forward_plan_v4(
        book_root,
        trade_date="2026-08-03",
        expected_execution_date="2026-08-04",
        strategy_id="test_strat",
        strategy_version="v1",
        action="REBALANCE",
        plan_status="READY",
        intent=target,
        carried_target=target,
        planned_orders=pd.DataFrame(),
        config_sha256="cfg",
        data_bundle_sha256="abc",
        data_policy_id="dp",
        evidence_set_id="ev",
        freeze_id="frz",
        release_sha256="rel",
        known_at="2026-08-03T20:30:00+08:00",
        decision_at="2026-08-03T20:30:00+08:00",
        decision_timing_version="post_bundle_known_at/v1",
        execution_window_start="2026-08-04T09:30:00+08:00",
        previous_settlement_sha256=None,
        evidence_class="engineering",
        blocks=[],
    )
    state = load_forward_state(book_root, "test_strat", 100_000.0)
    # Seed 10,000 shares @ 4.0 + 60,000 cash = 100,000 NAV before ex-date
    state = replace(
        state,
        nav=100_000.0,
        cash=60_000.0,
        holdings={"510300.SH": 10_000.0},
        last_plan_date="2026-08-03",
        last_settled_date=None,
    )
    cfg = DailyPaperConfig(
        schema_version="etf_daily_paper/2.0",
        timezone="Asia/Shanghai",
        state_dir=tmp_path,
        report_dir=tmp_path / "reports",
        mode="experimental_paper",
        book_id="div_test",
        initial_capital=100_000.0,
        strategies=(
            StrategyAllocation(
                strategy_id="test_strat", version="v1", allocation=1.0, profile_id="fixture_v1"
            ),
        ),
        scenario=ExecutionScenario(
            scenario_id="paper_next_open_v2",
            commission_rate=0.0,
            exchange_fee_rate=0.0,
            slippage_bps=0.0,
            min_trade_notional=10_000.0,
        ),
    )
    ca = pd.DataFrame(
        [
            {
                "ex_date": pd.Timestamp("2026-08-04"),
                "security_code": "510300.SH",
                "action_type": "cash_dividend",
                "cash_per_share": 0.20,
                "split_ratio": 1.0,
            }
        ]
    )
    metrics = _settle_one_v4(
        cfg,
        cfg.strategies[0],
        book_root,
        state,
        plan_session=session_dir,
        settlement_date=pd.Timestamp("2026-08-04"),
        prices=prices,
        instruments=instruments,
        corporate_actions=ca,
    )
    # 10,000 * 3.8 + (60,000 + 2,000 dividend) = 100,000 exact preservation!
    assert abs(metrics["pretrade_nav_open"] - 100_000.0) < 1e-6
    assert abs(metrics["nav"] - 100_000.0) < 1e-6


# ---------------------------------------------------------------------------
# WP3: Multi-strategy PortfolioAllocator wired into daily_paper & daily_report
# ---------------------------------------------------------------------------


@pytest.mark.requires_strategy_lab
def test_wp3_portfolio_layer_wired_into_daily_paper_and_report(tmp_path: Path) -> None:
    provider = fixture_provider()
    registry = discover_installed_strategy_registry(fixture_provider().instrument_master())
    prices = provider.prices("2018-01-01", "2099-12-31")
    trade_dates = sorted(pd.to_datetime(prices["trade_date"]).unique())
    t1 = pd.Timestamp(trade_dates[-2]).date().isoformat()
    t2 = pd.Timestamp(trade_dates[-1]).date().isoformat()

    policy_path = tmp_path / "portfolio_policy.yaml"
    policy_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "portfolio_policy/1.0",
                "portfolio_id": "test_multi_etf_portfolio",
                "allocation_mode": "static_weight",
                "strategy_weights": [
                    {"strategy_id": "etf_momentum_return", "version": "v2", "weight": 0.6},
                    {"strategy_id": "etf_momentum_classic", "version": "v1", "weight": 0.4},
                ],
                "risk_limits": {
                    "max_gross_exposure": 0.95,
                    "max_single_instrument_weight": 0.30,
                    "max_sector_weight": 0.60,
                    "max_clone_group_weight": 0.35,
                    "min_cash_buffer": 0.05,
                },
                "breach_policy": "cap_and_park_cash",
            }
        ),
        encoding="utf-8",
    )
    uni_path = tmp_path / "universe_memberships.yaml"
    uni_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "universe_registry/1.0",
                "universes": {
                    "fixture_etf_pool": {
                        "tradable_codes": list(provider.instrument_master()["security_code"]),
                        "effective_from": "2015-01-01",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "daily_multi.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "etf_daily_paper/2.0",
                "timezone": "Asia/Shanghai",
                "mode": "experimental_paper",
                "book_id": "multi_portfolio_v4",
                "initial_capital": 1_000_000,
                "hard_risk_blocks": False,
                "portfolio_policy": str(policy_path),
                "paths": {
                    "state": str(tmp_path / "state"),
                    "reports": str(tmp_path / "reports"),
                    "universe_memberships": str(uni_path),
                },
                "strategies": [
                    {
                        "strategy_id": "etf_momentum_return",
                        "version": "v2",
                        "profile_id": "fixture_v2",
                        "allocation": 0.6,
                    },
                    {
                        "strategy_id": "etf_momentum_classic",
                        "version": "v1",
                        "profile_id": "fixture_v1",
                        "allocation": 0.4,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    cfg = load_daily_config(cfg_path)
    assert cfg.portfolio_policy == policy_path.resolve()

    class _BoundedProvider:
        def __init__(self, base: Any, cutoff: str) -> None:
            self._base = base
            self._cutoff = pd.Timestamp(cutoff)

        def instrument_master(self) -> pd.DataFrame:
            return self._base.instrument_master()

        def prices(self, start: str, end: str) -> pd.DataFrame:
            end_ts = min(pd.Timestamp(end), self._cutoff)
            return self._base.prices(start, end_ts.date().isoformat())

        def calendar(self, start: str, end: str) -> pd.DataFrame:
            end_ts = min(pd.Timestamp(end), self._cutoff)
            return self._base.calendar(start, end_ts.date().isoformat())

        def dataset(self, logical_name: str, start: str, end: str) -> pd.DataFrame | None:
            if not hasattr(self._base, "dataset"):
                return None
            end_ts = min(pd.Timestamp(end), self._cutoff)
            return self._base.dataset(logical_name, start, end_ts.date().isoformat())

        def snapshot(self) -> dict[str, object]:
            return self._base.snapshot()

    # Day 1: create plans for both strategies and aggregated portfolio
    m1 = run_daily_paper(
        cfg,
        provider=_BoundedProvider(provider, t1),
        registry=registry,
        target_date=t1,
        state_dir=tmp_path / "state",
        report_dir=tmp_path / "reports",
    )
    assert "portfolio" in m1
    p1 = m1["portfolio"]
    assert p1["portfolio_id"] == "test_multi_etf_portfolio"
    assert p1["status"] in {"READY", "CAPPED"}
    for w in p1["target_weights"].values():
        assert w <= 0.30 + 1e-9
    assert sum(p1["target_weights"].values()) <= 0.95 + 1e-9
    assert (Path(p1["artifact_path"]) / "portfolio_target.json").is_file()

    # Day 2: settle Day 1 portfolio plan on T+1 open and generate HTML report
    m2 = run_daily_paper(
        cfg,
        provider=provider,
        registry=registry,
        target_date=t2,
        state_dir=tmp_path / "state",
        report_dir=tmp_path / "reports",
    )
    assert "portfolio" in m2
    assert m2["portfolio"]["nav"] > 0
    job_manifest = tmp_path / "state" / "jobs" / f"job_id={m2['job_id']}" / "manifest.json"
    index_html = render_daily_report(job_manifest, tmp_path / "reports")
    html_text = index_html.read_text(encoding="utf-8")
    assert "Portfolio Summary" in html_text
    assert "test_multi_etf_portfolio" in html_text


# ---------------------------------------------------------------------------
# WP4: DingTalk webhook notifier (HMAC-SHA256 signing & summary formatting)
# ---------------------------------------------------------------------------


def test_wp4_dingtalk_signing_and_summary_and_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "tools"))
    notify_mod = importlib.import_module("notify_webhook")

    # 1. Exact HMAC-SHA256 signature verification
    secret = "SECtestsecret123"
    ts = 1765700000000
    signed = notify_mod.build_dingtalk_signed_url(
        "https://oapi.dingtalk.com/robot/send?access_token=abc",
        secret,
        timestamp_ms=ts,
    )
    expected_digest = hmac.new(
        secret.encode("utf-8"), f"{ts}\n{secret}".encode(), digestmod=hashlib.sha256
    ).digest()
    expected_sign = urllib.parse.quote_plus(base64.b64encode(expected_digest).decode("utf-8"))
    assert f"timestamp={ts}&sign={expected_sign}" in signed

    # 2. Silent no-op when webhook is unset
    monkeypatch.delenv("ETF_ADMISSION_DINGTALK_WEBHOOK", raising=False)
    assert notify_mod.main(["--level", "info", "--title", "noop"]) == 0

    # 3. Markdown summary formatting & HTTP POST dispatch
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text(
        json.dumps(
            {
                "trade_date": "2026-12-14",
                "status": "PASS",
                "release_id": "personal-auto-v24",
                "data_latest_date": "2026-12-14",
                "portfolio": {
                    "portfolio_id": "etf_core_all_weather_v1",
                    "status": "CAPPED",
                    "nav": 1023456.78,
                    "daily_pnl": 3456.12,
                    "target_weights": {"510300.SH": 0.35, "518880.SH": 0.30},
                    "breaches": [{"rule_id": "MAX_SINGLE_INSTRUMENT_WEIGHT"}],
                },
                "strategies": [
                    {
                        "strategy_id": "etf_momentum_return",
                        "version": "v2",
                        "status": "PASS",
                        "nav": 1020000.0,
                        "blocks": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    captured: dict[str, Any] = {}

    class _FakeResp:
        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return b'{"errcode":0,"errmsg":"ok"}'

    def _fake_urlopen(req: Any, timeout: float = 10.0) -> _FakeResp:
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeResp()

    monkeypatch.setattr(notify_mod.urllib.request, "urlopen", _fake_urlopen)
    rc = notify_mod.main(
        [
            "--level",
            "info",
            "--job-manifest",
            str(manifest_file),
            "--webhook",
            "https://oapi.dingtalk.com/robot/send?access_token=tok",
            "--secret",
            secret,
        ]
    )
    assert rc == 0
    assert "sign=" in captured["url"]
    assert captured["body"]["msgtype"] == "markdown"
    assert "etf_core_all_weather_v1" in captured["body"]["markdown"]["text"]
    assert "MAX_SINGLE_INSTRUMENT_WEIGHT" in captured["body"]["markdown"]["text"]
    assert "510300.SH:35.0%" in captured["body"]["markdown"]["text"]
    assert sys.modules["notify_webhook"] is notify_mod


# ---------------------------------------------------------------------------
# Red-team Round 4: Deep edge-case & failure-mode hardening tests
# ---------------------------------------------------------------------------


def test_redteam_catalog_duplicate_normalized_code_and_case_handling(tmp_path: Path) -> None:
    dup_cat = tmp_path / "dup_catalog.yaml"
    dup_cat.write_text(
        yaml.safe_dump(
            {
                "schema_version": "instrument_catalog/1.0",
                "instruments": {
                    "510300.sh": {"sleeve": "broad", "clone_group_id": "CSI300"},
                    "510300.SH": {"sleeve": "broad", "clone_group_id": "CSI300"},
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate security_code"):
        load_instrument_catalog(dup_cat)

    uni = tmp_path / "uni_lower.yaml"
    uni.write_text(
        yaml.safe_dump(
            {
                "schema_version": "universe_registry/1.0",
                "universes": {
                    "mixed": {"tradable_codes": [" 510300.sh ", "518880.SH"]},
                },
            }
        ),
        encoding="utf-8",
    )
    entries, plan, _ = resolve_catalog_entries(
        uni, REPO_ROOT / "config" / "instrument_catalog.yaml"
    )
    assert plan.tradable_codes == ("510300.SH", "518880.SH")
    assert set(entries) == {"510300.SH", "518880.SH"}


def test_redteam_fetch_then_incremental_update_without_510300_and_failover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    fetch_mod = importlib.import_module("fetch_tencent_etf_bundle")
    upd_mod = importlib.import_module("update_tencent_etf_bundle")

    uni = tmp_path / "uni.yaml"
    uni.write_text(
        yaml.safe_dump(
            {
                "schema_version": "universe_registry/1.0",
                "universes": {
                    "no_300_pool": {"tradable_codes": ["510880.SH", "518880.SH"]},
                },
            }
        ),
        encoding="utf-8",
    )
    cat = tmp_path / "cat.yaml"
    cat.write_text(
        yaml.safe_dump(
            {
                "schema_version": "instrument_catalog/1.0",
                "instruments": {
                    "510880.SH": {
                        "sleeve": "dividend",
                        "clone_group_id": "DIVIDEND",
                        "settlement_cycle": "T+1",
                        "tracking_index": {"code": "000015.SH", "index_id": "SSE_DIVIDEND"},
                    },
                    "518880.SH": {
                        "sleeve": "commodity",
                        "clone_group_id": "GOLD",
                        "settlement_cycle": "T+0",
                        "tracking_index": None,
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    fake_nav = lambda code, start, end, **kw: pd.DataFrame(  # noqa: E731
        {
            "trade_date": pd.bdate_range(start, end),
            "security_code": code,
            "nav": 4.0,
            "iopv": float("nan"),
            "nav_source": "fixture_nav",
        }
    )
    monkeypatch.setattr(fetch_mod, "fetch_nav", fake_nav)
    monkeypatch.setattr(upd_mod, "fetch_nav", fake_nav)

    initial_failover = FailoverMarketDataFetcher(
        [_FakeDualFetcher("tencent_fqkline")], max_retries=1, backoff_base=0.0
    )
    initial_bundle = tmp_path / "initial_bundle"
    fetch_mod.write_bundle(
        initial_bundle,
        "2026-08-03",
        "2026-08-05",
        universe_config=uni,
        catalog_config=cat,
        price_basis="raw_with_adj_factor",
        failover_fetcher=initial_failover,
    )
    assert (initial_bundle / "index_market_daily.parquet").is_file()

    # Incremental update to next XSHG session with primary outage -> failover to eastmoney
    update_failover = FailoverMarketDataFetcher(
        [
            _FakeDualFetcher("tencent_fqkline", fail=True),
            _FakeDualFetcher("eastmoney_kline", dividend_on="2026-08-06"),
        ],
        max_retries=1,
        backoff_base=0.0,
    )
    pointer = tmp_path / "current_bundle"
    updated = upd_mod.update_bundle(
        initial_bundle,
        tmp_path / "bundles",
        "2026-08-06",
        pointer,
        universe_config=uni,
        catalog_config=cat,
        failover_fetcher=update_failover,
    )
    receipt = verify_bundle_manifest(updated)
    assert receipt["status"] == "PASS", receipt
    assert receipt["price_basis"] == "raw_with_adj_factor"
    audit = receipt["dataset_readiness"]["fetch_audit"]
    assert audit["510880.SH"]["failover_used"] is True
    assert audit["518880.SH"]["source_id"] == "eastmoney_kline"
    # CSI300 index & benchmark updated even though 510300.SH is not in the universe
    idx_df = pd.read_parquet(updated / "index_market_daily.parquet")
    assert pd.to_datetime(idx_df["trade_date"]).max() == pd.Timestamp("2026-08-06")
    # Settlement cycle preserved without NaNs
    inst_df = pd.read_parquet(updated / "instrument_master.parquet")
    assert inst_df["settlement_cycle"].isna().sum() == 0
    assert inst_df.set_index("security_code").loc["518880.SH", "settlement_cycle"] == "T+0"

    # Cross-basis incremental mixing must fail closed
    with pytest.raises(ValueError, match="cannot mix price_basis"):
        upd_mod.update_bundle(
            updated,
            tmp_path / "bundles_bad",
            "2026-08-07",
            pointer,
            universe_config=uni,
            catalog_config=cat,
            price_basis="qfq_legacy",
            failover_fetcher=update_failover,
        )


def test_redteam_adj_factor_revision_updates_known_at_while_unchanged_preserves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    upd_mod = importlib.import_module("update_tencent_etf_bundle")

    t_old = pd.Timestamp("2026-08-03T20:30:00+08:00")
    t_new = pd.Timestamp("2026-08-04T20:30:00+08:00")
    old = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.0,
                "amount": 1e8,
                "adj_factor": 1.0,
                "known_at": t_old,
            },
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "518880.SH",
                "open": 5.0,
                "close": 5.0,
                "amount": 1e8,
                "adj_factor": 1.0,
                "known_at": t_old,
            },
        ]
    )
    new = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.0,
                "amount": 1e8,
                "adj_factor": 1.05,  # revised adj_factor!
                "known_at": t_new,
            },
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "518880.SH",
                "open": 5.0,
                "close": 5.0,
                "amount": 1e8,
                "adj_factor": 1.0,  # unchanged
                "known_at": t_new,
            },
        ]
    )
    merged = upd_mod._merge_market_rows_preserving_known_at(old, new)
    by_code = merged.set_index("security_code")
    assert pd.Timestamp(by_code.loc["510300.SH", "known_at"]) == t_new
    assert pd.Timestamp(by_code.loc["518880.SH", "known_at"]) == t_old


def test_redteam_dual_basis_atomic_same_source_never_mixes_providers() -> None:
    class _HalfBrokenPrimary:
        source_id = "primary_half_broken"

        def fetch_daily(
            self,
            security_code: str,
            start: str,
            end: str,
            *,
            include_ohlc: bool = False,
            adjust: str = "qfq",
        ) -> pd.DataFrame:
            if adjust == "hfq":
                raise RuntimeError("hfq endpoint down on primary")
            return pd.DataFrame(
                {
                    "trade_date": pd.bdate_range(start, end),
                    "open": 10.0,
                    "close": 10.0,
                    "amount": 1e8,
                }
            )

    class _ConsistentSecondary:
        source_id = "secondary_consistent"

        def fetch_daily(
            self,
            security_code: str,
            start: str,
            end: str,
            *,
            include_ohlc: bool = False,
            adjust: str = "qfq",
        ) -> pd.DataFrame:
            px = 8.0 if adjust == "hfq" else 4.0
            return pd.DataFrame(
                {
                    "trade_date": pd.bdate_range(start, end),
                    "open": px,
                    "close": px,
                    "amount": 1e8,
                }
            )

    failover = FailoverMarketDataFetcher(
        [_HalfBrokenPrimary(), _ConsistentSecondary()], max_retries=1, backoff_base=0.0
    )
    res = fetch_dual_basis_daily(failover, "510300.SH", "2026-08-03", "2026-08-05")
    assert res.source_id == "secondary_consistent"
    assert res.failover_used is True
    # Must be 8.0 / 4.0 = 2.0, NOT secondary hfq (8.0) / primary raw (10.0) = 0.8!
    assert (res.frame["close"] == 4.0).all()
    assert (res.frame["adj_factor"] == 2.0).all()


def test_redteam_split_settlement_and_history_price_mode(tmp_path: Path) -> None:
    prices = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.0,
                "amount": 1e8,
                "adj_factor": 1.0,
            },
            {
                "trade_date": pd.Timestamp("2026-08-04"),
                "security_code": "510300.SH",
                "open": 2.0,
                "close": 2.0,
                "amount": 1e8,
                "adj_factor": 2.0,
            },
        ]
    )
    instruments = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2018-01-02",
                "delisting_date": None,
                "asset_type": "etf",
                "sleeve": "broad_style",
                "tracking_index_id": "CSI300",
                "clone_group_id": "CSI300",
                "settlement_cycle": "T+1",
            }
        ]
    )
    view = StrategyDataView(
        prices,
        instruments,
        as_of=pd.Timestamp("2026-08-04"),
        known_cutoff=pd.Timestamp("2026-08-04 20:30:00+08:00"),
    )
    h_hfq = view.history(["510300.SH"], fields=["close"], price_mode="hfq")
    h_raw = view.history(["510300.SH"], fields=["close"], price_mode="raw")
    assert abs(float(h_hfq.iloc[1]["close"]) - 4.0) < 1e-6
    assert abs(float(h_raw.iloc[1]["close"]) - 2.0) < 1e-6

    book_root = tmp_path / "paper_split"
    target = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "510300.SH",
                "target_weight": 0.4,
                "exposure_multiplier": 1.0,
                "strategy_id": "split_strat",
                "strategy_version": "v1",
                "intent_id": "split_strat_2026-08-03",
            }
        ]
    )
    session_dir = write_forward_plan_v4(
        book_root,
        trade_date="2026-08-03",
        expected_execution_date="2026-08-04",
        strategy_id="split_strat",
        strategy_version="v1",
        action="REBALANCE",
        plan_status="READY",
        intent=target,
        carried_target=target,
        planned_orders=pd.DataFrame(),
        config_sha256="cfg",
        data_bundle_sha256="abc",
        data_policy_id="dp",
        evidence_set_id="ev",
        freeze_id="frz",
        release_sha256="rel",
        known_at="2026-08-03T20:30:00+08:00",
        decision_at="2026-08-03T20:30:00+08:00",
        decision_timing_version="post_bundle_known_at/v1",
        execution_window_start="2026-08-04T09:30:00+08:00",
        previous_settlement_sha256=None,
        evidence_class="engineering",
        blocks=[],
    )
    state = load_forward_state(book_root, "split_strat", 100_000.0)
    state = replace(
        state,
        nav=100_000.0,
        cash=60_000.0,
        holdings={"510300.SH": 10_000.0},
        last_plan_date="2026-08-03",
        last_settled_date=None,
    )
    cfg = DailyPaperConfig(
        schema_version="etf_daily_paper/2.0",
        timezone="Asia/Shanghai",
        state_dir=tmp_path,
        report_dir=tmp_path / "reports",
        mode="experimental_paper",
        book_id="split_test",
        initial_capital=100_000.0,
        strategies=(
            StrategyAllocation(
                strategy_id="split_strat", version="v1", allocation=1.0, profile_id="fixture_v1"
            ),
        ),
        scenario=ExecutionScenario(
            scenario_id="paper_next_open_v2",
            commission_rate=0.0,
            exchange_fee_rate=0.0,
            slippage_bps=0.0,
            min_trade_notional=10_000.0,
        ),
    )
    ca = pd.DataFrame(
        [
            {
                "ex_date": pd.Timestamp("2026-08-04"),
                "security_code": "510300.SH",
                "action_type": "split",
                "cash_per_share": 0.0,
                "split_ratio": 2.0,
            }
        ]
    )
    metrics = _settle_one_v4(
        cfg,
        cfg.strategies[0],
        book_root,
        state,
        plan_session=session_dir,
        settlement_date=pd.Timestamp("2026-08-04"),
        prices=prices,
        instruments=instruments,
        corporate_actions=ca,
    )
    # 10,000 * 2 split = 20,000 shares @ 2.0 + 60,000 cash = 100,000 exact NAV!
    assert abs(metrics["pretrade_nav_open"] - 100_000.0) < 1e-6
    assert abs(metrics["nav"] - 100_000.0) < 1e-6


def test_redteam_portfolio_carries_target_on_strategy_failure_and_is_idempotent(
    tmp_path: Path,
) -> None:
    from etf_strategy_admission.daily_paper import _run_portfolio_layer

    provider = fixture_provider()
    instruments = provider.instrument_master()
    prices = provider.prices("2018-01-01", "2099-12-31")
    trade_dates = sorted(pd.to_datetime(prices["trade_date"]).unique())
    t1 = pd.Timestamp(trade_dates[-2])
    t2 = pd.Timestamp(trade_dates[-1])
    code = str(instruments["security_code"].iloc[0])

    # Seed Day 1 portfolio plan in state_root/portfolio (ADR-018 fail-closed HOLD_LAST_TARGET)
    state_root = tmp_path / "state"
    portfolio_root = state_root / "portfolio"
    target_a = pd.DataFrame(
        [
            {
                "trade_date": t1,
                "security_code": code,
                "target_weight": 0.4,
                "exposure_multiplier": 1.0,
                "strategy_id": "carry_test_portfolio",
                "strategy_version": "portfolio_v1",
                "intent_id": f"carry_test_portfolio_{t1.date().isoformat()}",
            }
        ]
    )
    write_forward_plan_v4(
        portfolio_root,
        trade_date=t1.date().isoformat(),
        expected_execution_date=t2.date().isoformat(),
        strategy_id="carry_test_portfolio",
        strategy_version="portfolio_v1",
        action="REBALANCE",
        plan_status="READY",
        intent=target_a,
        carried_target=target_a,
        planned_orders=pd.DataFrame(),
        config_sha256="cfg",
        data_bundle_sha256="b1",
        data_policy_id="dp",
        evidence_set_id="ev",
        freeze_id="frz",
        release_sha256="rel",
        known_at=f"{t1.date().isoformat()}T20:30:00+08:00",
        decision_at=f"{t1.date().isoformat()}T20:30:00+08:00",
        decision_timing_version="post_bundle_known_at/v1",
        execution_window_start=f"{t2.date().isoformat()}T09:30:00+08:00",
        previous_settlement_sha256=None,
        evidence_class="engineering",
        blocks=[],
    )

    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "portfolio_policy/1.0",
                "portfolio_id": "carry_test_portfolio",
                "allocation_mode": "static_weight",
                "strategy_weights": [{"strategy_id": "strat_a", "version": "v1", "weight": 0.5}],
                "risk_limits": {"max_gross_exposure": 1.0},
                "breach_policy": "cap_and_park_cash",
            }
        ),
        encoding="utf-8",
    )
    cfg = DailyPaperConfig(
        schema_version="etf_daily_paper/2.0",
        timezone="Asia/Shanghai",
        state_dir=state_root,
        report_dir=tmp_path / "reports",
        mode="experimental_paper",
        book_id="carry_book",
        initial_capital=1_000_000.0,
        strategies=(
            StrategyAllocation(
                strategy_id="strat_a", version="v1", allocation=0.5, profile_id="fixture_v1"
            ),
        ),
        scenario=ExecutionScenario(scenario_id="paper_next_open_v2"),
        portfolio_policy=policy_path,
    )
    calendar = pd.DatetimeIndex(trade_dates)
    frames = {"etf_market_daily": prices.loc[prices["trade_date"].le(t2)].copy()}

    # Simulate strat_a FAILED on Day 2 (no artifact_path): must carry 0.8 * 0.5 = 0.4, not liquidate
    p_res = _run_portfolio_layer(
        config=cfg,
        policy_path=policy_path,
        strategy_results=[
            {"strategy_id": "strat_a", "version": "v1", "status": "FAILED", "artifact_path": ""}
        ],
        instruments=instruments,
        frames=frames,
        as_of=t2,
        calendar=calendar,
        state_root=state_root,
        bundle_hash="b2",
        registry_hash="r2",
    )
    assert abs(p_res["target_weights"][code] - 0.4) < 1e-6
    assert p_res["status"] == "BLOCKED_SUBSTRATEGY"
    assert p_res["action"] == "HOLD_LAST_TARGET"
    assert "SUBSTRATEGY_FAILED:strat_a/v1" in p_res["blocks"]

    # Idempotent rerun must not overwrite portfolio_target.json
    pt_file = Path(p_res["artifact_path"]) / "portfolio_target.json"
    before_bytes = pt_file.read_bytes()
    _run_portfolio_layer(
        config=cfg,
        policy_path=policy_path,
        strategy_results=[
            {"strategy_id": "strat_a", "version": "v1", "status": "FAILED", "artifact_path": ""}
        ],
        instruments=instruments,
        frames=frames,
        as_of=t2,
        calendar=calendar,
        state_root=state_root,
        bundle_hash="b2",
        registry_hash="r2",
    )
    assert pt_file.read_bytes() == before_bytes


def test_redteam_dingtalk_rejects_bad_scheme_and_reports_nonzero_errcode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "tools"))
    notify_mod = importlib.import_module("notify_webhook")

    with pytest.raises(ValueError, match="unsupported webhook URL"):
        notify_mod.build_dingtalk_signed_url("file:///etc/passwd")
    with pytest.raises(ValueError, match="unsupported webhook URL"):
        notify_mod.build_dingtalk_signed_url("ftp://example.com/hook")

    class _ErrResp:
        def __enter__(self) -> _ErrResp:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return b'{"errcode":310000,"errmsg":"sign not match"}'

    monkeypatch.setattr(notify_mod.urllib.request, "urlopen", lambda req, timeout=10.0: _ErrResp())
    rc = notify_mod.main(
        [
            "--level",
            "error",
            "--title",
            "test",
            "--webhook",
            "https://oapi.dingtalk.com/robot/send?access_token=bad",
        ]
    )
    assert rc == 1
