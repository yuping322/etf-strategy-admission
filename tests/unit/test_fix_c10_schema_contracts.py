"""C10 machine-readable Schema contract tests and test-suite hygiene guards."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

import pandas as pd
import yaml

from etf_strategy_admission.accounting import TargetWeightAccount
from etf_strategy_admission.cards import (
    _ALLOWED_CARD_KEYS,
    _ALLOWED_RISK_BUDGET_KEYS,
    validate_card,
)
from etf_strategy_admission.data.bundle import (
    DATASET_READINESS_POLICY,
    PRICE_BASIS_VALUES,
    build_bundle_manifest,
)
from etf_strategy_admission.data.bundle import SCHEMA_VERSION as BUNDLE_MANIFEST_SCHEMA_VERSION
from etf_strategy_admission.forward import settle_forward_plan_v4, write_forward_plan_v4

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_DIR = REPO_ROOT / "schema"
TESTS_DIR = REPO_ROOT / "tests"

CORE_SCHEMA_FILES = (
    "daily_pnl.schema.md",
    "evaluation_rule_board.schema.md",
    "forward_session.schema.md",
    "dataset_readiness.schema.md",
    "execution_record.schema.md",
    "target_portfolio_intent.schema.md",
    "strategy_card.schema.md",
    "instrument_catalog.schema.md",
    "corporate_actions.schema.md",
    "portfolio_policy.schema.md",
)


def _extract_code_blocks(markdown: str, lang: str | None = None) -> list[str]:
    pattern = re.compile(r"```([a-zA-Z0-9_-]*)\n(.*?)```", re.DOTALL)
    blocks: list[str] = []
    for block_lang, body in pattern.findall(markdown):
        if lang is None or block_lang.strip().lower() == lang.lower():
            blocks.append(body.strip())
    return blocks


def _extract_backtick_tokens(text: str) -> set[str]:
    return set(re.findall(r"`([A-Za-z0-9_./:-]+)`", text))


def _extract_section(markdown: str, heading: str) -> str:
    pattern = re.compile(
        rf"^##\s+{re.escape(heading)}\s*$(.*?)(?=^##\s+|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(markdown)
    assert match is not None, f"missing section '## {heading}'"
    return match.group(1)


def _extract_comma_fields(block: str) -> set[str]:
    fields: set[str] = set()
    for line in block.splitlines():
        cleaned = line.strip()
        if not cleaned or ":" in cleaned:
            if ":" in cleaned:
                left = cleaned.split(":", 1)[0].strip()
                if left:
                    fields.add(left)
            continue
        for token in cleaned.split(","):
            tok = token.strip()
            if tok:
                fields.add(tok)
    return fields


def test_all_schema_markdown_files_have_valid_structure() -> None:
    """Every schema/*.schema.md must be non-empty UTF-8 with an H1 title."""
    schema_files = sorted(SCHEMA_DIR.glob("*.schema.md"))
    assert len(schema_files) >= len(CORE_SCHEMA_FILES)
    existing_names = {p.name for p in schema_files}
    for core_name in CORE_SCHEMA_FILES:
        assert core_name in existing_names, f"missing core schema file: {core_name}"
    for path in schema_files:
        text = path.read_text(encoding="utf-8").strip()
        assert text, f"empty schema file: {path.name}"
        first_line = text.splitlines()[0]
        assert first_line.startswith("# "), f"schema missing H1 heading: {path.name}"


def test_daily_portfolio_pnl_schema_contract_and_runtime_alignment() -> None:
    """daily_pnl.schema.md declares required PK/columns and aligns with TargetWeightAccount."""
    text = (SCHEMA_DIR / "daily_pnl.schema.md").read_text(encoding="utf-8")
    assert "Daily ETF Portfolio PnL Schema 1.0" in text
    blocks = _extract_code_blocks(text, "text")
    assert len(blocks) >= 2

    pk_tokens = {tok.strip() for tok in blocks[0].split("+")}
    assert pk_tokens == {
        "run_id",
        "strategy_id",
        "strategy_version",
        "scenario_id",
        "trade_date",
    }

    declared_fields = _extract_comma_fields(blocks[1])
    required_core = {
        "run_id",
        "schema_version",
        "strategy_id",
        "strategy_version",
        "scenario_id",
        "trade_date",
        "period_label",
        "nav_open",
        "nav_close",
        "gross_return",
        "commission_return",
        "exchange_fee_return",
        "tax_return",
        "slippage_return",
        "impact_return",
        "premium_discount_return",
        "net_return",
        "benchmark_return",
        "capital_allocated",
        "capital_invested",
        "capital_usage",
        "cash_weight",
        "gross_turnover",
        "fill_ratio",
        "active_positions",
        "is_active",
        "nav",
    }
    assert required_core.issubset(declared_fields)

    # Cross-check against runtime TargetWeightAccount.daily_pnl() columns
    account = TargetWeightAccount(capital_base=100_000.0)
    account.on_session_start()
    account.close_day(pd.Timestamp("2026-08-03"), {}, {}, pd.DataFrame(), 0.0)
    runtime_cols = set(account.daily_pnl().columns)
    account_level_fields = {
        "trade_date",
        "nav_open",
        "nav_close",
        "gross_return",
        "net_return",
        "capital_allocated",
        "capital_invested",
        "capital_usage",
        "cash_weight",
        "gross_turnover",
        "fill_ratio",
        "active_positions",
        "is_active",
        "nav",
    }
    assert account_level_fields.issubset(runtime_cols)
    assert account_level_fields.issubset(declared_fields)


def test_evaluation_rule_board_schema_contract() -> None:
    """evaluation_rule_board.schema.md declares v2 long-table columns and precedence."""
    text = (SCHEMA_DIR / "evaluation_rule_board.schema.md").read_text(encoding="utf-8")
    assert "Evaluation Rule Board 2.0" in text
    blocks = _extract_code_blocks(text, "text")
    assert len(blocks) == 1
    declared_fields = _extract_comma_fields(blocks[0])
    expected_fields = {
        "strategy_id",
        "strategy_version",
        "evaluation_profile",
        "rule_id",
        "period_label",
        "source_board",
        "metric_name",
        "observed_value",
        "promote_threshold",
        "reject_threshold",
        "comparator",
        "result",
        "reason_code",
        "evidence_status",
        "rule_version",
        "metrics_version",
        "run_id",
        "schema_version",
    }
    assert expected_fields.issubset(declared_fields)
    for status in ("PASS", "WATCH", "REJECT", "BLOCKED", "INSUFFICIENT", "NOT_APPLICABLE"):
        assert status in blocks[0]
    assert "BLOCKED > REJECT > WATCH/INSUFFICIENT > PASS" in text


def test_forward_session_plan_and_settlement_manifest_contracts(tmp_path: Path) -> None:
    """
    forward_session.schema.md declares plan/settlement manifest keys matching runtime artifacts.
    """
    text = (SCHEMA_DIR / "forward_session.schema.md").read_text(encoding="utf-8")
    assert "paper_session/4.0" in text
    assert "paper_book_config/2.0" in text
    assert "portfolio_book_config/3.0" in text

    plan_section = _extract_section(text, "Plan manifest")
    plan_tokens = _extract_backtick_tokens(plan_section)
    expected_plan_fields = {
        "session_id",
        "strategy_id",
        "strategy_version",
        "plan_date",
        "expected_execution_date",
        "action",
        "plan_status",
        "intent_id",
        "carried_intent_id",
        "target_snapshot_sha256",
        "data_bundle_sha256",
        "data_policy_id",
        "evidence_set_id",
        "freeze_id",
        "release_sha256",
        "known_at",
        "decision_at",
        "decision_timing_version",
        "execution_window_start",
        "previous_settlement_sha256",
        "created_at",
    }
    assert expected_plan_fields.issubset(plan_tokens)
    assert {"REBALANCE", "HOLD_LAST_TARGET", "NO_POSITION"}.issubset(plan_tokens)

    settlement_section = _extract_section(text, "Settlement manifest")
    settlement_tokens = _extract_backtick_tokens(settlement_section)
    expected_settlement_fields = {
        "session_id",
        "plan_manifest_sha256",
        "settlement_date",
        "execution_sha256",
        "holdings_sha256",
        "cash_sha256",
        "daily_pnl_sha256",
        "settlement_status",
        "operational_timeliness",
        "accounting_status",
        "created_at",
    }
    assert expected_settlement_fields.issubset(settlement_tokens)

    # Cross-check runtime write_forward_plan_v4 + settle_forward_plan_v4 manifests
    root = tmp_path / "paper"
    sid = "schema_contract_strat"
    target = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "target_weight": 0.5,
                "intent_id": "intent_1",
            }
        ]
    )
    planned = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "requested_notional": 50_000.0,
                "order_semantics": "SIMULATED_TARGET_NOTIONAL",
            }
        ]
    )
    write_forward_plan_v4(
        root,
        trade_date="2026-08-03",
        expected_execution_date="2026-08-04",
        strategy_id=sid,
        strategy_version="v1",
        action="REBALANCE",
        plan_status="READY",
        intent=target,
        carried_target=pd.DataFrame(columns=["security_code", "target_weight"]),
        planned_orders=planned,
        config_sha256="cfg_sha",
        data_bundle_sha256="bundle_sha",
        data_policy_id="dp_1",
        evidence_set_id="ev_1",
        freeze_id="fz_1",
        release_sha256="release_sha",
        known_at="2026-08-03T16:00:00+08:00",
        decision_at="2026-08-03T16:05:00+08:00",
        decision_timing_version="post_bundle_known_at/v1",
        execution_window_start="2026-08-04T09:30:00+08:00",
        previous_settlement_sha256="",
    )
    plan_dir = root / f"strategy_id={sid}" / "trade_date=2026-08-03"
    plan_manifest = json.loads((plan_dir / "plan_manifest.json").read_text(encoding="utf-8"))
    assert expected_plan_fields.issubset(plan_manifest.keys())

    account = TargetWeightAccount(capital_base=100_000.0)
    account.on_session_start()
    exec_df = pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "side": "buy",
                "filled_shares": 10_000.0,
                "execution_price": 5.0,
                "filled_notional": 50_000.0,
                "commission": 15.0,
                "exchange_fee": 5.0,
                "tax": 0.0,
                "slippage_cost": 0.0,
                "impact_cost": 0.0,
                "premium_discount_cost": 0.0,
                "total_fee": 20.0,
                "execution_status": "FILLED",
                "requested_notional": 50_000.0,
            }
        ]
    )
    account.apply_execution(exec_df, 49_980.0, {"510300.SH": 10_000.0})
    account.close_day(
        pd.Timestamp("2026-08-04"), {"510300.SH": 5.1}, {"510300.SH": 0.5}, exec_df, 20.0
    )
    settle_forward_plan_v4(
        root,
        planned_date="2026-08-03",
        settlement_date="2026-08-04",
        strategy_id=sid,
        execution=exec_df,
        holdings=account.holdings_frame(),
        cash=account.cash_frame(),
        daily_pnl=account.daily_pnl(),
    )
    settlement_manifest = json.loads(
        (plan_dir / "settlement_manifest.json").read_text(encoding="utf-8")
    )
    assert expected_settlement_fields.issubset(settlement_manifest.keys())


def test_bundle_manifest_and_dataset_readiness_schema_contract(tmp_path: Path) -> None:
    """dataset_readiness.schema.md aligns with bundle.py constants and build_bundle_manifest()."""
    text = (SCHEMA_DIR / "dataset_readiness.schema.md").read_text(encoding="utf-8")
    assert BUNDLE_MANIFEST_SCHEMA_VERSION in text
    assert DATASET_READINESS_POLICY in text
    for basis in PRICE_BASIS_VALUES:
        assert basis in text
    for keyword in (
        "source_by_entity",
        "price_basis",
        "corporate_action_warnings",
        "READY",
        "LATE",
    ):
        assert keyword in text

    yaml_blocks = _extract_code_blocks(text, "yaml")
    assert len(yaml_blocks) == 1
    parsed = yaml.safe_load(yaml_blocks[0])
    assert parsed["policy_version"] == DATASET_READINESS_POLICY
    assert parsed["datasets"]["etf_market_daily"]["role"] == "core_forward"
    assert parsed["datasets"]["etf_market_daily"]["status"] == "READY"

    # Cross-check runtime build_bundle_manifest keys
    pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2015-01-01",
                "asset_type": "etf",
                "sleeve": "broad_style",
                "tracking_index_id": "CSI300",
                "clone_group_id": "CSI300",
            }
        ]
    ).to_parquet(tmp_path / "instrument_master.parquet", index=False)
    pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.1,
                "amount": 1e8,
                "adj_factor": 1.0,
            }
        ]
    ).to_parquet(tmp_path / "etf_market_daily.parquet", index=False)
    manifest = build_bundle_manifest(tmp_path, price_basis="raw_with_adj_factor")
    assert manifest["schema_version"] == BUNDLE_MANIFEST_SCHEMA_VERSION
    assert manifest["price_basis"] == "raw_with_adj_factor"
    assert {
        "schema_version",
        "bundle_id",
        "created_at",
        "source_provider",
        "source_version",
        "tables",
        "price_basis",
    }.issubset(manifest.keys())


def test_strategy_card_execution_and_intent_schema_contracts() -> None:
    """Strategy card YAML example validates under C4 cards.py; execution/intent enums align."""
    card_md = (SCHEMA_DIR / "strategy_card.schema.md").read_text(encoding="utf-8")
    yaml_blocks = _extract_code_blocks(card_md, "yaml")
    assert len(yaml_blocks) == 1
    sample_card = yaml.safe_load(yaml_blocks[0])
    assert set(sample_card.keys()).issubset(_ALLOWED_CARD_KEYS)
    assert set(sample_card["risk_budget"].keys()).issubset(_ALLOWED_RISK_BUDGET_KEYS)
    validate_card(sample_card)

    exec_md = (SCHEMA_DIR / "execution_record.schema.md").read_text(encoding="utf-8")
    exec_blocks = _extract_code_blocks(exec_md, "text")
    assert len(exec_blocks) >= 4
    declared_statuses = {line.strip() for line in exec_blocks[2].splitlines() if line.strip()}
    assert {
        "FILLED",
        "PARTIAL",
        "REJECTED",
        "NO_TRADE_DRIFT_BELOW_THRESHOLD",
        "NO_TRADE_MIN_NOTIONAL",
        "PENDING",
        "EXPIRED",
    }.issubset(declared_statuses)

    intent_md = (SCHEMA_DIR / "target_portfolio_intent.schema.md").read_text(encoding="utf-8")
    assert {"READY", "NO_REBALANCE", "DATA_BLOCKED"}.issubset(_extract_backtick_tokens(intent_md))
    intent_blocks = _extract_code_blocks(intent_md, "text")
    forbidden_block = "\n".join(intent_blocks)
    for forbidden in (
        "future_return",
        "entry_price",
        "filled_notional",
        "commission",
        "slippage",
        "nav",
    ):
        assert forbidden in forbidden_block


def test_suite_has_no_unrestored_direct_sys_modules_mutation() -> None:
    """Guard against direct `sys.modules[k] = v` writes without monkeypatch/cleanup in tests/."""
    offenders: list[str] = []
    for py_file in sorted(TESTS_DIR.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Subscript)
                        and isinstance(target.value, ast.Attribute)
                        and isinstance(target.value.value, ast.Name)
                        and target.value.value.id == "sys"
                        and target.value.attr == "modules"
                    ):
                        offenders.append(f"{py_file.relative_to(REPO_ROOT)}:{node.lineno}")
    assert offenders == [], f"direct sys.modules assignment without monkeypatch: {offenders}"
