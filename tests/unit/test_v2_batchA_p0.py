"""Unit tests for v2 Batch A (P0): F-01 calendar, F-02 multi-strategy paper, F-03 fetchers."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pandas as pd
import pytest

import etf_strategy_admission.daily_paper as daily_paper
from etf_strategy_admission.artifacts import sha256_file
from etf_strategy_admission.config import StrategyAllocation
from etf_strategy_admission.daily_paper import DailyPaperConfig, load_daily_config, run_daily_paper
from etf_strategy_admission.data.fetchers import (
    FailoverMarketDataFetcher,
    resolve_universe_symbols,
    to_eastmoney_secid,
    to_tencent_symbol,
    validate_price_continuity,
)
from etf_strategy_admission.data.fixture_provider import FixtureProvider
from etf_strategy_admission.data.trading_calendar import (
    CALENDAR_ID,
    CalendarCoverageError,
    calendar_coverage_bounds,
    calendar_id,
    next_session,
    sessions,
)
from etf_strategy_admission.models import ExecutionScenario
from etf_strategy_admission.registry import discover_installed_strategy_registry
from etf_strategy_admission.runner_support import fixture_provider


# ---------------------------------------------------------------------------
# F-01: 2027+ XSHG Trading Calendar & Fail-Closed Coverage
# ---------------------------------------------------------------------------
def test_f01_2027_calendar_includes_trading_days_and_skips_official_holidays() -> None:
    assert CALENDAR_ID.startswith("XSHG/exchange_calendars/v2+")
    assert calendar_id() == CALENDAR_ID
    _, max_covered = calendar_coverage_bounds()
    assert max_covered >= pd.Timestamp("2027-12-31")

    jan_2027 = sessions("2027-01-01", "2027-01-10")
    assert pd.Timestamp("2027-01-01") not in set(jan_2027)
    assert pd.Timestamp("2027-01-04") in set(jan_2027)
    assert next_session(pd.Timestamp("2026-12-31")) == pd.Timestamp("2027-01-04")

    # Official SSE Spring Festival: 2027-02-05..2027-02-13 closed; resumes 2027-02-15 (Mon)
    feb_2027 = set(sessions("2027-02-01", "2027-02-16"))
    assert pd.Timestamp("2027-02-04") in feb_2027
    assert pd.Timestamp("2027-02-05") not in feb_2027
    assert pd.Timestamp("2027-02-11") not in feb_2027
    assert pd.Timestamp("2027-02-12") not in feb_2027
    assert pd.Timestamp("2027-02-15") in feb_2027


def test_f01_beyond_2027_fails_closed_with_calendar_coverage_error() -> None:
    with pytest.raises(CalendarCoverageError, match="exceeds calendar coverage"):
        sessions("2027-12-28", "2028-01-10", strict_coverage=True)
    with pytest.raises(CalendarCoverageError, match="within calendar coverage"):
        next_session(pd.Timestamp("2027-12-31"))


# ---------------------------------------------------------------------------
# F-02: Multi-Strategy Daily Paper & Uncapped Date Cutoff
# ---------------------------------------------------------------------------
def _provider_through(date: str) -> FixtureProvider:
    provider = fixture_provider()
    prices = provider.price_panel.copy()
    prices["trade_date"] = pd.to_datetime(prices["trade_date"])
    return FixtureProvider(
        provider.instruments,
        prices.loc[prices["trade_date"].le(pd.Timestamp(date))].copy(),
    )


def test_f02_multi_strategy_automated_forward_without_hardcoded_golden_or_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = Path(__file__).parents[2]
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    manifest = bundle / "bundle_manifest.yaml"
    manifest.write_text("bundle_id: fixture_multi\n", encoding="utf-8")

    elig_a = tmp_path / "elig_a.json"
    elig_a.write_text(
        json.dumps(
            {
                "allowed": True,
                "evidence_class": "automated",
                "strategy_id": "etf_momentum_return",
                "strategy_version": "v2",
                "valid_from": "2026-06-01",
                "valid_until": "2027-12-31",
                "forward_start_after": "2026-05-31",
            }
        ),
        encoding="utf-8",
    )
    elig_b = tmp_path / "elig_b.json"
    elig_b.write_text(
        json.dumps(
            {
                "allowed": True,
                "evidence_class": "automated",
                "strategy_id": "etf_momentum_classic",
                "strategy_version": "v1",
                "valid_from": "2026-06-01",
                "valid_until": "2027-12-31",
                "forward_start_after": "2026-05-31",
            }
        ),
        encoding="utf-8",
    )
    policy = tmp_path / "data_policy.json"
    policy.write_text(
        json.dumps(
            {
                "technical_status": "PASS",
                "bundle_manifest_sha256": sha256_file(manifest),
                "bundle_id": "fixture_multi",
            }
        ),
        encoding="utf-8",
    )
    release = tmp_path / "release_manifest.json"
    release.write_text(json.dumps({"release_sha256": "rel_abc123"}), encoding="utf-8")

    monkeypatch.setattr(
        daily_paper,
        "load_technical_evidence_set",
        lambda _: (
            {"evidence_set_id": "ev_multi"},
            {
                "data_policy": policy,
                "eligibility": elig_a,
                "release_manifest": release,
            },
        ),
    )
    monkeypatch.setattr(
        daily_paper,
        "verify_bundle_manifest",
        lambda _: {"status": "PASS", "bundle_id": "fixture_multi"},
    )

    config = DailyPaperConfig(
        schema_version="etf_daily_paper/2.0",
        timezone="Asia/Shanghai",
        state_dir=tmp_path / "state",
        report_dir=tmp_path / "reports",
        mode="personal_paper",
        evidence_mode="automated",
        book_id="multi_strategy_v2",
        initial_capital=1_000_000.0,
        strategies=(
            StrategyAllocation(
                strategy_id="etf_momentum_return",
                version="v2",
                allocation=0.5,
                profile_id="analysis_v2_v2",
                required=True,
                forward_start_after="2026-08-01",
                forward_eligibility=elig_a,
            ),
            StrategyAllocation(
                strategy_id="etf_momentum_classic",
                version="v1",
                allocation=0.5,
                profile_id="jk2bt_v1",
                required=False,
                forward_start_after="2026-08-01",
                forward_eligibility=elig_b,
            ),
        ),
        scenario=ExecutionScenario(
            scenario_id="paper_next_open_v2",
            execution_model="next_open",
            commission_rate=0.0003,
            exchange_fee_rate=0.0001,
            slippage_bps=1.0,
            participation_rate=1.0,
            min_trade_notional=0.0,
            lot_size=100,
        ),
        release_sha256="rel_abc123",
        data_bundle_root=bundle,
        technical_evidence_set=tmp_path / "ev_set",
        universe_memberships=source / "config" / "universe_memberships.yaml",
        strategy_timeout_seconds=30,
    )

    result = run_daily_paper(
        config,
        provider=_provider_through("2026-08-03"),
        registry=discover_installed_strategy_registry(fixture_provider().instrument_master()),
        target_date="2026-08-03",
    )
    strategy_ids = {item["strategy_id"] for item in result["strategies"]}
    assert strategy_ids == {"etf_momentum_return", "etf_momentum_classic"}
    assert result["calendar_id"] == CALENDAR_ID

    # Verify strategy_filter isolates a single strategy
    filtered = run_daily_paper(
        replace(config, state_dir=tmp_path / "state2", report_dir=tmp_path / "reports2"),
        provider=_provider_through("2026-08-03"),
        registry=discover_installed_strategy_registry(fixture_provider().instrument_master()),
        target_date="2026-08-03",
        strategy_filter=("etf_momentum_return",),
    )
    assert [item["strategy_id"] for item in filtered["strategies"]] == ["etf_momentum_return"]


def test_f02_load_daily_config_accepts_v2_schema(tmp_path: Path) -> None:
    cfg = tmp_path / "daily_v2.yaml"
    cfg.write_text(
        """
