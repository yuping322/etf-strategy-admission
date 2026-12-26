from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pandas as pd
import pytest

import etf_strategy_admission.daily_paper as daily_paper
from etf_strategy_admission.artifacts import sha256_file
from etf_strategy_admission.config import StrategyAllocation
from etf_strategy_admission.daily_paper import (
    DailyPaperConfig,
    _materialize_initial_forward_recovery,
    run_daily_paper,
)
from etf_strategy_admission.daily_report import render_daily_report
from etf_strategy_admission.data.fixture_provider import FixtureProvider
from etf_strategy_admission.forward import load_forward_daily_pnl
from etf_strategy_admission.models import ExecutionScenario
from etf_strategy_admission.registry import discover_installed_strategy_registry
from etf_strategy_admission.runner_support import fixture_provider


def _config(tmp_path: Path, source: Path) -> DailyPaperConfig:
    return DailyPaperConfig(
        schema_version="etf_daily_paper/1.0",
        timezone="Asia/Shanghai",
        state_dir=tmp_path / "state",
        report_dir=tmp_path / "reports",
        mode="experimental_paper",
        book_id="test_forward_v4",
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
            commission_rate=0.0003,
            exchange_fee_rate=0.0001,
            slippage_bps=1.0,
            participation_rate=1.0,
            min_trade_notional=0.0,
            lot_size=100,
            policy_id="etf_execution_policy",
            policy_version="2.0",
            auto_size_down_for_fees=True,
        ),
        universe_memberships=source / "config" / "universe_memberships.yaml",
        strategy_timeout_seconds=30,
        hard_risk_blocks=False,
    )


def _provider_through(date: str) -> FixtureProvider:
    provider = fixture_provider()
    prices = provider.price_panel.copy()
    prices["trade_date"] = pd.to_datetime(prices["trade_date"])
    return FixtureProvider(
        provider.instruments,
        prices.loc[prices["trade_date"].le(pd.Timestamp(date))].copy(),
    )


@pytest.mark.requires_strategy_lab
def test_two_session_forward_settles_at_real_next_open_and_renders_ledgers(
    tmp_path: Path,
) -> None:
    source = Path(__file__).parents[2]
    config = _config(tmp_path, source)
    registry = discover_installed_strategy_registry(fixture_provider().instrument_master())
    first = run_daily_paper(
        config,
        provider=_provider_through("2026-08-03"),
        registry=registry,
        target_date="2026-08-03",
    )
    assert first["status"] == "PASS"
    assert first["strategies"][0]["phase"] == "T_PLANNED"
    session = (
        tmp_path / "state" / "paper" / "strategy_id=etf_momentum_return" / "trade_date=2026-08-03"
    )
    assert (session / "plan_manifest.json").exists()
    assert not (session / "settlement_manifest.json").exists()

    second = run_daily_paper(
        config,
        provider=_provider_through("2026-08-04"),
        registry=registry,
        target_date="2026-08-04",
    )
    assert second["status"] == "PASS"
    assert second["strategies"][0]["settlement_date"] == "2026-08-04"
    execution = pd.read_parquet(session / "execution.parquet")
    expected_open = (
        _provider_through("2026-08-04")
        .price_panel.loc[lambda frame: pd.to_datetime(frame["trade_date"]).eq("2026-08-04")]
        .set_index("security_code")["open"]
    )
    # Execution Record 1.0 uses the canonical uppercase status vocabulary.
    filled = execution.loc[execution["execution_status"].str.upper().isin(["FILLED", "PARTIAL"])]
    assert not filled.empty
    for row in filled.itertuples():
        assert float(row.reference_price) == float(expected_open.loc[row.security_code])
    daily = pd.read_parquet(session / "daily_portfolio_pnl.parquet")
    assert abs(float(daily.iloc[-1]["nav_close"]) - float(daily.iloc[-1]["nav"])) < 1e-9
    assert (tmp_path / "state" / "paper_book_config.json").exists()
    collected = load_forward_daily_pnl(
        tmp_path / "state" / "paper", "etf_momentum_return", config.initial_capital
    )
    assert not collected.empty
    assert "valid_forward_session" in collected
    assert not collected["valid_forward_session"].any()

    job = tmp_path / "state" / "jobs" / f"job_id={second['job_id']}" / "manifest.json"
    report = render_daily_report(job, tmp_path / "reports")
    content = report.read_text(encoding="utf-8")
    strategy_content = (report.parent / "strategy_id=etf_momentum_return.html").read_text(
        encoding="utf-8"
    )
    assert "NAV placeholder" not in content
    assert "TargetPortfolioIntent" in strategy_content
    assert "Executions / rejects / partial fills" in strategy_content
    report_manifest = json.loads((report.parent / "manifest.json").read_text(encoding="utf-8"))
    assert report_manifest["schema_version"] == "daily_paper_report/2.0"
    assert report_manifest["artifacts"]


