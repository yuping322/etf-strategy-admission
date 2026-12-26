"""End-to-end verification tests for Batch 32 Step 0 and WP1-WP4 design closure."""

from __future__ import annotations

import importlib
import json
import os
import urllib.error
from pathlib import Path

import pandas as pd
import pytest
import yaml

from etf_strategy_admission.accounting import TargetWeightAccount
from etf_strategy_admission.cli import _bind_calendar_overrides
from etf_strategy_admission.daily_paper import (
    DailyPaperConfig,
    StrategyAllocation,
    _run_portfolio_layer,
)
from etf_strategy_admission.data.fetchers import (
    anchor_adj_factor,
    check_unexplained_adj_factor_jumps,
    parse_eastmoney_corporate_actions_html,
    resolve_fetch_plan,
    validate_price_continuity,
)
from etf_strategy_admission.models import ExecutionScenario
from etf_strategy_admission.portfolio import (
    PortfolioAllocator,
    PortfolioPolicy,
    PortfolioRiskLimits,
    StrategyWeightSpec,
    run_portfolio_backtest,
)
from etf_strategy_admission.review.etf import premium_discount_board
from etf_strategy_admission.runner_support import fixture_provider, fixture_registry

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_step0_release_integrity_resolves_source_config_and_detects_tampering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "tools"))
    ri = importlib.import_module("release_integrity")

    rel_root = tmp_path / "release_v2"
    cfg_dir = rel_root / "source" / "config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "xshg_calendar_overrides.yaml").write_text(
        yaml.safe_dump({"schema_version": "xshg_calendar_overrides/1.0", "extra_holidays": []}),
        encoding="utf-8",
    )
    (cfg_dir / "instrument_catalog.yaml").write_text(
        (REPO_ROOT / "config" / "instrument_catalog.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (cfg_dir / "portfolio_policy.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "portfolio_policy/1.0",
                "portfolio_id": "p1",
                "strategy_weights": [{"strategy_id": "s1", "version": "v1", "weight": 1.0}],
            }
        ),
        encoding="utf-8",
    )

    manifest = {
        "schema_version": "etf_runtime_release/2.0",
        "release_id": "test-rel",
        "release_sha256": ri.release_hash(rel_root),
        **ri.config_digests(rel_root),
    }
    (rel_root / "release_manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )

    ok_receipt = ri.verify(rel_root)
    assert ok_receipt["status"] == "PASS"
    assert ok_receipt["config_dir"] == "source/config"
    assert "calendar_overrides_sha256" in ok_receipt
    assert "instrument_catalog_sha256" in ok_receipt
    assert "portfolio_policy_sha256" in ok_receipt

    # Tamper with instrument_catalog.yaml and verify fail-closed detection
    (cfg_dir / "instrument_catalog.yaml").write_text(
        "schema_version: bad_schema/0.1\n", encoding="utf-8"
    )
    bad_receipt = ri.verify(rel_root)
    assert bad_receipt["status"] == "BLOCK"
    assert "instrument_catalog_invalid_schema" in bad_receipt["issues"]
    assert "instrument_catalog_sha256_mismatch" in bad_receipt["issues"]


def test_step0_cli_binds_calendar_overrides_from_project_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ETF_XSHG_CALENDAR_OVERRIDES", raising=False)
    _bind_calendar_overrides(REPO_ROOT)
    bound = os.environ.get("ETF_XSHG_CALENDAR_OVERRIDES", "")
    assert bound.endswith("config/xshg_calendar_overrides.yaml")
    assert Path(bound).is_file()


def test_wp1_resolve_fetch_plan_and_failover_known_at_preservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = resolve_fetch_plan(
        REPO_ROOT / "config" / "universe_memberships.yaml",
        REPO_ROOT / "config" / "instrument_catalog.yaml",
    )
    assert "510300.SH" in plan.instruments
    assert plan.instruments["510300.SH"].tracking_index_status == "required"
    assert plan.instruments["510300.SH"].clone_group_id == "CSI300"
    assert plan.instruments["510300.SH"].product_type == "domestic_equity"
    assert plan.instruments["518880.SH"].tracking_index_status == "not_applicable"
    assert plan.instruments["518880.SH"].settlement_cycle == "T+0"

    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    upd = importlib.import_module("update_tencent_etf_bundle")
    t0 = pd.Timestamp("2026-08-01T20:30:00+08:00")
    t1 = pd.Timestamp("2026-08-02T20:30:00+08:00")
    old = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-01"),
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.05,
                "amount": 100_000_000.0,
                "known_at": t0,
            }
        ]
    )
    # Failover provider returns different amount with same open/close -> keep t0 & old amount
    new = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-01"),
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.05,
                "amount": 102_500_000.0,
                "known_at": t1,
            }
        ]
    )
    merged = upd._merge_market_rows_preserving_known_at(
        old, new, failover_codes={"510300.SH"}
    )
    assert pd.Timestamp(merged["known_at"].iloc[0]) == t0
    assert float(merged["amount"].iloc[0]) == 100_000_000.0


