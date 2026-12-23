"""Tests for M1 CI quality gate, release_integrity combo coverage, and .gitignore."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_release_integrity():
    source = REPO_ROOT / "tools" / "release_integrity.py"
    spec = importlib.util.spec_from_file_location("release_integrity_m1", source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_release_integrity_tracks_all_daily_paper_combos() -> None:
    ri = _load_release_integrity()
    digests = ri.config_digests(REPO_ROOT)
    for letter in "abcdefghijklmnop":
        assert f"daily_paper_combo_{letter}_sha256" in digests
        assert f"portfolio_policy_combo_{letter}_sha256" in digests


def test_release_integrity_dynamically_discovers_future_combos(tmp_path: Path) -> None:
    ri = _load_release_integrity()
    release = tmp_path / "release"
    cfg_dir = release / "source" / "config"
    cfg_dir.mkdir(parents=True)

    (cfg_dir / "daily_paper_combo_z.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "etf_daily_paper/1.0",
                "portfolio_policy": "portfolio_policy_combo_z.yaml",
                "strategies": [
                    {"strategy_id": "strat_1", "version": "v1", "allocation": 1.0},
                ],
            }
        ),
        encoding="utf-8",
    )
    (cfg_dir / "portfolio_policy_combo_z.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "portfolio_policy/1.0",
                "strategy_weights": [
                    {"strategy_id": "strat_1", "version": "v1", "weight": 0.8},
                ],
            }
        ),
        encoding="utf-8",
    )

    digests = ri.config_digests(release)
    assert "daily_paper_combo_z_sha256" in digests
    assert "portfolio_policy_combo_z_sha256" in digests
    assert "combo_z_policy_weights_mismatch" in ri.check_combo_policy_consistency(release)


def test_combo_policy_consistency_passes_on_repo_configs() -> None:
    ri = _load_release_integrity()
    assert ri.check_combo_policy_consistency(REPO_ROOT) == []


def test_combo_policy_consistency_detects_mismatch_in_verify(tmp_path: Path) -> None:
    ri = _load_release_integrity()
    release = tmp_path / "release"
    cfg_dir = release / "source" / "config"
    cfg_dir.mkdir(parents=True)

    (cfg_dir / "daily_paper_combo_a.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "etf_daily_paper/1.0",
                "portfolio_policy": "portfolio_policy_combo_a.yaml",
                "strategies": [
                    {"strategy_id": "strat_1", "version": "v1", "allocation": 0.6},
                    {"strategy_id": "strat_2", "version": "v1", "allocation": 0.4},
                ],
            }
        ),
        encoding="utf-8",
    )
    (cfg_dir / "portfolio_policy_combo_a.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "portfolio_policy/1.0",
                "strategy_weights": [
                    {"strategy_id": "strat_1", "version": "v1", "weight": 0.5},
                    {"strategy_id": "strat_2", "version": "v1", "weight": 0.5},
                ],
            }
        ),
        encoding="utf-8",
    )

    digests = ri.config_digests(release)
    manifest = {
        "release_id": "test-mismatch",
        "release_sha256": ri.release_hash(release),
        **digests,
    }
    (release / "release_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    receipt = ri.verify(release)
    assert receipt["status"] == "BLOCK"
    assert "combo_a_policy_weights_mismatch" in receipt["issues"]


def test_gitignore_ignores_logs_dir_and_log_txt_files() -> None:
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "logs/" in gitignore
    assert "*_log.txt" in gitignore

    for sample in ("logs/runtime.log", "trade_log.txt", "nested/position_log.txt"):
        proc = subprocess.run(
            ["git", "check-ignore", "--no-index", sample],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Expected .gitignore to ignore {sample}"