def test_exchange_closed_and_stale_data_do_not_mutate_book(tmp_path: Path) -> None:
    source = Path(__file__).parents[2]
    config = _config(tmp_path, source)
    registry = discover_installed_strategy_registry(fixture_provider().instrument_master())
    closed = run_daily_paper(
        config,
        provider=_provider_through("2026-07-31"),
        registry=registry,
        target_date="2026-08-01",
    )
    assert closed["status"] == "NO_NEW_SESSION"
    stale = run_daily_paper(
        config,
        provider=_provider_through("2026-07-31"),
        registry=registry,
        target_date="2026-08-03",
    )
    assert stale["status"] == "DATA_BLOCKED"
    assert stale["reason"] == "stale_market_data"
    assert not (tmp_path / "state" / "paper").exists()


def test_terminal_job_isolated_by_release_hash(tmp_path: Path) -> None:
    source = Path(__file__).parents[2]
    registry = discover_installed_strategy_registry(fixture_provider().instrument_master())
    first = run_daily_paper(
        replace(_config(tmp_path, source), release_sha256="a" * 64),
        provider=_provider_through("2026-07-31"),
        registry=registry,
        target_date="2026-08-01",
    )
    second = run_daily_paper(
        replace(_config(tmp_path, source), release_sha256="b" * 64),
        provider=_provider_through("2026-07-31"),
        registry=registry,
        target_date="2026-08-01",
    )
    assert first["job_id"] != second["job_id"]
    assert first["release_sha256"] != second["release_sha256"]


@pytest.mark.requires_strategy_lab
def test_forward_rejects_legacy_v3_book_root(tmp_path: Path) -> None:
    source = Path(__file__).parents[2]
    config = _config(tmp_path, source)
    legacy = tmp_path / "state" / "paper" / "strategy_id=etf_momentum_return"
    legacy.mkdir(parents=True)
    (legacy / "state.json").write_text('{"schema_version":"paper_book_state/2.0"}')
    result = run_daily_paper(
        config,
        provider=_provider_through("2026-08-03"),
        registry=discover_installed_strategy_registry(fixture_provider().instrument_master()),
        target_date="2026-08-03",
    )
    assert result["status"] == "FAILED"
    assert result["strategies"][0]["status"] == "BLOCKED_ACCOUNTING"


def test_initial_missed_forward_date_is_engineering_recovery(tmp_path: Path) -> None:
    source = Path(__file__).parents[2]
    config = _config(tmp_path, source)
    _materialize_initial_forward_recovery(
        config,
        tmp_path / "state" / "paper",
        pd.Timestamp("2026-08-03"),
        pd.Timestamp("2026-08-04"),
    )
    plan = (
        tmp_path
        / "state"
        / "paper"
        / "strategy_id=etf_momentum_return"
        / "trade_date=2026-08-03"
        / "plan_manifest.json"
    )
    payload = json.loads(plan.read_text(encoding="utf-8"))
    assert payload["evidence_class"] == "engineering"
    assert payload["blocks"] == ["MISSED_FORWARD_SESSION"]
    assert payload["action"] == "NO_POSITION"


def test_trading_date_projects_aware_timestamps_to_local_session_date() -> None:
    assert daily_paper._trading_date("2026-08-01", timezone="Asia/Shanghai") == pd.Timestamp(
        "2026-08-01"
    )
    assert daily_paper._trading_date(
        "2026-08-01T00:00:00+00:00", timezone="Asia/Shanghai"
    ) == pd.Timestamp("2026-08-01")
    assert daily_paper._trading_date(
        "2026-07-31T16:00:00+00:00", timezone="Asia/Shanghai"
    ) == pd.Timestamp("2026-08-01")