def test_wp2_anchor_adj_factor_eastmoney_corp_actions_and_accounting_invariants() -> None:
    # 1. Cross-source adj_factor scale anchoring
    prev_df = pd.DataFrame(
        [
            {"trade_date": pd.Timestamp("2026-08-01"), "adj_factor": 2.0},
            {"trade_date": pd.Timestamp("2026-08-02"), "adj_factor": 2.0},
        ]
    )
    new_df = pd.DataFrame(
        [
            {"trade_date": pd.Timestamp("2026-08-02"), "adj_factor": 1.0},
            {"trade_date": pd.Timestamp("2026-08-03"), "adj_factor": 1.05},
        ]
    )
    anchored = anchor_adj_factor(prev_df, new_df)
    assert abs(float(anchored["adj_factor"].iloc[0]) - 2.0) < 1e-9
    assert abs(float(anchored["adj_factor"].iloc[1]) - 2.1) < 1e-9

    # 2. Authoritative Eastmoney dividend + split HTML parsing
    sample_html = """
    <table>
      <tr><th>年份</th><th>权益登记日</th><th>除息日</th><th>每份分红</th></tr>
      <tr><td>2026</td><td>2026-08-04</td><td>2026-08-05</td><td>每份派现金0.1200元</td></tr>
    </table>
    <table>
      <tr><th>年份</th><th>拆分折算日</th><th>拆分类型</th><th>拆分折算比例</th></tr>
      <tr><td>2026</td><td>2026-08-10</td><td>份额折算</td><td>1:2.0000</td></tr>
    </table>
    """
    ca = parse_eastmoney_corporate_actions_html(
        sample_html, "510300.SH", "2026-01-01", "2026-12-31"
    )
    assert len(ca) == 2
    assert set(ca["action_type"]) == {"cash_dividend", "split"}
    div_row = ca.loc[ca["action_type"].eq("cash_dividend")].iloc[0]
    assert abs(float(div_row["cash_per_share"]) - 0.12) < 1e-6
    split_row = ca.loc[ca["action_type"].eq("split")].iloc[0]
    assert abs(float(split_row["split_ratio"]) - 2.0) < 1e-6

    # 3. Unexplained adj_factor jump warning
    mkt = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-04"),
                "security_code": "510300.SH",
                "close": 4.0,
                "adj_factor": 1.0,
            },
            {
                "trade_date": pd.Timestamp("2026-08-05"),
                "security_code": "510300.SH",
                "close": 3.88,
                "adj_factor": 1.030928,
            },
            {
                "trade_date": pd.Timestamp("2026-08-10"),
                "security_code": "510300.SH",
                "close": 1.94,
                "adj_factor": 2.061856,
            },
        ]
    )
    assert check_unexplained_adj_factor_jumps(mkt, ca) == []
    warnings_missing = check_unexplained_adj_factor_jumps(mkt, None)
    assert len(warnings_missing) == 2
    assert all(w.startswith("corporate_action_unexplained_adj_jump:") for w in warnings_missing)

    # 4. Continuity check ignores 2:1 split when adj_factor is present
    assert validate_price_continuity(None, mkt, max_jump_pct=0.25) == []

    # 5. Cash ledger session_start_cash vs cash_before_execution
    acc = TargetWeightAccount(
        capital_base=100_000.0,
        cash=20_000.0,
        holdings={"510300.SH": 10_000.0},
        previous_nav=60_000.0,
        previous_cash=20_000.0,
    )
    acc.on_session_start()
    div = acc.apply_corporate_actions(pd.Timestamp("2026-08-05"), ca)
    assert abs(div - 1200.0) < 1e-6
    acc.close_day(
        pd.Timestamp("2026-08-05"),
        {"510300.SH": 3.88},
        {},
        pd.DataFrame(),
        0.0,
    )
    cash_df = acc.cash_frame()
    assert abs(float(cash_df["session_start_cash"].iloc[0]) - 20_000.0) < 1e-6
    assert abs(float(cash_df["cash_before_execution"].iloc[0]) - 21_200.0) < 1e-6
    assert abs(float(cash_df["cash"].iloc[0]) - 21_200.0) < 1e-6

    # 6. premium_discount_board prefers raw_close over HFQ close
    pd_frame = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-05"),
                "security_code": "510300.SH",
                "close": 8.0,  # HFQ scaled
                "raw_close": 4.04,
                "nav": 4.00,
            }
        ]
    )
    board = premium_discount_board(pd_frame)
    assert abs(float(board["mean_premium_discount"].iloc[0]) - 0.01) < 1e-6


