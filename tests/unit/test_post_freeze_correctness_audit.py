"""Post-freeze deep correctness audit regression tests (Rounds 1-3)."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
import yaml

from etf_strategy_admission.accounting import TargetWeightAccount
from etf_strategy_admission.config import StrategyAllocation
from etf_strategy_admission.data.bundle import write_bundle_manifest
from etf_strategy_admission.data.parquet_provider import ParquetETFProvider
from etf_strategy_admission.data.trading_calendar import sessions
from etf_strategy_admission.models import ExecutionScenario
from etf_strategy_admission.registry import RegisteredStrategy, StrategyRegistry
from etf_strategy_admission.research.backtest.execution import (
    new_target_weight_account,
    settle_account_day,
)
from etf_strategy_admission.runtime.paper.scheduler import (
    DailyPaperConfig,
    _ensure_book_config,
    _run_one,
    run_daily_paper,
)
from etf_strategy_admission.runtime.state.forward import (
    load_forward_state,
    rebuild_forward_state,
    settle_forward_plan_v4,
    write_forward_plan_v4,
)
from etf_strategy_admission.strategy_api import StrategyRequest, make_target_portfolio


class _StaticWeightStrategy:
    """Picklable deterministic strategy for subprocess & differential tests."""

    def __init__(self, weights: dict[str, float]) -> None:
        self._weights = dict(weights)

    def __call__(self, request: StrategyRequest) -> Any:
        rows = [
            {
                "security_code": code,
                "sleeve": "equity",
                "tracking_index_id": "000300.XSHG",
                "clone_group_id": f"grp_{code}",
                "score_raw": float(w),
                "target_weight": float(w),
            }
            for code, w in sorted(self._weights.items())
        ]
        ranked = pd.DataFrame(rows)
        return make_target_portfolio(
            request,
            ranked,
            cash_target_weight=max(0.0, 1.0 - sum(self._weights.values())),
        )


def _write_minimal_card_and_profile(
    root: Path, strategy_id: str, version: str, profile_id: str, universe_id: str
) -> tuple[Path, Path]:
    sdir = root / "strategies" / strategy_id
    pdir = sdir / "profiles"
    pdir.mkdir(parents=True, exist_ok=True)
    card_path = sdir / "strategy_card.yaml"
    card = {
        "schema_version": "etf_strategy_card/1.0",
        "strategy_id": strategy_id,
        "version": version,
        "display_name": strategy_id,
        "status": "paper",
        "family": "momentum",
        "hypothesis": {"summary": "audit test"},
        "universe": {"pool": universe_id},
        "signal_definition": {"type": "static"},
        "execution": {"primary_model": "next_open"},
        "data": {"required_datasets": ["etf_market_daily"]},
        "evidence": {"equivalence_status": "pending"},
        "risk_budget": {"max_single_etf_weight": 1.0, "max_total_exposure": 1.0},
        "admission": {"stage": "paper"},
        "ownership": {"owner": "audit"},
        "expected_defects": ["none"],
    }
    card_path.write_text(yaml.safe_dump(card, sort_keys=False), encoding="utf-8")
    profile_path = pdir / f"{profile_id}.yaml"
    profile = {
        "schema_version": "etf_strategy_profile/1.0",
        "strategy_id": strategy_id,
        "strategy_version": version,
        "profile_id": profile_id,
        "universe": universe_id,
        "signal": {},
        "rebalance": {"frequency": "daily"},
        "risk_budget": {"max_single_etf_weight": 1.0, "max_total_exposure": 1.0},
        "execution_policy": {"execution_model": "next_open"},
        "required_datasets": ["etf_market_daily"],
        "required_history_sessions": {"etf_market_daily": 1},
    }
    profile_path.write_text(yaml.safe_dump(profile, sort_keys=False), encoding="utf-8")
    return card_path, profile_path


def _write_universe_yaml(path: Path, universe_id: str, codes: list[str]) -> Path:
    payload = {
        "schema_version": "universe_registry/1.0",
        "universes": {
            universe_id: {
                "tradable_codes": codes,
                "signal_only_codes": [],
                "source_evidence_id": "test_audit",
                "effective_from": "2020-01-01",
            }
        },
    }
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    return path


def _build_split_bundle(
    bundle_dir: Path,
    *,
    dates: list[str],
    rows_by_date: dict[str, list[dict[str, Any]]],
    price_basis: str = "raw_with_adj_factor",
    corporate_actions: pd.DataFrame | None = None,
) -> ParquetETFProvider:
    bundle_dir.mkdir(parents=True, exist_ok=True)
    codes = sorted(
        {str(r["security_code"]) for day_rows in rows_by_date.values() for r in day_rows}
    )
    inst = pd.DataFrame(
        [
            {
                "security_code": code,
                "listing_date": "2020-01-01",
                "asset_type": "etf",
                "sleeve": "equity",
                "tracking_index_id": "000300.XSHG",
                "clone_group_id": f"grp_{code}",
                "product_type": "domestic_equity",
                "cross_border": False,
                "underlying_market_id": "CN",
                "currency": "CNY",
                "tracking_index_status": "required",
                "settlement_cycle": "T+1",
            }
            for code in codes
        ]
    )
    inst.to_parquet(bundle_dir / "instrument_master.parquet", index=False)
    all_rows: list[dict[str, Any]] = []
    for d in dates:
        for r in rows_by_date[d]:
            row = dict(r)
            row["trade_date"] = pd.Timestamp(d)
            row.setdefault("known_at", f"{d}T15:30:00+08:00")
            row.setdefault("amount", 1e9)
            all_rows.append(row)
    pd.DataFrame(all_rows).to_parquet(bundle_dir / "etf_market_daily.parquet", index=False)
    if corporate_actions is not None:
        corporate_actions.to_parquet(bundle_dir / "corporate_actions.parquet", index=False)
    write_bundle_manifest(
        bundle_dir,
        bundle_id=f"test_bundle_{dates[-1]}",
        source_provider="test_audit",
        price_basis=price_basis,
    )
    return ParquetETFProvider(bundle_dir)


def _make_registry(
    tmp_path: Path,
    specs: list[tuple[str, str, str, dict[str, float]]],
    universe_id: str = "audit_pool",
) -> StrategyRegistry:
    reg = StrategyRegistry()
    for sid, ver, prof, weights in specs:
        card_path, prof_path = _write_minimal_card_and_profile(
            tmp_path, sid, ver, prof, universe_id
        )
        reg.register(
            RegisteredStrategy(
                strategy_id=sid,
                version=ver,
                card_path=card_path,
                profile_paths={prof: prof_path},
                strategy=_StaticWeightStrategy(weights),
                strategy_entrypoint="test:static",
            )
        )
    return reg


def test_p0_1_subprocess_preserves_price_basis_on_1_for_2_split(tmp_path: Path) -> None:
    """Subprocess (_run_one_isolated) must match direct _run_one & hand math on 1-for-2 split."""
    universe_path = _write_universe_yaml(tmp_path / "universe.yaml", "audit_pool", ["510300.SH"])
    reg = _make_registry(tmp_path, [("strat_a", "v1", "p1", {"510300.SH": 1.0})])
    scenario = ExecutionScenario(
        scenario_id="audit_next_open",
        execution_model="next_open",
        commission_rate=0.0003,
        exchange_fee_rate=0.0001,
        slippage_bps=1.0,
        participation_rate=1.0,
        min_trade_notional=0.0,
        lot_size=100,
        auto_size_down_for_fees=True,
        policy_id="etf_execution_policy",
        policy_version="2.0",
    )

    rows = {
        "2026-08-03": [
            {
                "security_code": "510300.SH",
                "open": 2.0,
                "high": 2.02,
                "low": 1.98,
                "close": 2.0,
                "adj_factor": 1.0,
            }
        ],
        "2026-08-04": [
            {
                "security_code": "510300.SH",
                "open": 2.0,
                "high": 2.02,
                "low": 1.98,
                "close": 2.0,
                "prev_close": 2.0,
                "adj_factor": 1.0,
            }
        ],
        "2026-08-05": [
            {
                "security_code": "510300.SH",
                "open": 1.0,
                "high": 1.02,
                "low": 0.99,
                "close": 1.003,
                "prev_close": 2.0,
                "adj_factor": 2.0,
            }
        ],
    }

    p1 = _build_split_bundle(tmp_path / "b1", dates=["2026-08-03"], rows_by_date=rows)
    p2 = _build_split_bundle(tmp_path / "b2", dates=["2026-08-03", "2026-08-04"], rows_by_date=rows)
    p3 = _build_split_bundle(
        tmp_path / "b3",
        dates=["2026-08-03", "2026-08-04", "2026-08-05"],
        rows_by_date=rows,
    )

    alloc = StrategyAllocation(
        strategy_id="strat_a", version="v1", allocation=1.0, profile_id="p1", required=True
    )
    cfg_sub = DailyPaperConfig(
        schema_version="etf_daily_paper/2.0",
        timezone="Asia/Shanghai",
        state_dir=tmp_path / "state_sub",
        report_dir=tmp_path / "rep_sub",
        mode="experimental_paper",
        book_id="split_audit_sub",
        initial_capital=1_000_000.0,
        strategies=(alloc,),
        scenario=scenario,
        universe_memberships=universe_path,
        strategy_timeout_seconds=30,
    )

    m1 = run_daily_paper(cfg_sub, provider=p1, registry=reg, target_date="2026-08-03")
    assert m1["status"] == "PASS"
    m2 = run_daily_paper(cfg_sub, provider=p2, registry=reg, target_date="2026-08-04")
    assert m2["status"] == "PASS"
    m3 = run_daily_paper(cfg_sub, provider=p3, registry=reg, target_date="2026-08-05")
    assert m3["status"] == "PASS"

    sub_nav = float(m3["strategies"][0]["nav"])
    sub_state = load_forward_state(tmp_path / "state_sub" / "paper", "strat_a", 1_000_000.0)

    # Independent hand calculation (Day 2 buy 499,700 shares @ 2.0002; Day 3 1-for-2 split ->
    # 999,400 shares + leftover cash 100.26 buys 1 additional lot of 100 shares @ 1.0001):
    exec_px_d2 = 2.0 * (1.0 + 1.0 / 10_000.0)
    shares_d2 = 499_700.0
    traded_d2 = shares_d2 * exec_px_d2
    fees_d2 = traded_d2 * (0.0003 + 0.0001)
    cash_d2 = 1_000_000.0 - traded_d2 - fees_d2
    shares_after_split = shares_d2 * 2.0
    exec_px_d3 = 1.0 * (1.0 + 1.0 / 10_000.0)
    lot_d3 = 100.0
    traded_d3 = lot_d3 * exec_px_d3
    fees_d3 = traded_d3 * (0.0003 + 0.0001)
    cash_d3 = cash_d2 - traded_d3 - fees_d3
    expected_shares_d3 = shares_after_split + lot_d3
    expected_nav_day3 = cash_d3 + expected_shares_d3 * 1.003
    assert abs(sub_nav - expected_nav_day3) < 1e-6, (
        f"Subprocess NAV {sub_nav:.6f} != hand-calculated {expected_nav_day3:.6f}"
    )
    assert abs(sub_state.holdings["510300.SH"] - expected_shares_d3) < 1e-6

    cfg_dir = replace(
        cfg_sub,
        state_dir=tmp_path / "state_dir",
        report_dir=tmp_path / "rep_dir",
        book_id="split_audit_dir",
    )
    cal = sessions(pd.Timestamp("2026-07-01"), pd.Timestamp("2026-09-01"))
    for prov, dt_str in [(p1, "2026-08-03"), (p2, "2026-08-04"), (p3, "2026-08-05")]:
        res_dir = _run_one(
            config=cfg_dir,
            allocation=alloc,
            provider=prov,
            registry=reg,
            instruments=prov.instrument_master(),
            frames={"etf_market_daily": prov.prices("2026-08-01", dt_str)},
            as_of=pd.Timestamp(dt_str),
            calendar=cal,
            state_root=cfg_dir.state_dir,
            bundle_hash=f"b_{dt_str}",
            registry_hash="reg_h",
        )
        assert res_dir["status"] == "PASS"
    assert abs(float(res_dir["nav"]) - sub_nav) < 1e-6


def test_p0_2_same_day_job_id_idempotency_and_input_consistency(tmp_path: Path) -> None:
    """Different strategy_filter / scenario / explicit job_id conflicts must NOT reuse stale job."""
    universe_path = _write_universe_yaml(
        tmp_path / "universe.yaml", "audit_pool", ["510300.SH", "510500.SH"]
    )
    reg = _make_registry(
        tmp_path,
        [
            ("strat_a", "v1", "p1", {"510300.SH": 1.0}),
            ("strat_b", "v1", "p1", {"510500.SH": 1.0}),
        ],
    )
    rows = {
        "2026-08-03": [
            {
                "security_code": "510300.SH",
                "open": 2.0,
                "high": 2.02,
                "low": 1.98,
                "close": 2.0,
                "adj_factor": 1.0,
            },
            {
                "security_code": "510500.SH",
                "open": 3.0,
                "high": 3.03,
                "low": 2.97,
                "close": 3.0,
                "adj_factor": 1.0,
            },
        ]
    }
    prov = _build_split_bundle(tmp_path / "b1", dates=["2026-08-03"], rows_by_date=rows)

    cfg = DailyPaperConfig(
        schema_version="etf_daily_paper/2.0",
        timezone="Asia/Shanghai",
        state_dir=tmp_path / "state",
        report_dir=tmp_path / "reports",
        mode="experimental_paper",
        book_id="idempotency_book",
        initial_capital=1_000_000.0,
        strategies=(
            StrategyAllocation(
                strategy_id="strat_a", version="v1", allocation=0.5, profile_id="p1"
            ),
            StrategyAllocation(
                strategy_id="strat_b", version="v1", allocation=0.5, profile_id="p1"
            ),
        ),
        scenario=ExecutionScenario(scenario_id="paper_next_open_v1"),
        universe_memberships=universe_path,
        strategy_timeout_seconds=30,
    )

    res_a = run_daily_paper(
        cfg, provider=prov, registry=reg, target_date="2026-08-03", strategy_filter=("strat_a",)
    )
    assert [s["strategy_id"] for s in res_a["strategies"]] == ["strat_a"]

    res_b = run_daily_paper(
        cfg, provider=prov, registry=reg, target_date="2026-08-03", strategy_filter=("strat_b",)
    )
    assert [s["strategy_id"] for s in res_b["strategies"]] == ["strat_b"]
    assert res_b["job_id"] != res_a["job_id"]

    res_all = run_daily_paper(cfg, provider=prov, registry=reg, target_date="2026-08-03")
    assert [s["strategy_id"] for s in res_all["strategies"]] == ["strat_a", "strat_b"]
    assert res_all["job_id"] not in {res_a["job_id"], res_b["job_id"]}

    res_a2 = run_daily_paper(
        cfg, provider=prov, registry=reg, target_date="2026-08-03", strategy_filter=("strat_a",)
    )
    assert res_a2["job_id"] == res_a["job_id"]

    cfg_high_fee = replace(
        cfg,
        scenario=replace(cfg.scenario, commission_rate=0.005),
    )
    res_a_fee = run_daily_paper(
        cfg_high_fee,
        provider=prov,
        registry=reg,
        target_date="2026-08-03",
        strategy_filter=("strat_a",),
    )
    assert res_a_fee["job_id"] != res_a["job_id"]
    assert res_all["status"] == "PASS"
    assert res_a_fee["status"] == "FAILED"
    assert res_a_fee["strategies"][0]["status"] == "BLOCKED_ACCOUNTING"

    manifest = Path(res_a["strategies"][0]["artifact_path"]) / "plan_manifest.json"
    original = manifest.read_bytes()
    rows["2026-08-03"][0].update(open=3.0, high=3.03, low=2.97, close=3.0)
    changed = _build_split_bundle(tmp_path / "b2", dates=["2026-08-03"], rows_by_date=rows)
    conflict = run_daily_paper(
        cfg, provider=changed, registry=reg, target_date="2026-08-03", strategy_filter=("strat_a",)
    )
    assert conflict["status"] == "FAILED"
    assert conflict["strategies"][0]["status"] == "BLOCKED_ACCOUNTING"
    assert manifest.read_bytes() == original
    clean = run_daily_paper(
        replace(cfg, state_dir=tmp_path / "fresh"), provider=changed, registry=reg,
        target_date="2026-08-03", strategy_filter=("strat_a",),
    )
    assert clean["status"] == "PASS"

    run_daily_paper(
        cfg,
        provider=prov,
        registry=reg,
        target_date="2026-08-03",
        strategy_filter=("strat_a",),
        job_id="explicit_job_001",
    )
    with pytest.raises(ValueError, match="job_id"):
        run_daily_paper(
            cfg,
            provider=prov,
            registry=reg,
            target_date="2026-08-03",
            strategy_filter=("strat_b",),
            job_id="explicit_job_001",
        )


def test_cached_job_rechecks_strategy_and_portfolio_without_repair(tmp_path: Path) -> None:
    day = "2026-08-03"
    registry = _make_registry(tmp_path, [("strat_a", "v1", "p1", {"510300.SH": 1.0})])
    rows = {
        day: [
            dict(
                security_code="510300.SH", open=2.0, high=2.02, low=1.98, close=2.0, adj_factor=1.0
            )
        ]
    }
    provider = _build_split_bundle(tmp_path / "bundle", dates=[day], rows_by_date=rows)
    policy = tmp_path / "policy.yaml"
    policy.write_text(
        yaml.safe_dump(
            {
                "schema_version": "portfolio_policy/1.0",
                "portfolio_id": "test_pf",
                "allocation_mode": "fixed_weight",
                "breach_policy": "reject",
                "strategy_weights": [{"strategy_id": "strat_a", "version": "v1", "weight": 1.0}],
                "limits": {
                    "max_single_etf_weight": 1.0,
                    "max_total_exposure": 1.0,
                    "max_clone_group_weight": 1.0,
                    "max_sleeve_weight": 1.0,
                },
            }
        )
    )
    cfg = DailyPaperConfig(
        schema_version="etf_daily_paper/2.0",
        timezone="Asia/Shanghai",
        state_dir=tmp_path / "state",
        report_dir=tmp_path / "reports",
        mode="experimental_paper",
        book_id="test_repeat",
        initial_capital=1_000_000.0,
        strategies=(
            StrategyAllocation(
                strategy_id="strat_a", version="v1", allocation=1.0, profile_id="p1"
            ),
        ),
        scenario=ExecutionScenario(scenario_id="paper_next_open_v1"),
        universe_memberships=_write_universe_yaml(tmp_path / "u.yaml", "audit_pool", ["510300.SH"]),
        portfolio_policy=policy,
        strategy_timeout_seconds=30,
    )

    def run():
        return run_daily_paper(cfg, provider=provider, registry=registry, target_date=day)

    job = run()
    assert job["status"] == "PASS"
    assert run()["job_id"] == job["job_id"]
    cached = cfg.state_dir / "jobs" / f"job_id={job['job_id']}" / "manifest.json"
    expected = cached.read_bytes()
    for row in (job["strategies"][0], job["portfolio"]):
        path = Path(row["artifact_path"]) / "plan_manifest.json"
        original = path.read_bytes()
        path.rename(path.with_suffix(".backup"))
        with pytest.raises(ValueError, match="invalid cached plan"):
            run()
        assert not path.exists()
        for corrupt in [
            b"{bad",
            original + b" ",
            json.dumps({**json.loads(original), "blocks": ["bad"]}).encode(),
        ]:
            path.write_bytes(corrupt)
            with pytest.raises(ValueError, match="invalid cached plan"):
                run()
            assert path.read_bytes() == corrupt
        path.write_bytes(original)
        orders = path.parent / "planned_orders.parquet"
        data = orders.read_bytes()
        pd.DataFrame({"quantity": [99]}).to_parquet(orders)
        with pytest.raises(ValueError, match="invalid cached plan"):
            run()
        orders.write_bytes(data)
        assert cached.read_bytes() == expected
    assert run()["status"] == "PASS"


def test_p0_3_portfolio_risk_reject_must_not_mark_job_pass(tmp_path: Path) -> None:
    """When portfolio layer rejects due to hard risk limit, job overall status cannot be PASS."""
    universe_path = _write_universe_yaml(tmp_path / "universe.yaml", "audit_pool", ["510300.SH"])
    reg = _make_registry(tmp_path, [("strat_a", "v1", "p1", {"510300.SH": 1.0})])
    rows = {
        "2026-08-03": [
            {
                "security_code": "510300.SH",
                "open": 2.0,
                "high": 2.02,
                "low": 1.98,
                "close": 2.0,
                "adj_factor": 1.0,
            }
        ]
    }
    prov = _build_split_bundle(tmp_path / "b1", dates=["2026-08-03"], rows_by_date=rows)
    policy_path = tmp_path / "portfolio_policy.yaml"
    policy_path.write_text(
        yaml.safe_dump(
            {
                "schema_version": "portfolio_policy/1.0",
                "portfolio_id": "pf_reject_test",
                "allocation_mode": "fixed_weight",
                "breach_policy": "reject",
                "strategy_weights": [{"strategy_id": "strat_a", "version": "v1", "weight": 1.0}],
                "limits": {
                    "max_single_etf_weight": 0.20,
                    "max_total_exposure": 1.0,
                    "max_clone_group_weight": 1.0,
                    "max_sleeve_weight": 1.0,
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    cfg = DailyPaperConfig(
        schema_version="etf_daily_paper/2.0",
        timezone="Asia/Shanghai",
        state_dir=tmp_path / "state",
        report_dir=tmp_path / "reports",
        mode="experimental_paper",
        book_id="pf_reject_book",
        initial_capital=1_000_000.0,
        strategies=(
            StrategyAllocation(
                strategy_id="strat_a", version="v1", allocation=1.0, profile_id="p1"
            ),
        ),
        scenario=ExecutionScenario(scenario_id="paper_next_open_v1"),
        universe_memberships=universe_path,
        portfolio_policy=policy_path,
        strategy_timeout_seconds=30,
    )
    manifest = run_daily_paper(cfg, provider=prov, registry=reg, target_date="2026-08-03")
    assert manifest["portfolio"]["status"] == "REJECTED_RISK_LIMIT"
    assert manifest["status"] != "PASS"
    plan = Path(manifest["portfolio"]["artifact_path"]) / "plan_manifest.json"
    original = plan.read_bytes()
    changed = replace(cfg, scenario=replace(cfg.scenario, commission_rate=0.005))
    conflict = run_daily_paper(changed, provider=prov, registry=reg, target_date="2026-08-03")
    assert conflict["portfolio"]["status"] == "BLOCKED_ACCOUNTING"
    assert conflict["status"] == "FAILED"
    assert plan.read_bytes() == original


def test_p1_4_duplicate_corporate_actions_not_double_recorded_in_forward_settlement(
    tmp_path: Path,
) -> None:
    """Duplicate split rows passed to settle_forward_plan_v4 must be deduplicated in manifest."""
    book_root = tmp_path / "paper"
    intent = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "510300.SH",
                "target_weight": 0.5,
                "exposure_multiplier": 1.0,
                "intent_id": "i1",
            }
        ]
    )
    write_forward_plan_v4(
        book_root,
        trade_date="2026-08-03",
        expected_execution_date="2026-08-04",
        strategy_id="s1",
        strategy_version="v1",
        action="REBALANCE",
        plan_status="READY",
        intent=intent,
        carried_target=pd.DataFrame(columns=["security_code", "target_weight"]),
        planned_orders=pd.DataFrame(columns=["security_code", "target_weight"]),
        config_sha256="c1",
        data_bundle_sha256="b1",
        data_policy_id="",
        evidence_set_id="",
        freeze_id="",
        release_sha256="r1",
        known_at="2026-08-03T16:00:00+08:00",
        decision_at="2026-08-03T16:01:00+08:00",
        decision_timing_version="t_close_1601/v1",
        execution_window_start="2026-08-04T09:30:00+08:00",
        previous_settlement_sha256=None,
    )
    dup_ca = pd.DataFrame(
        [
            {
                "ex_date": pd.Timestamp("2026-08-04"),
                "security_code": "510300.SH",
                "action_type": "split",
                "cash_per_share": 0.0,
                "split_ratio": 2.0,
            },
            {
                "ex_date": pd.Timestamp("2026-08-04"),
                "security_code": "510300.SH",
                "action_type": "split",
                "cash_per_share": 0.0,
                "split_ratio": 2.0,
            },
        ]
    )
    acct = TargetWeightAccount(
        capital_base=1_000_000.0,
        cash=500_000.0,
        holdings={"510300.SH": 250_000.0},
        last_prices={"510300.SH": 2.0},
        avg_costs={"510300.SH": 2.0},
    )
    acct.on_session_start()
    acct.apply_corporate_actions(pd.Timestamp("2026-08-04"), dup_ca)
    acct.close_day(
        pd.Timestamp("2026-08-04"),
        {"510300.SH": 1.0},
        {"510300.SH": 0.5},
        pd.DataFrame(),
        0.0,
    )
    session = settle_forward_plan_v4(
        book_root,
        planned_date="2026-08-03",
        settlement_date="2026-08-04",
        strategy_id="s1",
        execution=pd.DataFrame(),
        holdings=acct.holdings_frame(),
        cash=acct.cash_frame(),
        daily_pnl=acct.daily_pnl(),
        corporate_actions=dup_ca,
    )
    sm = json.loads((session / "settlement_manifest.json").read_text(encoding="utf-8"))
    assert sm["split_ratios"] == {"510300.SH": 2.0}
    replayed = rebuild_forward_state(book_root, "s1", 1_000_000.0)
    assert abs(replayed.holdings["510300.SH"] - 500_000.0) < 1e-6


def test_p1_5_portfolio_backtest_settle_account_day_injects_ex_reference_price_on_split() -> None:
    """Portfolio backtest settle_account_day must not falsely trigger LIMIT_DOWN_LOCKED on split."""
    acct = new_target_weight_account(1_000_000.0)
    acct.holdings = {"510300.SH": 250_000.0}
    acct.cash = 500_000.0
    acct.last_prices = {"510300.SH": 2.0}
    instruments = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2020-01-01",
                "asset_type": "etf",
                "sleeve": "equity",
                "tracking_index_id": "000300.XSHG",
                "clone_group_id": "g1",
                "settlement_cycle": "T+1",
            }
        ]
    )
    day_bars = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-05"),
                "security_code": "510300.SH",
                "open": 1.0,
                "high": 1.01,
                "low": 0.99,
                "close": 1.0,
                "prev_close": 2.0,
                "amount": 1e9,
            }
        ]
    )
    ca = pd.DataFrame(
        [
            {
                "ex_date": pd.Timestamp("2026-08-05"),
                "security_code": "510300.SH",
                "action_type": "split",
                "cash_per_share": 0.0,
                "split_ratio": 2.0,
            }
        ]
    )
    scenario = ExecutionScenario(
        scenario_id="pb_split",
        execution_model="next_open",
        participation_rate=1.0,
        min_trade_notional=0.0,
        lot_size=100,
    )
    _, exec_df = settle_account_day(
        account=acct,
        dt=pd.Timestamp("2026-08-05"),
        day_bars=day_bars,
        open_prices={"510300.SH": 1.0},
        close_prices={"510300.SH": 1.0},
        instruments=instruments,
        corporate_actions=ca,
        should_execute=True,
        target_weights={},
        run_id="pb_test",
        strategy_id="pf1",
        strategy_version="portfolio",
        scenario=scenario,
    )
    assert not exec_df.empty
    assert str(exec_df.iloc[0]["execution_status"]).upper() == "FILLED"
    assert not acct.holdings


def test_p1_6_official_and_experimental_paper_state_isolation(tmp_path: Path) -> None:
    """Official paper and experimental paper must not silently share the same state_root."""
    universe_path = _write_universe_yaml(tmp_path / "universe.yaml", "audit_pool", ["510300.SH"])
    reg = _make_registry(tmp_path, [("strat_a", "v1", "p1", {"510300.SH": 1.0})])
    rows = {
        "2026-08-03": [
            {
                "security_code": "510300.SH",
                "open": 2.0,
                "high": 2.02,
                "low": 1.98,
                "close": 2.0,
                "adj_factor": 1.0,
            }
        ]
    }
    prov = _build_split_bundle(tmp_path / "b1", dates=["2026-08-03"], rows_by_date=rows)

    cfg_exp = DailyPaperConfig(
        schema_version="etf_daily_paper/2.0",
        timezone="Asia/Shanghai",
        state_dir=tmp_path / "shared_state",
        report_dir=tmp_path / "reports",
        mode="experimental_paper",
        evidence_mode="engineering",
        book_id="shared_book",
        initial_capital=1_000_000.0,
        strategies=(
            StrategyAllocation(
                strategy_id="strat_a", version="v1", allocation=1.0, profile_id="p1"
            ),
        ),
        scenario=ExecutionScenario(scenario_id="paper_next_open_v1"),
        universe_memberships=universe_path,
        strategy_timeout_seconds=30,
    )
    res_exp = run_daily_paper(cfg_exp, provider=prov, registry=reg, target_date="2026-08-03")
    assert res_exp["status"] == "PASS"

    cfg_off = replace(cfg_exp, mode="official_paper", evidence_mode="official")
    with pytest.raises(ValueError, match="paper book"):
        _ensure_book_config(tmp_path / "shared_state", cfg_off)


# =============================================================================
# Round 2 Proactive Extended Audit Tests (P1-7, P1-8, P2-9 + Edge Cases)
# =============================================================================


def test_p1_7_extract_day_prices_and_close_day_reject_inf_and_nonpositive() -> None:
    """P1-7: +inf/negative prices must never enter open/close maps or holdings.close_price."""
    from etf_strategy_admission.accounting import TargetWeightAccount
    from etf_strategy_admission.research.backtest.execution import extract_day_prices

    day_bars = pd.DataFrame(
        [
            {"security_code": "510300.SH", "open": float("inf"), "close": float("inf")},
            {"security_code": "510500.SH", "open": -1.0, "close": 0.0},
            {"security_code": "511010.SH", "open": 100.0, "close": 100.5},
        ]
    )
    open_px, close_px = extract_day_prices(day_bars)
    assert "510300.SH" not in open_px and "510300.SH" not in close_px
    assert "510500.SH" not in open_px and "510500.SH" not in close_px
    assert open_px["511010.SH"] == pytest.approx(100.0)
    assert close_px["511010.SH"] == pytest.approx(100.5)

    acc = TargetWeightAccount(
        capital_base=100_000.0,
        cash=50_000.0,
        holdings={"510300.SH": 10_000.0},
        last_prices={"510300.SH": 4.0},
        previous_nav=90_000.0,
    )
    acc.on_session_start()
    row = acc.close_day(
        pd.Timestamp("2026-08-05"),
        {"510300.SH": float("inf")},
        {"510300.SH": 0.5},
        pd.DataFrame(),
        0.0,
    )
    assert math.isfinite(float(row["nav"]))
    assert float(row["nav"]) == pytest.approx(90_000.0)
    h_df = acc.holdings_frame()
    recorded_close = float(h_df.loc[h_df["security_code"] == "510300.SH", "close_price"].iloc[0])
    assert math.isfinite(recorded_close) and recorded_close == pytest.approx(4.0)


def test_p1_8_idempotent_strategy_reuse_preserves_metrics_and_blocked_status(
    tmp_path: Path,
) -> None:
    """P1-8: Same-day idempotent _run_one reuse preserves settled metrics & status."""

    dates = ["2026-08-03", "2026-08-04", "2026-08-05"]
    rows_by_date = {
        "2026-08-03": [
            {
                "security_code": "510300.SH",
                "open": 2.0,
                "high": 2.05,
                "low": 1.98,
                "close": 2.0,
                "adj_factor": 1.0,
            }
        ],
        "2026-08-04": [
            {
                "security_code": "510300.SH",
                "open": 2.0,
                "high": 2.05,
                "low": 1.98,
                "close": 2.02,
                "adj_factor": 1.0,
            }
        ],
        "2026-08-05": [
            {
                "security_code": "510300.SH",
                "open": 2.04,
                "high": 2.08,
                "low": 2.02,
                "close": 2.06,
                "adj_factor": 1.0,
            }
        ],
    }
    provider = _build_split_bundle(tmp_path / "bundle", dates=dates, rows_by_date=rows_by_date)
    registry = _make_registry(tmp_path, [("strat_idem", "1.0.0", "default", {"510300.SH": 1.0})])
    universe_path = _write_universe_yaml(tmp_path / "u.yaml", "audit_pool", ["510300.SH"])
    state_root = tmp_path / "state"
    report_dir = tmp_path / "reports"
    cfg = DailyPaperConfig(
        schema_version="daily_paper/2.0",
        timezone="Asia/Shanghai",
        state_dir=state_root,
        report_dir=report_dir,
        book_id="audit_idem",
        strategies=(
            StrategyAllocation(
                strategy_id="strat_idem", version="1.0.0", profile_id="default", allocation=1.0
            ),
        ),
        scenario=ExecutionScenario(scenario_id="base"),
        initial_capital=1_000_000.0,
        evidence_mode="engineering",
        mode="experimental_paper",
        universe_memberships=universe_path,
        forward_start_after="2026-08-01",
    )
    instruments = provider.instrument_master()
    market = pd.read_parquet(tmp_path / "bundle" / "etf_market_daily.parquet")
    cal = pd.DatetimeIndex(
        [
            pd.Timestamp("2026-08-03"),
            pd.Timestamp("2026-08-04"),
            pd.Timestamp("2026-08-05"),
            pd.Timestamp("2026-08-06"),
        ]
    )
    frames = {"etf_market_daily": market}

    r1 = _run_one(
        config=cfg,
        allocation=cfg.strategies[0],
        provider=provider,
        registry=registry,
        instruments=instruments,
        frames=frames,
        as_of=pd.Timestamp("2026-08-03"),
        calendar=cal,
        state_root=state_root,
        bundle_hash="b1",
        registry_hash="r1",
        price_basis="raw_with_adj_factor",
    )
    assert r1["status"] == "PASS"
    r2 = _run_one(
        config=cfg,
        allocation=cfg.strategies[0],
        provider=provider,
        registry=registry,
        instruments=instruments,
        frames=frames,
        as_of=pd.Timestamp("2026-08-04"),
        calendar=cal,
        state_root=state_root,
        bundle_hash="b2",
        registry_hash="r1",
        price_basis="raw_with_adj_factor",
    )
    assert r2["status"] == "PASS"
    assert r2["nav"] is not None
    assert r2["daily_pnl"] is not None

    # Idempotent re-run on Day 2 must still expose nav, cash, daily_pnl, settlement_artifact_path
    r2_idem = _run_one(
        config=cfg,
        allocation=cfg.strategies[0],
        provider=provider,
        registry=registry,
        instruments=instruments,
        frames=frames,
        as_of=pd.Timestamp("2026-08-04"),
        calendar=cal,
        state_root=state_root,
        bundle_hash="b2",
        registry_hash="r1",
        price_basis="raw_with_adj_factor",
    )
    assert r2_idem["phase"] == "IDEMPOTENT"
    assert r2_idem["status"] == "PASS"
    assert r2_idem["nav"] == pytest.approx(r2["nav"])
    assert r2_idem["cash"] == pytest.approx(r2["cash"])
    assert r2_idem["daily_pnl"] == pytest.approx(r2["daily_pnl"])
    assert r2_idem.get("settlement_artifact_path") == r2.get("settlement_artifact_path")

    # If a plan_manifest was saved with plan_status="BLOCKED_SIGNAL" and empty blocks,
    # idempotent reuse must NOT return PASS.
    state_root_b = tmp_path / "state_blocked"
    cfg_b = replace(cfg, state_dir=state_root_b)
    write_forward_plan_v4(
        state_root_b / "paper",
        trade_date="2026-08-05",
        expected_execution_date="2026-08-06",
        strategy_id="strat_idem",
        strategy_version="1.0.0",
        action="NO_POSITION",
        plan_status="BLOCKED_SIGNAL",
        intent=pd.DataFrame(),
        carried_target=pd.DataFrame(),
        planned_orders=pd.DataFrame(columns=["security_code", "target_weight"]),
        config_sha256="cfg_sha",
        data_bundle_sha256="b3",
        data_policy_id="",
        evidence_set_id="",
        freeze_id="",
        release_sha256="",
        known_at="2026-08-05T15:05:00+08:00",
        decision_at="2026-08-05T15:05:00+08:00",
        decision_timing_version="post_bundle_known_at/1.0",
        execution_window_start="2026-08-06T09:30:00+08:00",
        previous_settlement_sha256=None,
        evidence_class="engineering",
        blocks=[],
    )
    state_root = state_root_b
    cfg = cfg_b
    r3_idem = _run_one(
        config=cfg,
        allocation=cfg.strategies[0],
        provider=provider,
        registry=registry,
        instruments=instruments,
        frames=frames,
        as_of=pd.Timestamp("2026-08-05"),
        calendar=cal,
        state_root=state_root,
        bundle_hash="b3",
        registry_hash="r1",
        price_basis="raw_with_adj_factor",
    )
    assert r3_idem["status"] == "BLOCKED_DATA"
    assert r3_idem["health"]["plan_status"] == "BLOCKED_SIGNAL"
    assert not r3_idem["valid_forward_session"]


def test_p2_9_daily_report_reconciles_fees_positions_and_daily_pnl(tmp_path: Path) -> None:
    """P2-9: daily_report reconciles fees, positive positions, and daily_pnl fallback."""
    from etf_strategy_admission.runtime.reporting.daily_report import render_daily_report

    state_root = tmp_path / "state"
    session_dir = state_root / "paper" / "strategy_id=s_rep" / "trade_date=2026-08-05"
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "plan_manifest.json").write_text(
        json.dumps({"action": "REBALANCE", "expected_execution_date": "2026-08-06"}),
        encoding="utf-8",
    )
    pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "commission": 10.0,
                "exchange_fee": 2.0,
                "tax": 0.0,
                "premium_discount_cost": 5.5,
                "slippage_cost": 3.0,
            }
        ]
    ).to_parquet(session_dir / "execution.parquet", index=False)
    pd.DataFrame(
        [
            {"security_code": "510300.SH", "shares": 1000.0, "market_value": 4000.0},
            {"security_code": "510500.SH", "shares": 0.0, "market_value": 0.0},
        ]
    ).to_parquet(session_dir / "holdings.parquet", index=False)
    pd.DataFrame([{"trade_date": pd.Timestamp("2026-08-05"), "cash": 96_000.0}]).to_parquet(
        session_dir / "cash.parquet", index=False
    )
    pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-05"),
                "nav_open": 100_000.0,
                "nav_close": 100_500.0,
                "nav": 100_500.0,
                "fill_ratio": 1.0,
                "actual_target_drift": 0.001,
            }
        ]
    ).to_parquet(session_dir / "daily_portfolio_pnl.parquet", index=False)

    job_dir = state_root / "jobs" / "job_id=daily_paper_2026-08-05_test"
    job_dir.mkdir(parents=True, exist_ok=True)
    job_manifest = job_dir / "manifest.json"
    job_manifest.write_text(
        json.dumps(
            {
                "schema_version": "daily_paper_job/1.0",
                "job_id": "daily_paper_2026-08-05_test",
                "trade_date": "2026-08-05",
                "status": "PASS",
                "strategies": [
                    {
                        "strategy_id": "s_rep",
                        "version": "1.0.0",
                        "status": "PASS",
                        "artifact_path": str(session_dir),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    report_root = tmp_path / "reports"
    index_path = render_daily_report(job_manifest, report_root)
    strat_html = (index_path.parent / "strategy_id=s_rep.html").read_text(encoding="utf-8")
    # Fees must be 10.0 + 2.0 + 0.0 + 5.5 = 17.5
    assert "<tr><th>Fees</th><td>17.5</td></tr>" in strat_html
    # Positions must count only shares > 0 (1, not 2)
    assert "<tr><th>Positions</th><td>1</td></tr>" in strat_html
    # Daily PnL must fall back to nav_close - nav_open = 500.0
    assert "<tr><th>Daily PnL</th><td>500.0</td></tr>" in strat_html


def test_r2_corporate_actions_edge_cases_and_qfq_no_double_counting() -> None:
    """R2: dividend, reverse split, same-day div+missing split, qfq_legacy no double count."""
    from etf_strategy_admission.accounting import TargetWeightAccount
    from etf_strategy_admission.data.corporate_actions import (
        resolve_effective_corporate_actions,
    )

    # 1. Same-day cash dividend in explicit CA + missing 1-for-2 split in adj_factor
    prices = pd.DataFrame(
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
                "close": 1.95,
                "adj_factor": 2.051282,
            },
        ]
    )
    explicit_ca = pd.DataFrame(
        [
            {
                "ex_date": pd.Timestamp("2026-08-05"),
                "security_code": "510300.SH",
                "cash_per_share": 0.10,
                "split_ratio": 1.0,
            }
        ]
    )
    eff_raw = resolve_effective_corporate_actions(
        prices, explicit_ca, price_basis="raw_with_adj_factor"
    )
    assert eff_raw is not None and not eff_raw.empty
    # Should retain cash_dividend=0.10 AND synthesize split_ratio≈2.0
    assert float(eff_raw["cash_per_share"].sum()) == pytest.approx(0.10)
    split_rows = eff_raw.loc[eff_raw["split_ratio"] > 1.5]
    assert not split_rows.empty

    # 2. qfq_legacy must NOT apply or synthesize corporate actions (prevent double counting)
    eff_qfq = resolve_effective_corporate_actions(prices, explicit_ca, price_basis="qfq_legacy")
    assert eff_qfq is None

    # 3. Reverse split (2-for-1: split_ratio=0.5) + cash dividend accounting conservation
    acc = TargetWeightAccount(
        capital_base=100_000.0,
        cash=20_000.0,
        holdings={"510300.SH": 40_000.0},
        last_prices={"510300.SH": 2.0},
        previous_nav=100_000.0,
    )
    ca_rev = pd.DataFrame(
        [
            {
                "ex_date": pd.Timestamp("2026-08-05"),
                "security_code": "510300.SH",
                "action_type": "cash_dividend",
                "cash_per_share": 0.05,
                "split_ratio": 1.0,
            },
            {
                "ex_date": pd.Timestamp("2026-08-05"),
                "security_code": "510300.SH",
                "action_type": "reverse_split",
                "cash_per_share": 0.0,
                "split_ratio": 0.5,
            },
        ]
    )
    acc.on_session_start()
    div = acc.apply_corporate_actions(pd.Timestamp("2026-08-05"), ca_rev)
    assert div == pytest.approx(2_000.0)
    assert acc.cash == pytest.approx(22_000.0)
    assert acc.holdings["510300.SH"] == pytest.approx(20_000.0)
    # last_price adjusted: (2.0 - 0.05) / 0.5 = 3.90
    assert acc.last_prices["510300.SH"] == pytest.approx(3.90)
    row = acc.close_day(
        pd.Timestamp("2026-08-05"),
        {"510300.SH": 3.90},
        {"510300.SH": 0.8},
        pd.DataFrame(),
        0.0,
    )
    # Exact conservation: 22,000 + 20,000 * 3.90 = 100,000.0
    assert float(row["nav"]) == pytest.approx(100_000.0)


def test_r2_cross_day_gap_recovery_with_split_and_suspension(tmp_path: Path) -> None:
    """Round 2 extended: gap recovery across missed session + 1-for-2 split + suspended bar."""
    dates = ["2026-08-03", "2026-08-04", "2026-08-05", "2026-08-06"]
    rows_by_date = {
        "2026-08-03": [
            {
                "security_code": "510300.SH",
                "open": 4.0,
                "high": 4.05,
                "low": 3.98,
                "close": 4.0,
                "adj_factor": 1.0,
            }
        ],
        "2026-08-04": [
            {
                "security_code": "510300.SH",
                "open": 4.0,
                "high": 4.05,
                "low": 3.98,
                "close": 4.0,
                "adj_factor": 1.0,
            }
        ],
        # 2026-08-05 is missed by scheduler AND has a 1-for-2 split!
        "2026-08-05": [
            {
                "security_code": "510300.SH",
                "open": 2.0,
                "high": 2.04,
                "low": 1.98,
                "close": 2.02,
                "adj_factor": 2.0,
            }
        ],
        # 2026-08-06 is suspended — carries forward adjusted last_price 2.02
        "2026-08-06": [
            {
                "security_code": "510300.SH",
                "open": 2.02,
                "high": 2.02,
                "low": 2.02,
                "close": 2.02,
                "amount": 0.0,
                "adj_factor": 2.0,
                "suspended": True,
            }
        ],
    }
    provider = _build_split_bundle(tmp_path / "bundle", dates=dates, rows_by_date=rows_by_date)
    registry = _make_registry(tmp_path, [("strat_gap", "1.0.0", "default", {"510300.SH": 1.0})])
    universe_path = _write_universe_yaml(tmp_path / "u.yaml", "audit_pool", ["510300.SH"])
    state_root = tmp_path / "state"
    report_dir = tmp_path / "reports"
    cfg = DailyPaperConfig(
        schema_version="daily_paper/2.0",
        timezone="Asia/Shanghai",
        state_dir=state_root,
        report_dir=report_dir,
        book_id="audit_gap",
        strategies=(
            StrategyAllocation(
                strategy_id="strat_gap", version="1.0.0", profile_id="default", allocation=1.0
            ),
        ),
        scenario=ExecutionScenario(scenario_id="base"),
        initial_capital=1_000_000.0,
        evidence_mode="engineering",
        mode="experimental_paper",
        universe_memberships=universe_path,
        forward_start_after="2026-08-01",
    )
    instruments = provider.instrument_master()
    market = pd.read_parquet(tmp_path / "bundle" / "etf_market_daily.parquet")
    cal = pd.DatetimeIndex([pd.Timestamp(d) for d in dates] + [pd.Timestamp("2026-08-07")])
    frames = {"etf_market_daily": market}

    # Run Day 1 (plan), Day 2 (settle Day 1 & plan Day 2), skip Day 3, jump to Day 4!
    r1 = _run_one(
        config=cfg,
        allocation=cfg.strategies[0],
        provider=provider,
        registry=registry,
        instruments=instruments,
        frames=frames,
        as_of=pd.Timestamp("2026-08-03"),
        calendar=cal,
        state_root=state_root,
        bundle_hash="b1",
        registry_hash="r1",
        price_basis="raw_with_adj_factor",
    )
    assert r1["status"] == "PASS"
    r2 = _run_one(
        config=cfg,
        allocation=cfg.strategies[0],
        provider=provider,
        registry=registry,
        instruments=instruments,
        frames=frames,
        as_of=pd.Timestamp("2026-08-04"),
        calendar=cal,
        state_root=state_root,
        bundle_hash="b2",
        registry_hash="r1",
        price_basis="raw_with_adj_factor",
    )
    assert r2["status"] == "PASS"
    # Skip 2026-08-05 and run 2026-08-06 (gap recovery must settle 2026-08-05 with 1-for-2 split,
    # synthesize MISSED_FORWARD_SESSION for 2026-08-05, and settle 2026-08-06 on suspended bar!)
    r4 = _run_one(
        config=cfg,
        allocation=cfg.strategies[0],
        provider=provider,
        registry=registry,
        instruments=instruments,
        frames=frames,
        as_of=pd.Timestamp("2026-08-06"),
        calendar=cal,
        state_root=state_root,
        bundle_hash="b4",
        registry_hash="r1",
        price_basis="raw_with_adj_factor",
    )
    assert r4["status"] == "PASS"
    st = load_forward_state(state_root / "paper", "strat_gap", 1_000_000.0)
    # Holdings doubled (~500k shares, not ~250k) and NAV stays near 1,009,000
    assert st.holdings["510300.SH"] > 490_000.0
    assert st.nav > 1_000_000.0
    assert math.isfinite(st.nav)


def test_r2_t1_vs_t0_and_accounting_conservation_with_metrics() -> None:
    """R2: T+1 share lock vs T+0 sell, cash/NAV conservation, first-day drawdown."""
    from etf_strategy_admission.core.metrics import max_drawdown, return_drawdown
    from etf_strategy_admission.execution import execute_rebalance

    instruments = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "settlement_cycle": "T+1",
                "asset_class": "equity",
                "market": "CN",
                "cross_border": False,
            },
            {
                "security_code": "513100.SH",
                "settlement_cycle": "T+0",
                "asset_class": "equity",
                "market": "US",
                "cross_border": True,
            },
        ]
    )
    bars = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-04"),
                "security_code": "510300.SH",
                "open": 4.0,
                "high": 4.1,
                "low": 3.9,
                "close": 4.0,
                "volume": 1e7,
                "amount": 4e7,
                "suspended": False,
            },
            {
                "trade_date": pd.Timestamp("2026-08-04"),
                "security_code": "513100.SH",
                "open": 2.0,
                "high": 2.1,
                "low": 1.9,
                "close": 2.0,
                "volume": 1e7,
                "amount": 2e7,
                "suspended": False,
            },
        ]
    )
    scenario = ExecutionScenario(scenario_id="base")
    acc = new_target_weight_account(100_000.0)
    acc.on_session_start()

    # Intraday buy of both T+1 and T+0 ETFs
    res_buy = execute_rebalance(
        run_id="t1_test",
        strategy_id="s",
        strategy_version="1.0.0",
        intent_id="i1",
        trade_date=pd.Timestamp("2026-08-04"),
        current_prices={"510300.SH": 4.0, "513100.SH": 2.0},
        execution_bars=bars,
        target_weights={"510300.SH": 0.5, "513100.SH": 0.5},
        current_holdings=acc.holdings,
        cash=float(acc.cash or 0.0),
        nav=100_000.0,
        scenario=scenario,
        instrument_master=instruments,
        locked_shares=acc.locked_shares,
    )
    acc.apply_execution(
        res_buy.records, res_buy.cash_after, res_buy.holdings_after, instrument_master=instruments
    )
    # T+1 ETF must be locked; T+0 cross-border ETF must NOT be locked
    assert acc.locked_shares.get("510300.SH", 0.0) == pytest.approx(acc.holdings["510300.SH"])
    assert acc.locked_shares.get("513100.SH", 0.0) == 0.0

    # Independent cash conservation check: cash_after == 100,000 - buy_notional - total_fees
    filled_buys = float(
        res_buy.records.loc[res_buy.records["side"] == "buy", "filled_notional"].sum()
    )
    assert float(acc.cash or 0.0) == pytest.approx(
        100_000.0 - filled_buys - res_buy.total_fees, abs=1e-6
    )

    # Attempt same-day liquidation: T+1 must remain held, T+0 must liquidate to 0
    nav_now = float(acc.cash or 0.0) + sum(
        sh * (4.0 if c == "510300.SH" else 2.0) for c, sh in acc.holdings.items()
    )
    res_sell = execute_rebalance(
        run_id="t1_test",
        strategy_id="s",
        strategy_version="1.0.0",
        intent_id="i2",
        trade_date=pd.Timestamp("2026-08-04"),
        current_prices={"510300.SH": 4.0, "513100.SH": 2.0},
        execution_bars=bars,
        target_weights={},
        current_holdings=acc.holdings,
        cash=float(acc.cash or 0.0),
        nav=nav_now,
        scenario=scenario,
        instrument_master=instruments,
        locked_shares=acc.locked_shares,
    )
    assert res_sell.holdings_after.get("510300.SH", 0.0) == pytest.approx(acc.holdings["510300.SH"])
    assert res_sell.holdings_after.get("513100.SH", 0.0) == 0.0

    # First-day negative return must be reflected in max_drawdown and return_drawdown
    rets = pd.Series([-0.05, 0.02])
    nav_series = (1.0 + rets).cumprod()
    assert max_drawdown(nav_series) == pytest.approx(-0.05)
    assert return_drawdown(rets) == pytest.approx(0.05)
