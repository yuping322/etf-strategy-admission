"""Unit tests for M3b L1 rules split and governance unification."""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path

import pytest

from etf_strategy_admission import automated_governance, governance, rules
from etf_strategy_admission.governance import automated as gov_automated
from etf_strategy_admission.governance import manual as gov_manual
from etf_strategy_admission.governance import store as gov_store
from etf_strategy_admission.rules import (
    builder as rules_builder,
)
from etf_strategy_admission.rules import (
    compiler as rules_compiler,
)
from etf_strategy_admission.rules import (
    definitions as rules_definitions,
)

FORBIDDEN_IMPORTS = ("research", "runtime", "daily_paper", "portfolio.backtest", "cli")


def _package_root() -> Path:
    return Path(rules.__file__).resolve().parent.parent


def _collect_imported_modules(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level > 0:
                imported.add(mod)
            else:
                imported.add(mod)
    return imported


def test_rules_and_governance_package_layout() -> None:
    root = _package_root()
    assert not (root / "rules.py").exists()
    assert not (root / "governance.py").exists()
    assert (root / "automated_governance.py").is_file()

    for name in ("__init__.py", "definitions.py", "compiler.py", "builder.py"):
        assert (root / "rules" / name).is_file()
    for name in ("__init__.py", "store.py", "manual.py", "automated.py"):
        assert (root / "governance" / name).is_file()


def test_rules_reexports_match_submodules() -> None:
    assert rules.DEFAULT_RULES is rules_definitions.DEFAULT_RULES
    assert rules.V2_OR_NEWER_RULE_SETS is rules_definitions.V2_OR_NEWER_RULE_SETS
    assert rules.is_v2_or_newer_rules is rules_definitions.is_v2_or_newer_rules
    assert rules._RESULT_SEVERITY is rules_definitions._RESULT_SEVERITY
    assert rules.RuleSet is rules_definitions.RuleSet
    assert rules.load_rules is rules_definitions.load_rules
    assert rules._deep_merge is rules_definitions._deep_merge

    assert rules.compare is rules_compiler.compare
    assert rules.aggregate_rule_results is rules_compiler.aggregate_rule_results
    assert rules._append_compiled is rules_compiler._append_compiled

    assert rules.compile_evaluation_rule_board is rules_builder.compile_evaluation_rule_board
    assert rules._compile_family_rows is rules_builder._compile_family_rows
    assert rules._compile_product_rows is rules_builder._compile_product_rows


def test_governance_reexports_and_facade_identity() -> None:
    assert governance.DataGovernancePolicy is gov_manual.DataGovernancePolicy
    assert governance.build_data_governance_policy is gov_manual.build_data_governance_policy
    assert governance.verify_data_policy is gov_manual.verify_data_policy
    assert governance.persist_data_policy_receipt is gov_manual.persist_data_policy_receipt
    assert governance.load_json_artifact is gov_store.load_json_artifact
    assert governance.persist_immutable_artifact is gov_store.persist_immutable_artifact
    assert governance.file_sha256 is gov_store.file_sha256

    assert automated_governance.DATA_POLICY_SCHEMA == gov_automated.DATA_POLICY_SCHEMA
    assert (
        automated_governance.build_data_technical_policy
        is gov_automated.build_data_technical_policy
    )
    assert (
        automated_governance.load_technical_evidence_set
        is gov_automated.load_technical_evidence_set
    )
    assert automated_governance.persist_immutable_artifact is gov_store.persist_immutable_artifact
    assert automated_governance.file_sha256 is gov_store.file_sha256


@pytest.mark.parametrize("pkg_name", ["rules", "governance"])
def test_no_forbidden_imports_in_l1_packages(pkg_name: str) -> None:
    pkg_dir = _package_root() / pkg_name
    for py_file in sorted(pkg_dir.rglob("*.py")):
        for mod in _collect_imported_modules(py_file):
            for forbidden in FORBIDDEN_IMPORTS:
                assert not (
                    mod == forbidden
                    or mod.startswith(f"{forbidden}.")
                    or mod == f"etf_strategy_admission.{forbidden}"
                    or mod.startswith(f"etf_strategy_admission.{forbidden}.")
                ), f"Forbidden import '{mod}' found in {py_file}"


def test_store_persist_immutable_idempotent_and_conflict(tmp_path: Path) -> None:
    identity = {"strategy_id": "s1", "version": "1"}
    payload_v1 = {"strategy_id": "s1", "value": 1, "created_at": "2026-01-01T00:00:00Z"}
    payload_v1_later = {"strategy_id": "s1", "value": 1, "created_at": "2026-01-02T00:00:00Z"}
    payload_conflict = {"strategy_id": "s1", "value": 2, "created_at": "2026-01-02T00:00:00Z"}

    path = gov_store.persist_immutable_artifact(
        payload_v1,
        tmp_path,
        "sample",
        identity,
        conflict_label="automated",
    )
    assert path.exists()
    assert gov_store.load_json_artifact(path) == payload_v1
    assert gov_store.file_sha256(path) == hashlib.sha256(path.read_bytes()).hexdigest()

    # Different created_at with identical content is idempotent.
    same_path = gov_store.persist_immutable_artifact(
        payload_v1_later,
        tmp_path,
        "sample",
        identity,
        conflict_label="automated",
    )
    assert same_path == path

    # Mutated payload under the same identity raises FileExistsError.
    with pytest.raises(FileExistsError, match="immutable automated artifact conflict"):
        gov_store.persist_immutable_artifact(
            payload_conflict,
            tmp_path,
            "sample",
            identity,
            conflict_label="automated",
        )


def test_rules_smoke_across_submodules() -> None:
    rs = rules_definitions.load_rules()
    assert rs.rule_set_id == "etf_decision_rules/2.0"
    assert rules_compiler.compare(0.5, promote=0.3, reject=0.0) == "PASS"
    assert rules_compiler.compare(-0.1, promote=0.3, reject=0.0) == "REJECT"
    assert rules_compiler.aggregate_rule_results(["PASS", "WATCH"]) == "Watch"
    assert rules_compiler.aggregate_rule_results(["PASS", "NOT_APPLICABLE"]) == "Promote"