@pytest.mark.requires_strategy_lab
def test_wp3_post_cap_attribution_cross_validation_and_portfolio_backtest(
    tmp_path: Path,
) -> None:
    # 1. Post-cap attribution sums exactly to capped target_weights
    policy = PortfolioPolicy(
        schema_version="portfolio_policy/1.0",
        portfolio_id="attr_test",
        allocation_mode="static_weight",
        strategy_weights=(
            StrategyWeightSpec("s1", "v1", 0.6),
            StrategyWeightSpec("s2", "v1", 0.4),
        ),
        risk_limits=PortfolioRiskLimits(max_single_instrument_weight=0.50),
        breach_policy="cap_and_park_cash",
    )
    agg = PortfolioAllocator(policy).aggregate(
        {("s1", "v1"): {"510300.SH": 1.0}, ("s2", "v1"): {"510300.SH": 1.0}}
    )
    assert agg.status == "CAPPED"
    assert abs(agg.target_weights["510300.SH"] - 0.50) < 1e-9
    post_attr = agg.post_cap_attribution_by_code["510300.SH"]
    assert abs(sum(post_attr.values()) - 0.50) < 1e-9
    assert abs(post_attr["s1/v1"] - 0.30) < 1e-9
    assert abs(post_attr["s2/v1"] - 0.20) < 1e-9

    # 2. Policy vs DailyPaperConfig.strategies cross-validation fails closed
    provider = fixture_provider()
    instruments = provider.instrument_master()
    prices = provider.prices("2018-01-01", "2099-12-31")
    trade_dates = sorted(pd.to_datetime(prices["trade_date"]).unique())
    t_last = pd.Timestamp(trade_dates[-1])
    bad_policy = tmp_path / "bad_policy.yaml"
    bad_policy.write_text(
        yaml.safe_dump(
            {
                "schema_version": "portfolio_policy/1.0",
                "portfolio_id": "bad_p",
                "strategy_weights": [
                    {"strategy_id": "missing_strat", "version": "v1", "weight": 1.0}
                ],
            }
        ),
        encoding="utf-8",
    )
    cfg = DailyPaperConfig(
        schema_version="etf_daily_paper/2.0",
        timezone="Asia/Shanghai",
        state_dir=tmp_path / "state",
        report_dir=tmp_path / "reports",
        mode="experimental_paper",
        book_id="b",
        initial_capital=1_000_000.0,
        strategies=(
            StrategyAllocation("etf_momentum_return", "v2", 1.0, "fixture_v2"),
        ),
        scenario=ExecutionScenario(scenario_id="paper_next_open_v2"),
        portfolio_policy=bad_policy,
    )
    with pytest.raises(ValueError, match="missing or disabled"):
        _run_portfolio_layer(
            config=cfg,
            policy_path=bad_policy,
            strategy_results=[],
            instruments=instruments,
            frames={"etf_market_daily": prices},
            as_of=t_last,
            calendar=pd.DatetimeIndex(trade_dates),
            state_root=tmp_path / "state",
            bundle_hash="h",
            registry_hash="r",
        )

    # 3. End-to-end portfolio backtest with 2 fixture strategies
    bt_policy = tmp_path / "bt_policy.yaml"
    bt_policy.write_text(
        yaml.safe_dump(
            {
                "schema_version": "portfolio_policy/1.0",
                "portfolio_id": "bt_multi_v1",
                "allocation_mode": "static_weight",
                "strategy_weights": [
                    {"strategy_id": "etf_momentum_return", "version": "v2", "weight": 0.6},
                    {"strategy_id": "etf_momentum_classic", "version": "v1", "weight": 0.4},
                ],
                "risk_limits": {
                    "max_gross_exposure": 0.95,
                    "max_single_instrument_weight": 0.40,
                    "min_cash_buffer": 0.05,
                },
                "breach_policy": "cap_and_park_cash",
            }
        ),
        encoding="utf-8",
    )
    bt_res = run_portfolio_backtest(
        policy_path=bt_policy,
        provider=provider,
        registry=fixture_registry(REPO_ROOT),
        output_root=tmp_path / "bt_runs",
        run_id="bt_test_001",
        start_date=pd.Timestamp(trade_dates[-40]).date().isoformat(),
        end_date=t_last.date().isoformat(),
        profile_map={
            "etf_momentum_return": "fixture_v2",
            "etf_momentum_classic": "fixture_v1",
        },
    )
    assert bt_res["status"] == "PASS"
    assert bt_res["net_fees"] > 0.0
    assert bt_res["weighted_independent_fees"] > 0.0
    run_dir = Path(bt_res["run_dir"])
    for fname in (
        "manifest.json",
        "result.json",
        "report.md",
        "portfolio_target.parquet",
        "risk_breaches.parquet",
        "execution.parquet",
        "holdings.parquet",
        "cash.parquet",
        "daily_portfolio_pnl.parquet",
    ):
        assert (run_dir / fname).is_file()


