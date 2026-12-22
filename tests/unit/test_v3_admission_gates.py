"""Unit and CLI integration tests for Admission v3.0 rules, orchestrator, and CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from etf_strategy_admission.review.gates_v3 import (
    SCHEMA_VERSION_V3,
    aggregate_v3_verdict,
    load_v3_rules,
)
from etf_strategy_admission.rules import load_rules

ROOT = Path(__file__).resolve().parents[2]
RULES_V2_PATH = ROOT / "config" / "etf_decision_rules" / "2.0" / "rules.yaml"
RULES_V3_PATH = ROOT / "config" / "etf_decision_rules" / "3.0" / "rules.yaml"
BUCKETS_PATH = ROOT / "config" / "instrument_macro_buckets.yaml"
CATALOG_PATH = ROOT / "config" / "instrument_catalog.yaml"
DIAGNOSTIC_SCRIPT = ROOT / "tools" / "run_v3_gate_diagnostic.py"


def test_v3_rules_yaml_preserves_v2_keys_and_loads_typed_configs() -> None:
    v2 = yaml.safe_load(RULES_V2_PATH.read_text(encoding="utf-8"))
    v3 = yaml.safe_load(RULES_V3_PATH.read_text(encoding="utf-8"))

    assert v3["rule_set_id"] == "etf_decision_rules/3.0"
    for key in (
        "product_policies",
        "common_paper_gates",
        "evaluation_profiles",
        "forward_gates",
        "recommended_paper_allocations",
    ):
        assert key in v3
        assert set(v2[key].keys()).issubset(set(v3[key].keys()))

    # Must also load cleanly via legacy rules.load_rules()
    legacy_rs = load_rules(project_root=ROOT, rule_set_id="etf_decision_rules/3.0")
    assert legacy_rs.rule_set_id == "etf_decision_rules/3.0"

    parsed = load_v3_rules(RULES_V3_PATH)
    assert parsed["rule_set_id"] == "etf_decision_rules/3.0"
    assert len(parsed["core_engine_ids"]) == 4
    assert len(parsed["g1_index_splice"].stress_windows) == 4
    assert parsed["g2_lookthrough_overlap"].time_avg_overlap_reject == 0.65
    assert parsed["g3_residual_orthogonality"].residual_sharpe_promote == 0.40
    assert parsed["g4_counterfactual_stress"].bond_drift_haircut_bps_base == -200.0


def test_macro_buckets_yaml_covers_all_catalog_instruments() -> None:
    catalog = yaml.safe_load(CATALOG_PATH.read_text(encoding="utf-8"))
    buckets = yaml.safe_load(BUCKETS_PATH.read_text(encoding="utf-8"))

    cat_syms = set(catalog["instruments"].keys())
    bucket_syms = set(buckets["instruments"].keys())
    assert cat_syms == bucket_syms


@pytest.mark.parametrize(
    ("statuses", "g1_flags", "is_core", "expected_verdict", "expected_pass"),
    [
        (("PASS", "PASS", "PASS", "PASS"), [], True, "PROMOTE", True),
        (("PASS", "WATCH", "PASS", "PASS"), [], True, "WATCH", False),
        (("PASS", "WATCH", "REJECT", "PASS"), [], True, "REJECT", False),
        (("PASS", "PASS", "PASS", "REJECT"), [], True, "REJECT", False),
        (("PASS", "PASS", "PASS", "PASS"), ["PROXY_UNVERIFIED"], True, "WATCH", False),
        (("PASS", "PASS", "PASS", "PASS"), ["PROXY_UNVERIFIED"], False, "PROMOTE", True),
    ],
)
def test_aggregate_v3_verdict_matrix_and_json_certificate(
    statuses: tuple[str, str, str, str],
    g1_flags: list[str],
    is_core: bool,
    expected_verdict: str,
    expected_pass: bool,
) -> None:
    cert = aggregate_v3_verdict(
        {"gate": "G1_INDEX_SPLICE", "status": statuses[0], "flags": g1_flags},
        {"gate": "G2_LOOKTHROUGH_OVERLAP", "status": statuses[1], "flags": []},
        {"gate": "G3_RESIDUAL_ORTHOGONALITY", "status": statuses[2], "flags": []},
        {"gate": "G4_COUNTERFACTUAL_STRESS", "status": statuses[3], "flags": []},
        strategy_id="test_strategy",
        is_core_candidate=is_core,
    )

    assert cert.verdict == expected_verdict
    assert cert.pass_gate is expected_pass
    assert cert.schema_version == SCHEMA_VERSION_V3

    payload = cert.to_dict()
    encoded = json.dumps(payload, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded["verdict"] == expected_verdict
    assert decoded["pass_gate"] is expected_pass


def test_run_v3_gate_diagnostic_self_check_cli_end_to_end(tmp_path: Path) -> None:
    out_json = tmp_path / "diag.json"
    out_md = tmp_path / "diag.md"

    proc = subprocess.run(
        [
            sys.executable,
            str(DIAGNOSTIC_SCRIPT),
            "--self-check",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
    assert out_json.is_file()
    assert out_md.is_file()

    ledger = json.loads(out_json.read_text(encoding="utf-8"))
    assert ledger["mode"] == "self_check"
    assert ledger["summary"]["total"] == 3

    by_id = {c["strategy_id"]: c for c in ledger["certificates"]}
    assert by_id["cand_orthogonal_commodity_cta"]["verdict"] == "PROMOTE"
    assert by_id["cand_disguised_cgb_gold_clone"]["verdict"] == "REJECT"
    assert by_id["cand_2015_crash_blindspot"]["verdict"] == "REJECT"
    assert "STRESS_BREACH:crash_2015" in by_id["cand_2015_crash_blindspot"]["flags"]


def test_blocked_precedence_and_json_safe_and_unknown_status() -> None:
    import numpy as np
    import pandas as pd

    from etf_strategy_admission.review.gates_v3 import _json_safe

    cert_blocked = aggregate_v3_verdict(
        {"gate": "G1", "status": "REJECT", "flags": []},
        {"gate": "G2", "status": "BLOCKED", "flags": ["NON_FINITE"]},
        {"gate": "G3", "status": "WATCH", "flags": []},
        {"gate": "G4", "status": "PASS", "flags": []},
        strategy_id="s_blocked",
    )
    assert cert_blocked.verdict == "BLOCKED"
    assert cert_blocked.pass_gate is False
    assert cert_blocked.summary["blocked_count"] == 1

    cert_unknown = aggregate_v3_verdict(
        {"gate": "G1", "status": "WEIRD", "flags": []},
        {"gate": "G2", "status": "PASS", "flags": []},
        {"gate": "G3", "status": "PASS", "flags": []},
        {"gate": "G4", "status": "PASS", "flags": []},
        strategy_id="s_unknown",
    )
    assert cert_unknown.verdict == "WATCH"

    safe = _json_safe(
        {
            "arr": np.array([1.0, np.inf, 2.0]),
            "ser": pd.Series([3.0, np.nan]),
            "tags": {"b", "a"},
        }
    )
    assert safe == {"arr": [1.0, None, 2.0], "ser": [3.0, None], "tags": ["a", "b"]}
    json.dumps(safe, allow_nan=False)


def test_diagnostic_cli_leave_one_out_and_rules_dir(tmp_path: Path) -> None:
    import numpy as np
    import pandas as pd

    ledgers = tmp_path / "ledgers"
    dates = pd.bdate_range("2019-01-02", periods=100)
    rng = np.random.default_rng(9)
    for sid, sym in (("core_a", "510300.SH"), ("core_b", "159980.SZ")):
        sdir = ledgers / sid
        sdir.mkdir(parents=True)
        pd.DataFrame(
            {"trade_date": dates, "net_return": rng.normal(0.0004, 0.006, size=len(dates))}
        ).to_csv(sdir / "daily_returns.csv", index=False)
        pd.DataFrame({"trade_date": dates, "security_code": sym, "actual_weight": 1.0}).to_csv(
            sdir / "holdings.csv", index=False
        )

    out_json = tmp_path / "out.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(DIAGNOSTIC_SCRIPT),
            "--rules",
            str(RULES_V3_PATH.parent),
            "--ledgers-dir",
            str(ledgers),
            "--core-ids",
            "core_a,core_b,missing_core",
            "--output-json",
            str(out_json),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "missing_core" in proc.stderr
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    by_id = {c["strategy_id"]: c for c in payload["certificates"]}
    # Leave-one-out: core_a must NOT compare against itself
    assert "core_a" not in by_id["core_a"]["gate_results"]["G2"]["pairwise_overlap"]
    assert "core_b" in by_id["core_a"]["gate_results"]["G2"]["pairwise_overlap"]


def test_admission_config_v3_enforces_v2_plus_scenario_checks() -> None:
    from datetime import datetime, timezone

    from etf_strategy_admission.config import AdmissionConfig, StrategyAllocation
    from etf_strategy_admission.models import ExecutionScenario
    from etf_strategy_admission.rules import is_v2_or_newer_rules

    assert is_v2_or_newer_rules("etf_decision_rules/2.0") is True
    assert is_v2_or_newer_rules("etf_decision_rules/3.0") is True
    assert is_v2_or_newer_rules("etf_admission_rules_v1") is False

    base_scenario = ExecutionScenario(
        scenario_id="primary",
        execution_model="next_open",
        scenario_role="primary",
    )
    with pytest.raises(ValueError, match="stress scenario"):
        AdmissionConfig(
            schema_version="etf_admission_config/1.0",
            run_id="r1",
            mode="admission",
            start="2024-01-01",
            end="2024-02-01",
            as_of=datetime(2024, 2, 1, tzinfo=timezone.utc),
            output_root=Path("var/runs"),
            allocations=(
                StrategyAllocation(
                    strategy_id="s1",
                    version="1.0",
                    allocation=1.0,
                    profile_id="p1",
                ),
            ),
            primary_scenario="primary",
            scenarios=(base_scenario,),
            benchmark_id="cash",
            strict=True,
            decision_rule_set="etf_decision_rules/3.0",
            fail_closed=True,
        )