def test_post_bundle_known_at_decision_timing_waits_for_capture() -> None:
    known_at = pd.Timestamp("2026-08-28T20:30:07+08:00")

    decision = daily_paper._decision_timestamp(
        pd.Timestamp("2026-08-28"),
        pd.Timestamp("2026-08-31"),
        known_at=known_at,
        timing_version=daily_paper.POST_BUNDLE_KNOWN_AT_TIMING_VERSION,
    )

    assert pd.Timestamp(decision) == known_at
    # Delayed catch-up after next open clamps to as_of post-close (15:05 CST).
    clamped = daily_paper._decision_timestamp(
        pd.Timestamp("2026-08-28"),
        pd.Timestamp("2026-08-31"),
        known_at=pd.Timestamp("2026-08-31T09:30:00+08:00"),
        timing_version=daily_paper.POST_BUNDLE_KNOWN_AT_TIMING_VERSION,
    )
    assert pd.Timestamp(clamped) == pd.Timestamp("2026-08-28T15:05:00+08:00")
    with pytest.raises(ValueError, match="must precede"):
        daily_paper._decision_timestamp(
            pd.Timestamp("2026-08-31"),
            pd.Timestamp("2026-08-31"),
            known_at=pd.Timestamp("2026-08-31T16:00:00+08:00"),
            timing_version=daily_paper.POST_BUNDLE_KNOWN_AT_TIMING_VERSION,
        )


@pytest.mark.requires_strategy_lab
def test_automated_forward_accepts_utc_eligibility_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = Path(__file__).parents[2]
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    manifest = bundle / "bundle_manifest.yaml"
    manifest.write_text("bundle_id: fixture\n", encoding="utf-8")
    eligibility = tmp_path / "forward_eligibility.json"
    eligibility.write_text(
        json.dumps(
            {
                "allowed": True,
                "evidence_class": "automated",
                "strategy_id": "etf_momentum_return",
                "strategy_version": "v2",
                "valid_from": "2026-08-01T00:00:00+00:00",
                "valid_until": "2099-12-31T23:59:59+00:00",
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
                "bundle_id": "fixture",
            }
        ),
        encoding="utf-8",
    )
    release = tmp_path / "release_manifest.json"
    release.write_text(json.dumps({"release_sha256": "release"}), encoding="utf-8")
    monkeypatch.setattr(
        daily_paper,
        "load_technical_evidence_set",
        lambda _: (
            {},
            {
                "eligibility": eligibility,
                "data_policy": policy,
                "release_manifest": release,
            },
        ),
    )
    monkeypatch.setattr(
        daily_paper,
        "verify_bundle_manifest",
        lambda _: {"status": "PASS", "bundle_id": "fixture"},
    )
    config = replace(
        _config(tmp_path, source),
        mode="personal_paper",
        evidence_mode="automated",
        release_sha256="release",
        decision_timing_version=daily_paper.POST_BUNDLE_KNOWN_AT_TIMING_VERSION,
        technical_evidence_set=tmp_path / "technical_evidence_set.json",
        data_bundle_root=bundle,
    )
    provider = _provider_through("2026-08-03")
    prices = provider.price_panel.copy()
    prices["known_at"] = pd.to_datetime(prices["trade_date"]).dt.tz_localize(
        "Asia/Shanghai"
    ) + pd.Timedelta(hours=20, minutes=30)
    pit_provider = FixtureProvider(provider.instruments, prices)

    result = run_daily_paper(
        config,
        provider=pit_provider,
        registry=discover_installed_strategy_registry(fixture_provider().instrument_master()),
        target_date="2026-08-03",
    )

    assert result["status"] in {"PASS", "PARTIAL"}
    assert result["job_id"].startswith("daily_paper_2026-08-03_")
    assert result["strategies"][0]["status"] != "FAILED"
    assert "intent_rejected:PIT_LEAK" not in result["strategies"][0]["blocks"]


@pytest.mark.requires_strategy_lab
def test_recovery_marks_previous_execution_late_and_never_backdates_evidence(
    tmp_path: Path,
) -> None:
    source = Path(__file__).parents[2]
    config = _config(tmp_path, source)
    for day in ("2026-07-31", "2026-08-04"):
        run = run_daily_paper(
            config,
            provider=_provider_through(day),
            registry=discover_installed_strategy_registry(fixture_provider().instrument_master()),
            target_date=day,
        )
        assert run["status"] == "PASS"
    root = tmp_path / "state/paper/strategy_id=etf_momentum_return"
    late = json.loads((root / "trade_date=2026-07-31/settlement_manifest.json").read_text())
    assert late["settlement_date"] == "2026-08-03"
    assert late["operational_timeliness"] == "LATE_SETTLEMENT"
    gap = json.loads((root / "trade_date=2026-08-03/plan_manifest.json").read_text())
    assert gap["blocks"] == ["MISSED_FORWARD_SESSION"]
    assert gap["evidence_class"] == "engineering"