schema_version: etf_daily_paper/2.0
timezone: Asia/Shanghai
mode: experimental_paper
forward_start_after: "2026-08-15"
strategies:
  - strategy_id: etf_momentum_return
    version: v2
    profile_id: analysis_v2_v2
    enabled: true
    forward_start_after: "2026-09-01"
  - strategy_id: etf_momentum_r2
    version: v1
    profile_id: jk2bt_v1
    enabled: false
""",
        encoding="utf-8",
    )
    loaded = load_daily_config(cfg)
    assert loaded.forward_start_after == "2026-08-15"
    assert loaded.strategies[0].enabled is True
    assert loaded.strategies[0].forward_start_after == "2026-09-01"
    assert loaded.strategies[1].enabled is False


# ---------------------------------------------------------------------------
# F-03: Config-Driven Universe Resolution & Multi-Source Failover
# ---------------------------------------------------------------------------
class _StubFetcher:
    def __init__(self, source_id: str, behavior: list[pd.DataFrame | Exception]) -> None:
        self.source_id = source_id
        self._behavior = list(behavior)
        self.calls = 0

    def fetch_daily(
        self, security_code: str, start: str, end: str, *, include_ohlc: bool = False
    ) -> pd.DataFrame:
        self.calls += 1
        outcome = self._behavior[min(self.calls - 1, len(self._behavior) - 1)]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome.copy()


def test_f03_resolve_universe_symbols_reads_yaml_and_deduplicates() -> None:
    repo = Path(__file__).parents[2]
    plan = resolve_universe_symbols(repo / "config" / "universe_memberships.yaml")
    assert len(plan.universe_names) >= 7
    assert "510300.SH" in plan.tradable_codes
    assert len(plan.registry_digest) == 64
    assert to_tencent_symbol("510300.SH") == "sh510300"
    assert to_tencent_symbol("159915.SZ") == "sz159915"
    assert to_eastmoney_secid("510300.SH") == "1.510300"
    assert to_eastmoney_secid("159915.SZ") == "0.159915"


def test_f03_failover_retries_with_backoff_and_falls_back_to_secondary() -> None:
    sample = pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-08-03")],
            "open": [4.0],
            "close": [4.05],
            "amount": [1e7],
        }
    )
    primary = _StubFetcher("tencent_fqkline", [TimeoutError("429"), TimeoutError("503")])
    secondary = _StubFetcher("eastmoney_kline", [sample])
    sleeps: list[float] = []

    fetcher = FailoverMarketDataFetcher(
        [primary, secondary],
        max_retries=2,
        backoff_base=1.0,
        sleep_fn=sleeps.append,
    )
    res = fetcher.fetch_daily("510300.SH", "2026-08-01", "2026-08-03", prev_close=4.0)
    assert res.source_id == "eastmoney_kline"
    assert res.failover_used is True
    assert primary.calls == 2
    assert secondary.calls == 1
    assert sleeps == [1.0]
    assert res.warnings == ()


def test_f03_price_continuity_flags_abnormal_jump() -> None:
    frame = pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-08-03")],
            "close": [6.0],
        }
    )
    warnings = validate_price_continuity(4.0, frame, max_jump_pct=0.25)
    assert len(warnings) == 1
    assert "price_jump_exceeds_25pct" in warnings[0]


@pytest.mark.requires_strategy_lab
def test_f01_f02_daily_paper_runs_on_2027_trading_session(tmp_path: Path) -> None:
    source = Path(__file__).parents[2]
    prov = fixture_provider()
    prices = prov.price_panel.copy()
    prices["trade_date"] = pd.to_datetime(prices["trade_date"])
    last_rows = prices[prices["trade_date"] == prices["trade_date"].max()].copy()
    last_rows["trade_date"] = pd.Timestamp("2027-06-01")
    prov_2027 = FixtureProvider(prov.instruments, pd.concat([prices, last_rows], ignore_index=True))
    cfg = DailyPaperConfig(
        schema_version="etf_daily_paper/2.0",
        timezone="Asia/Shanghai",
        state_dir=tmp_path / "state",
        report_dir=tmp_path / "reports",
        mode="experimental_paper",
        book_id="test_2027_calendar",
        initial_capital=1_000_000.0,
        strategies=(
            StrategyAllocation(
                strategy_id="etf_momentum_return",
                version="v2",
                allocation=1.0,
                profile_id="analysis_v2_v2",
                required=True,
            ),
        ),
        scenario=ExecutionScenario(
            scenario_id="paper_next_open_v2",
            execution_model="next_open",
            participation_rate=1.0,
            min_trade_notional=0.0,
            auto_size_down_for_fees=True,
        ),
        universe_memberships=source / "config" / "universe_memberships.yaml",
        strategy_timeout_seconds=30,
        hard_risk_blocks=False,
    )
    res = run_daily_paper(
        cfg,
        provider=prov_2027,
        registry=discover_installed_strategy_registry(fixture_provider().instrument_master()),
        target_date="2027-06-01",
    )
    assert res["status"] == "PASS"
    assert res["trade_date"] == "2027-06-01"
