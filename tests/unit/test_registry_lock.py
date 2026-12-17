from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from etf_strategy_admission.dependency.registry_lock import verify_registry_lock
from etf_strategy_admission.registry import StrategyRegistry
from etf_strategy_admission.runner_support import fixture_registry


def test_formal_registry_lock_matches_all_formal_bundles() -> None:
    root = Path(__file__).parents[2]
    receipt = verify_registry_lock(
        root / "dependency/strategy_registry.lock.yaml",
        fixture_registry(root),
        project_root=root,
    )
    assert receipt["status"] == "PASS"
    assert receipt["strategy_count"] == 21

    raw = yaml.safe_load((root / "dependency/strategy_registry.lock.yaml").read_text())
    assert all(item.get("strategy_module_sha256") for item in raw["strategies"])


def test_registry_lock_detects_card_drift(tmp_path: Path) -> None:
    root = Path(__file__).parents[2]
    raw = yaml.safe_load((root / "dependency/strategy_registry.lock.yaml").read_text())
    raw["strategies"][0]["card_sha256"] = "drift"
    path = tmp_path / "registry.lock.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    receipt = verify_registry_lock(path, fixture_registry(root), project_root=root)
    assert receipt["status"] == "BLOCK"
    assert any("registry_entry_mismatch" in issue for issue in receipt["issues"])


def test_registry_lock_detects_strategy_module_drift(tmp_path: Path) -> None:
    root = Path(__file__).parents[2]
    raw = yaml.safe_load((root / "dependency/strategy_registry.lock.yaml").read_text())
    raw["strategies"][0]["strategy_module_sha256"] = "drift"
    path = tmp_path / "registry.lock.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    receipt = verify_registry_lock(path, fixture_registry(root), project_root=root)
    assert receipt["status"] == "BLOCK"
    assert any("registry_entry_mismatch" in issue for issue in receipt["issues"])


def test_registry_verify_empty_installed_registry_is_structured_block(tmp_path: Path) -> None:
    path = tmp_path / "registry.lock.yaml"
    path.write_text(
        "schema_version: etf_strategy_registry_lock/1.0\nstrategies: []\n",
        encoding="utf-8",
    )
    receipt = verify_registry_lock(path, StrategyRegistry(), project_root=tmp_path)
    assert receipt["status"] == "BLOCK"
    assert receipt["issues"] == ["installed_registry:registry lock would contain no strategies"]