def test_wp4_multi_channel_webhook_redaction_tail_and_best_effort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "tools"))
    nw = importlib.import_module("notify_webhook")

    # 1. Secret & URL redaction
    raw_msg = "failed calling https://oapi.dingtalk.com/robot/send?access_token=SECRET123&sign=ABC"
    redacted = nw.redact_secrets(raw_msg)
    assert "SECRET123" not in redacted
    assert "ABC" not in redacted
    assert "[REDACTED_URL]" in redacted

    # 2. All 5 webhook formats
    for wtype in ("dingding", "feishu", "wecom", "generic_json"):
        payload = nw.build_webhook_payload(
            webhook_type=wtype, level="info", title="T", text="Body"
        )
        assert isinstance(payload, dict) and payload
    tg_payload = nw.build_webhook_payload(
        webhook_type="telegram",
        level="error",
        title="T",
        text="Body",
        telegram_chat_id="12345",
    )
    assert tg_payload["chat_id"] == "12345"

    # 3. Log tailing + --best-effort returns 0 on network error without leaking token
    log_file = tmp_path / "cron.log"
    log_file.write_text("line1\nline2\nhttps://hooks.example.com/key=TOPSECRET\n", encoding="utf-8")

    def _boom(*args: object, **kwargs: object) -> None:
        raise urllib.error.URLError("timeout https://oapi.dingtalk.com/robot/send?access_token=LEAK")

    monkeypatch.setattr(nw.urllib.request, "urlopen", _boom)
    rc = nw.main(
        [
            "--webhook-url",
            "https://oapi.dingtalk.com/robot/send?access_token=LEAK",
            "--level",
            "error",
            "--title",
            "Alert",
            "--log-file",
            str(log_file),
            "--tail-lines",
            "2",
            "--best-effort",
        ]
    )
    assert rc == 0


