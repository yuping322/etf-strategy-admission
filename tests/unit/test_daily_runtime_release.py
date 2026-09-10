from __future__ import annotations

import importlib.util
import json
from pathlib import Path


def _release_module(source: Path):
    spec = importlib.util.spec_from_file_location("release_integrity", source)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_release_hash_detects_source_mutation(tmp_path: Path) -> None:
    source = Path(__file__).parents[2] / "tools" / "release_integrity.py"
    module = _release_module(source)
    release = tmp_path / "release"
    (release / "source").mkdir(parents=True)
    (release / "source" / "app.py").write_text("value = 1\n")
    digest = module.release_hash(release)
    (release / "release_manifest.json").write_text(
        json.dumps({"release_id": "test", "release_sha256": digest})
    )
    assert module.verify(release)["status"] == "PASS"
    (release / "source" / "app.py").write_text("value = 2\n")
    assert module.verify(release)["status"] == "BLOCK"


def test_cron_scripts_pin_release_and_replace_old_etf_line() -> None:
    root = Path(__file__).parents[2]
    wrapper = (root / "tools" / "run_daily_paper_cron.sh").read_text(encoding="utf-8")
    installer = (root / "tools" / "install_daily_crontab.sh").read_text(encoding="utf-8")
    assert 'CONFIG="$RELEASE_ROOT/source/config/daily_paper.yaml"' in wrapper
    assert 'release_integrity.py" verify' in wrapper
    assert 'wheels/strategies"' in wrapper
    assert "grep -v" in installer
    assert "expected exactly one ETF cron line" in installer


def test_personal_cron_is_evidence_driven_and_never_requests_approval() -> None:
    root = Path(__file__).parents[2]
    wrapper = (root / "tools" / "run_personal_forward_cron.sh").read_text(encoding="utf-8")
    assert 'CONFIG="$RELEASE_ROOT/source/config/personal_forward.yaml"' in wrapper
    assert "golden-forward-prepare" in wrapper
    assert "--technical-evidence-set" in wrapper
    assert "data-source-verify" in wrapper
    assert "forward-periodic-review" in wrapper
    assert "--book-root" in wrapper
    assert "data_source_update_failed" in wrapper
    assert "dependency-verify" in wrapper
    assert "strategy-wheel-verify" in wrapper
    assert "registry-verify" in wrapper
    assert "--job-root" in wrapper
    assert "update_attempts" in wrapper
    assert "approver" not in wrapper
    assert "reviewer" not in wrapper


def test_daily_release_reuses_locked_strategy_wheels_and_publishes_atomically() -> None:
    root = Path(__file__).parents[2]
    builder = (root / "tools" / "build_daily_release.sh").read_text(encoding="utf-8")
    assert "ETF_ADMISSION_STRATEGY_WHEEL_DIR" in builder
    assert "strategy-wheel-verify" in builder
    assert 'mktemp -d "$RELEASE_ROOT/.${RELEASE_ID}.staging.XXXXXX"' in builder
    assert 'rm -rf "$BUILD_ROOT/venv"' in builder
    assert 'mv "$BUILD_ROOT" "$TARGET"' in builder
    assert 'uv build --wheel --out-dir "$BUILD_ROOT/wheels/strategies"' not in builder


def test_personal_cron_installer_replaces_legacy_etf_job() -> None:
    root = Path(__file__).parents[2]
    installer = (root / "tools" / "install_personal_forward_crontab.sh").read_text(
        encoding="utf-8"
    )
    assert "run_personal_forward_cron.sh" in installer
    assert "run_\\(daily\\|daily_paper\\|personal_forward\\)_cron.sh" in installer
    assert "expected exactly one personal ETF cron line" in installer
    assert "crontab - < \"$UPDATED\"" in installer
    assert "alarm 30" in installer