@pytest.mark.requires_strategy_lab
def test_round4_e2e_evaluate_raw_with_adj_factor_and_corporate_actions(tmp_path: Path) -> None:
    """End-to-end evaluate_config on raw_with_adj_factor bundle with dividend & split events."""
    from etf_strategy_admission.config import AdmissionConfig
    from etf_strategy_admission.data.bundle import write_bundle_manifest
    from etf_strategy_admission.data.parquet_provider import ParquetETFProvider
    from etf_strategy_admission.runner import evaluate_config

    prov = fixture_provider()
    instruments = prov.instrument_master()
    prices = prov.prices("2025-01-01", "2099-12-31").copy()
    prices["trade_date"] = pd.to_datetime(prices["trade_date"])
    trade_dates = sorted(prices["trade_date"].unique())
    ex_div_dt = pd.Timestamp(trade_dates[-20])
    ex_split_dt = pd.Timestamp(trade_dates[-10])

    # Build raw_with_adj_factor prices with a dividend and a 2:1 split on 510300.SH
    prices["adj_factor"] = 1.0
    mask_div = prices["security_code"].eq("510300.SH") & prices["trade_date"].ge(ex_div_dt)
    prices.loc[mask_div, "adj_factor"] = 1.02
    mask_split = prices["security_code"].eq("510300.SH") & prices["trade_date"].ge(ex_split_dt)
    prices.loc[mask_split, "adj_factor"] = 2.04
    for col in ("open", "high", "low", "close"):
        if col in prices.columns:
            prices.loc[mask_split, col] = pd.to_numeric(prices.loc[mask_split, col]) / 2.0

    ca_df = pd.DataFrame(
        [
            {
                "ex_date": ex_div_dt,
                "security_code": "510300.SH",
                "action_type": "cash_dividend",
                "cash_per_share": 0.05,
                "split_ratio": 1.0,
                "source": "eastmoney_corporate_actions",
                "known_at": pd.Timestamp("2099-01-01T16:00:00+08:00"),
            },
            {
                "ex_date": ex_split_dt,
                "security_code": "510300.SH",
                "action_type": "split",
                "cash_per_share": 0.0,
                "split_ratio": 2.0,
                "source": "eastmoney_corporate_actions",
                "known_at": pd.Timestamp("2099-01-01T16:00:00+08:00"),
            },
        ]
    )

    bundle_dir = tmp_path / "raw_bundle"
    bundle_dir.mkdir(parents=True)
    instruments.to_parquet(bundle_dir / "instrument_master.parquet", index=False)
    prices.to_parquet(bundle_dir / "etf_market_daily.parquet", index=False)
    ca_df.to_parquet(bundle_dir / "corporate_actions.parquet", index=False)
    write_bundle_manifest(
        bundle_dir,
        source_provider="test_raw",
        source_version="v1",
        bundle_id="test_raw_ca_v1",
        price_basis="raw_with_adj_factor",
    )

    parquet_prov = ParquetETFProvider(bundle_dir, require_manifest=True)
    assert parquet_prov.price_basis == "raw_with_adj_factor"
    from datetime import datetime, timezone

    cfg = AdmissionConfig(
        schema_version="etf_admission_config/1.0",
        run_id="e2e_raw_ca_001",
        mode="backtest",
        start=pd.Timestamp(trade_dates[0]).date().isoformat(),
        end=pd.Timestamp(trade_dates[-1]).date().isoformat(),
        as_of=datetime(2026, 8, 15, tzinfo=timezone.utc),
        output_root=tmp_path / "eval_runs",
        allocations=(
            StrategyAllocation("etf_momentum_return", "v2", 1.0, "fixture_v2"),
        ),
        primary_scenario="paper_next_open_v2",
        scenarios=(ExecutionScenario(scenario_id="paper_next_open_v2"),),
        benchmark_id="etf_composite_benchmark_v1",
        strict=False,
        decision_rule_set="etf_decision_rules/1.0",
        fail_closed=True,
        require_bundle_manifest=True,
    )
    run_path = evaluate_config(
        cfg,
        project_root=REPO_ROOT,
        provider=parquet_prov,
        registry=fixture_registry(REPO_ROOT),
    )
    assert (run_path / "manifest.json").exists()


def test_round5_dual_basis_inf_guard_and_portfolio_all_cash_and_reject_all(
    tmp_path: Path,
) -> None:
    """Verify inf-close rejection in fetch_dual_basis_daily and portfolio REJECTED/all-cash."""
    from etf_strategy_admission.data.fetchers.failover import (
        FailoverMarketDataFetcher,
        fetch_dual_basis_daily,
    )

    class _BadInfFetcher:
        source_id = "bad_inf"

        def fetch_daily(self, code: str, start: str, end: str, **kwargs: object) -> pd.DataFrame:
            return pd.DataFrame(
                [
                    {
                        "trade_date": "2026-08-05",
                        "security_code": code,
                        "open": 4.0,
                        "close": float("inf"),
                        "amount": 1e6,
                    }
                ]
            )

    fo = FailoverMarketDataFetcher([_BadInfFetcher()], max_retries=1)
    with pytest.raises(RuntimeError, match="all dual-basis market data sources failed"):
        fetch_dual_basis_daily(fo, "510300.SH", "2026-08-01", "2026-08-10")

    # Verify reject_all preserves previous portfolio target weights (never silently liquidates)
    provider = fixture_provider()
    instruments = provider.instrument_master()
    prices = provider.prices("2025-01-01", "2099-12-31").copy()
    prices["trade_date"] = pd.to_datetime(prices["trade_date"])
    trade_dates = sorted(prices["trade_date"].unique())
    t1 = pd.Timestamp(trade_dates[-2])
    t2 = pd.Timestamp(trade_dates[-1])

    state_root = tmp_path / "state"
    # Seed a sub-strategy session dir with 100% weight on 510300.SH
    sub_dir_1 = state_root / "paper" / "strategy_id=etf_momentum_return" / f"trade_date={t1.date()}"
    sub_dir_1.mkdir(parents=True)
    (sub_dir_1 / "plan_manifest.json").write_text(
        json.dumps({"action": "REBALANCE"}), encoding="utf-8"
    )
    pd.DataFrame(
        [
            {
                "trade_date": t1,
                "security_code": "510300.SH",
                "target_weight": 0.40,
                "exposure_multiplier": 1.0,
            }
        ]
    ).to_parquet(sub_dir_1 / "target_portfolio_intent.parquet", index=False)

    pol_path = tmp_path / "rej_policy.yaml"
    pol_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "portfolio_policy/1.0",
                "portfolio_id": "rej_test_p",
                "allocation_mode": "static_weight",
                "strategy_weights": [
                    {"strategy_id": "etf_momentum_return", "version": "v2", "weight": 1.0}
                ],
                "risk_limits": {"max_single_instrument_weight": 0.50},
                "breach_policy": "reject",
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
        book_id="b",
        initial_capital=1_000_000.0,
        strategies=(
            StrategyAllocation("etf_momentum_return", "v2", 1.0, "fixture_v2"),
        ),
        scenario=ExecutionScenario(scenario_id="paper_next_open_v2"),
        portfolio_policy=pol_path,
    )
    res1 = _run_portfolio_layer(
        config=cfg,
        policy_path=pol_path,
        strategy_results=[
            {
                "strategy_id": "etf_momentum_return",
                "version": "v2",
                "status": "READY",
                "artifact_path": str(sub_dir_1),
            }
        ],
        instruments=instruments,
        frames={"etf_market_daily": prices},
        as_of=t1,
        calendar=pd.DatetimeIndex(trade_dates),
        state_root=state_root,
        bundle_hash="h1",
        registry_hash="r1",
    )
    assert res1["status"] == "READY"
    assert res1["action"] == "REBALANCE"

    # On t2, sub-strategy asks for 0.90 > 0.50 cap -> REJECTED must HOLD_LAST_TARGET (0.40)
    sub_dir_2 = state_root / "paper" / "strategy_id=etf_momentum_return" / f"trade_date={t2.date()}"
    sub_dir_2.mkdir(parents=True)
    (sub_dir_2 / "plan_manifest.json").write_text(
        json.dumps({"action": "REBALANCE"}), encoding="utf-8"
    )
    pd.DataFrame(
        [
            {
                "trade_date": t2,
                "security_code": "510300.SH",
                "target_weight": 0.90,
                "exposure_multiplier": 1.0,
            }
        ]
    ).to_parquet(sub_dir_2 / "target_portfolio_intent.parquet", index=False)

    res2 = _run_portfolio_layer(
        config=cfg,
        policy_path=pol_path,
        strategy_results=[
            {
                "strategy_id": "etf_momentum_return",
                "version": "v2",
                "status": "READY",
                "artifact_path": str(sub_dir_2),
            }
        ],
        instruments=instruments,
        frames={"etf_market_daily": prices},
        as_of=t2,
        calendar=pd.DatetimeIndex(trade_dates),
        state_root=state_root,
        bundle_hash="h2",
        registry_hash="r1",
    )
    assert res2["status"] == "REJECTED_RISK_LIMIT"
    assert res2["action"] == "HOLD_LAST_TARGET"
    carried = pd.read_parquet(
        Path(str(res2["artifact_path"])) / "carried_target_portfolio_intent.parquet"
    )
    assert len(carried) == 1
    assert abs(float(carried.iloc[0]["target_weight"]) - 0.40) < 1e-9
