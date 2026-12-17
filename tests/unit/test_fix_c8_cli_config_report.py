"""
Unit tests for C8 fixes: daily_report XSS/path traversal/atomic I/O, config strict bools/paths, and
CLI contracts.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
import yaml

from etf_strategy_admission import cli, daily_report
from etf_strategy_admission.artifacts import write_json
from etf_strategy_admission.config import (
    load_config,
    normalize_daily_config_paths,
    resolve_config_relative_path,
)
from etf_strategy_admission.daily_paper import load_daily_config
from etf_strategy_admission.daily_report import render_daily_report
from etf_strategy_admission.forward import ForwardStateCorruptionError, write_forward_plan_v4

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_job_manifest(
    tmp_path: Path,
    payload: dict[str, Any],
    *,
    job_dir_name: str = "job_id=job_1",
) -> Path:
    state_root = tmp_path / "state"
    job_manifest = state_root / "jobs" / job_dir_name / "manifest.json"
    job_manifest.parent.mkdir(parents=True, exist_ok=True)
    write_json(job_manifest, payload)
    return job_manifest


def _base_admission_dict(**overrides: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "schema_version": "etf_admission_config/1.0",
        "run": {
            "run_id": "test_run_c8",
            "mode": "admission",
            "start": "2024-01-01",
            "end": "2024-12-31",
            "as_of": "2024-12-31T16:00:00+08:00",
        },
        "data": {
            "strict": True,
            "require_bundle_manifest": False,
        },
        "decision": {
            "rule_set": "etf_admission_rules_v1",
            "fail_closed": True,
            "lockbox_available": False,
        },
        "outputs": {"root": "var/runs"},
        "strategies": [
            {
                "strategy_id": "etf_momentum_return",
                "version": "v2",
                "allocation": 0.5,
                "profile_id": "default",
                "required": False,
                "enabled": True,
            }
        ],
        "evaluation": {
            "primary_scenario": "base",
            "scenarios": [
                {
                    "scenario_id": "base",
                    "scenario_role": "primary",
                    "allow_renormalize_after_reject": False,
                    "allow_stale_underlying": False,
                    "auto_size_down_for_fees": False,
                }
            ],
        },
    }
    raw.update(overrides)
    return raw


# ---------------------------------------------------------------------------
# 1. daily_report.py: HTML XSS, Path Traversal [F1-6], Atomic Writes
# ---------------------------------------------------------------------------


def test_daily_report_escapes_xss_in_text_and_attributes(tmp_path: Path) -> None:
    xss_script = "<script>alert('xss')</script>"
    xss_attr = 'PASS" onmouseover="alert(1)'
    manifest_payload = {
        "job_id": "job_xss_01",
        "trade_date": "2026-12-16",
        "status": xss_attr,
        "reason": f"alert {xss_script}",
        "data_latest_date": f"2026-12-16{xss_script}",
        "bundle_sha256": f"abc{xss_script}",
        "release_id": f"rel{xss_script}",
        "release_sha256": f"rsha{xss_script}",
        "strategies": [
            {
                "strategy_id": "strat_safe_1",
                "version": f"v1{xss_script}",
                "status": xss_attr,
                "blocks": [xss_script, 'quote"block'],
                "artifact_path": "javascript:alert(1)",
            }
        ],
        "portfolio": {
            "portfolio_id": "port_safe_1",
            "status": xss_attr,
            "action": xss_script,
            "target_weights": {f"510300.SH{xss_script}": 0.5},
            "attribution_by_code": {f"510300.SH{xss_script}": {"strat_safe_1": 0.5}},
            "breaches": [{"rule": xss_script}],
        },
    }
    job_manifest = _make_job_manifest(tmp_path, manifest_payload)
    report_root = tmp_path / "reports"
    # Pre-seed an existing date directory with quotes in name to test _write_report_indexes escaping
    evil_dir = report_root / 'date=2026-12-15"onclick="alert(1)'
    evil_dir.mkdir(parents=True, exist_ok=True)
    (evil_dir / "index.html").write_text("<html></html>", encoding="utf-8")

    index_path = render_daily_report(job_manifest, report_root)
    html_files = [
        index_path,
        index_path.parent / "strategy_id=strat_safe_1.html",
        index_path.parent / "portfolio_id=port_safe_1.html",
        report_root / "index.html",
        report_root / "latest.html",
    ]
    for html_file in html_files:
        content = html_file.read_text(encoding="utf-8")
        assert "<script>" not in content, f"raw <script> leaked in {html_file}"
        assert 'onmouseover="alert(1)' not in content, f"raw attr breakout in {html_file}"
        assert 'onclick="alert(1)' not in content, f"raw index attr breakout in {html_file}"
        assert 'href="javascript:' not in content, f"javascript: href leaked in {html_file}"

    strat_html = (index_path.parent / "strategy_id=strat_safe_1.html").read_text(encoding="utf-8")
    assert "&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;" in strat_html
    assert 'href="#"' in strat_html


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("trade_date", "../../evil_date"),
        ("strategy_id", "../../evil_strat"),
        ("portfolio_id", "../../evil_port"),
        ("strategy_id", "bad/slash"),
        ("portfolio_id", "bad\\backslash"),
        ("strategy_id", "<script>"),
    ],
)
def test_daily_report_blocks_path_traversal_identifiers(
    tmp_path: Path, field: str, bad_value: str
) -> None:
    payload: dict[str, Any] = {
        "job_id": "job_ok",
        "trade_date": "2026-12-16",
        "status": "PASS",
        "strategies": [{"strategy_id": "strat_ok", "status": "PASS"}],
        "portfolio": {"portfolio_id": "port_ok", "status": "READY"},
    }
    if field == "trade_date":
        payload["trade_date"] = bad_value
    elif field == "strategy_id":
        payload["strategies"][0]["strategy_id"] = bad_value
    elif field == "portfolio_id":
        payload["portfolio"]["portfolio_id"] = bad_value

    job_manifest = _make_job_manifest(tmp_path, payload)
    report_root = tmp_path / "reports"
    with pytest.raises(ValueError, match="invalid"):
        render_daily_report(job_manifest, report_root)
    assert not (tmp_path / "evil_date").exists()
    assert not (tmp_path / "evil_strat.html").exists()
    assert not (tmp_path / "evil_port.html").exists()


def test_daily_report_blocks_job_id_path_traversal_on_second_job(tmp_path: Path) -> None:
    report_root = tmp_path / "reports"
    first_manifest = _make_job_manifest(
        tmp_path,
        {
            "job_id": "job_first",
            "trade_date": "2026-12-16",
            "status": "PASS",
            "strategies": [{"strategy_id": "strat_ok", "status": "PASS"}],
        },
        job_dir_name="job_id=job_first",
    )
    render_daily_report(first_manifest, report_root)

    second_manifest = _make_job_manifest(
        tmp_path,
        {
            "job_id": "../../escaped_job",
            "trade_date": "2026-12-16",
            "status": "PASS",
            "strategies": [{"strategy_id": "strat_ok", "status": "PASS"}],
        },
        job_dir_name="job_id=job_second",
    )
    with pytest.raises(ValueError, match="invalid job_id"):
        render_daily_report(second_manifest, report_root)
    assert not (tmp_path / "escaped_job").exists()


def test_daily_report_uses_atomic_write_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    written_paths: list[Path] = []
    real_atomic = daily_report.atomic_write_text

    def _spy(path: str | Path, content: str, *, encoding: str = "utf-8") -> Path:
        written_paths.append(Path(path))
        return real_atomic(path, content, encoding=encoding)

    monkeypatch.setattr(daily_report, "atomic_write_text", _spy)
    job_manifest = _make_job_manifest(
        tmp_path,
        {
            "job_id": "job_atomic_1",
            "trade_date": "2026-12-16",
            "status": "PASS",
            "strategies": [{"strategy_id": "strat_a", "status": "PASS"}],
            "portfolio": {"portfolio_id": "port_a", "status": "READY"},
        },
    )
    render_daily_report(job_manifest, tmp_path / "reports")
    names = {p.name for p in written_paths}
    assert {
        "strategy_id=strat_a.html",
        "portfolio_id=port_a.html",
        "index.html",
        "latest.html",
    } <= names


# ---------------------------------------------------------------------------
# 2. config.py & example YAML configs
# ---------------------------------------------------------------------------


def test_config_strict_bool_rejects_false_string_becoming_true(tmp_path: Path) -> None:
    raw = _base_admission_dict()
    raw["data"]["strict"] = "false"
    raw["data"]["require_bundle_manifest"] = "false"
    raw["decision"]["fail_closed"] = "false"
    raw["decision"]["lockbox_available"] = "0"
    raw["strategies"][0]["required"] = "no"
    raw["strategies"][0]["enabled"] = "false"
    raw["evaluation"]["scenarios"][0]["allow_renormalize_after_reject"] = "false"
    raw["evaluation"]["scenarios"][0]["allow_stale_underlying"] = "false"
    raw["evaluation"]["scenarios"][0]["auto_size_down_for_fees"] = "off"

    cfg_path = tmp_path / "admission.yaml"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")

    cfg = load_config(cfg_path)
    assert cfg.strict is False
    assert cfg.require_bundle_manifest is False
    assert cfg.fail_closed is False
    assert cfg.lockbox_available is False
    assert cfg.allocations[0].required is False
    assert cfg.allocations[0].enabled is False
    assert cfg.scenarios[0].allow_renormalize_after_reject is False
    assert cfg.scenarios[0].allow_stale_underlying is False
    assert cfg.scenarios[0].auto_size_down_for_fees is False


def test_config_strict_bool_raises_on_invalid_token(tmp_path: Path) -> None:
    raw = _base_admission_dict()
    raw["evaluation"]["scenarios"][0]["allow_stale_underlying"] = "maybe"
    cfg_path = tmp_path / "admission_bad.yaml"
    cfg_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="allow_stale_underlying"):
        load_config(cfg_path)


def test_daily_config_paths_normalized_against_config_dir_without_cwd_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = REPO_ROOT / "config" / "daily_paper.yaml"
    other_cwd = tmp_path / "unrelated_cwd"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    daily_cfg = normalize_daily_config_paths(load_daily_config(cfg_path), cfg_path)
    assert daily_cfg.state_dir == (REPO_ROOT / "var" / "forward" / "daily_paper_state").resolve()
    assert daily_cfg.report_dir == (REPO_ROOT / "var" / "forward" / "daily_paper_reports").resolve()
    assert resolve_config_relative_path("../var/x", cfg_path) == (REPO_ROOT / "var" / "x").resolve()


def test_example_configs_have_no_hardcoded_personal_paths() -> None:
    for yaml_path in sorted((REPO_ROOT / "config").glob("*.yaml")):
        text = yaml_path.read_text(encoding="utf-8")
        assert "/Users/yuping/" not in text, f"personal path remains in {yaml_path}"


# ---------------------------------------------------------------------------
# 3. cli.py contract fixes
# ---------------------------------------------------------------------------


def test_cli_forward_periodic_review_rejects_string_false_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pnl_path = tmp_path / "pnl.csv"
    pd.DataFrame(
        [
            {
                "trade_date": "2026-08-03",
                "nav": 1_000_000.0,
                "net_return": 0.0,
                "valid_forward_session": True,
            }
        ]
    ).to_csv(pnl_path, index=False)

    eligibility_path = tmp_path / "eligibility.json"
    write_json(
        eligibility_path,
        {
            "allowed": "false",
            "evidence_class": "automated",
        },
    )
    monkeypatch.setattr(
        cli,
        "load_technical_evidence_set",
        lambda _: (
            {
                "strategy_id": "etf_momentum_return",
                "strategy_version": "v2",
                "evidence_set_id": "ev_1",
            },
            {"eligibility": eligibility_path},
        ),
    )

    with pytest.raises(SystemExit, match="not eligible"):
        cli.main(
            [
                "forward-periodic-review",
                "--pnl",
                str(pnl_path),
                "--strategy-id",
                "etf_momentum_return",
                "--version",
                "v2",
                "--output-root",
                str(tmp_path / "out"),
                "--run-id",
                "rev_1",
                "--technical-evidence-set",
                str(tmp_path / "evidence.json"),
            ]
        )


@pytest.mark.parametrize(
    ("manifest", "expected_rc"),
    [
        ({"status": "PASS", "strategies": [{"status": "PASS"}]}, 0),
        ({"status": "NO_NEW_SESSION", "strategies": []}, 0),
        ({"status": "PARTIAL", "strategies": [{"status": "PASS"}, {"status": "BLOCKED_DATA"}]}, 1),
        ({"status": "FAILED", "strategies": [{"status": "BLOCKED_DATA"}]}, 1),
        ({"status": "PASS", "strategies": [{"status": "BLOCKED_DATA"}]}, 1),
        (
            {
                "status": "PASS",
                "strategies": [{"status": "PASS"}],
                "portfolio": {"status": "REJECTED_RISK_LIMIT"},
            },
            1,
        ),
        (
            {
                "status": "PASS",
                "strategies": [{"status": "PASS"}],
                "portfolio": {"status": "BLOCKED_SUBSTRATEGY"},
            },
            1,
        ),
    ],
)
def test_cli_daily_paper_run_exit_codes_and_portfolio_policy_passthrough(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manifest: dict[str, Any],
    expected_rc: int,
) -> None:
    captured: dict[str, Any] = {}

    def _fake_run_daily_paper(daily_config: Any, **kwargs: Any) -> dict[str, Any]:
        captured["config"] = daily_config
        captured["kwargs"] = kwargs
        return manifest

    monkeypatch.setattr(cli, "run_daily_paper", _fake_run_daily_paper)
    monkeypatch.setattr(cli, "fixture_provider", lambda: object())
    monkeypatch.setattr(cli, "fixture_registry", lambda _: object())

    policy_file = tmp_path / "portfolio_policy.yaml"
    policy_file.write_text("schema_version: portfolio_policy/1.0\n", encoding="utf-8")

    rc = cli.main(
        [
            "daily-paper-run",
            "--config",
            str(REPO_ROOT / "config" / "daily_paper.yaml"),
            "--fixture",
            "--portfolio-policy",
            str(policy_file),
        ]
    )
    assert rc == expected_rc
    assert captured["kwargs"]["portfolio_policy"] == policy_file
    assert captured["config"].state_dir.is_absolute()
    assert captured["config"].report_dir.is_absolute()


def test_cli_paper_replay_returns_nonzero_on_tampered_or_empty_book(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cli,
        "replay_paper_book",
        lambda _: {"status": "BLOCK", "issues": ["daily_pnl_hash_mismatch"]},
    )
    assert cli.main(["paper-replay", "--book-root", str(tmp_path)]) == 1

    monkeypatch.setattr(cli, "replay_paper_book", lambda _: {"status": "PASS", "issues": []})
    assert cli.main(["paper-replay", "--book-root", str(tmp_path)]) == 0


def test_cli_periodic_review_returns_nonzero_on_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pnl_path = tmp_path / "pnl.csv"
    pd.DataFrame([{"trade_date": "2026-08-03", "nav": 100.0, "net_return": 0.0}]).to_csv(
        pnl_path, index=False
    )

    class _FakeResult:
        recommendation = "Kill"
        board = pd.DataFrame([{"recommendation": "Kill"}])

    monkeypatch.setattr(cli, "review_strategy_periodically", lambda *a, **kw: _FakeResult())
    rc = cli.main(
        [
            "periodic-review",
            "--pnl",
            str(pnl_path),
            "--strategy-id",
            "s1",
            "--version",
            "v1",
        ]
    )
    assert rc == 1


def test_cli_evaluation_freeze_loads_yaml_period_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def _fake_build(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"freeze_id": "f1"}

    monkeypatch.setattr(cli, "build_evaluation_freeze", _fake_build)
    monkeypatch.setattr(cli, "persist_evaluation_freeze", lambda rec, root: root / "freeze.json")

    rc = cli.main(
        [
            "evaluation-freeze",
            "--output-root",
            str(tmp_path / "out"),
            "--run-id",
            "r1",
            "--strategy-id",
            "s1",
            "--strategy-version",
            "v1",
            "--card-sha256",
            "c1",
            "--rule-set-sha256",
            "rs1",
            "--period-spec",
            str(REPO_ROOT / "config" / "period_spec.yaml"),
            "--dependency-lock-sha256",
            "dl1",
            "--data-snapshot-sha256",
            "ds1",
        ]
    )
    assert rc == 0
    assert isinstance(captured["period_spec"], dict)
    assert captured["period_spec"]


def test_cli_baseline_run_supports_both_file_and_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run_001"
    run_dir.mkdir()
    manifest_file = run_dir / "manifest.json"
    write_json(manifest_file, {"status": "PASS", "hard_blocks": []})

    seen_paths: list[Path] = []

    def _fake_build_strategy_freeze(**kwargs: Any) -> dict[str, Any]:
        seen_paths.append(kwargs["baseline_run"])
        return {"freeze_id": "sf1"}

    monkeypatch.setattr(cli, "build_strategy_freeze", _fake_build_strategy_freeze)
    monkeypatch.setattr(cli, "persist_strategy_freeze", lambda rec, root: root / "sf.json")

    dummy = tmp_path / "dummy.json"
    write_json(dummy, {})

    for baseline_arg in (run_dir, manifest_file):
        rc = cli.main(
            [
                "strategy-freeze",
                "--output-root",
                str(tmp_path / "out"),
                "--strategy-id",
                "s1",
                "--strategy-version",
                "v1",
                "--card-sha256",
                "c",
                "--profile-sha256",
                "p",
                "--data-requirements-sha256",
                "d",
                "--strategy-artifact-sha256",
                "s",
                "--analysis-v2-artifact-sha256",
                "a",
                "--equivalence-approval",
                str(dummy),
                "--trial-census",
                str(dummy),
                "--data-policy",
                str(dummy),
                "--baseline-run",
                str(baseline_arg),
                "--observed-through",
                "2026-07-31",
                "--forward-start-after",
                "2026-07-31",
                "--approver",
                "tester",
                "--reason",
                "test",
            ]
        )
        assert rc == 0

    assert seen_paths == [manifest_file, manifest_file]


def test_cli_forward_book_replay_blocks_empty_dir_without_writing_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty_book = tmp_path / "empty_book"
    empty_book.mkdir()

    rc = cli.main(
        [
            "forward-book-replay",
            "--book-root",
            str(empty_book),
            "--strategy-id",
            "etf_momentum_return",
        ]
    )
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "BLOCK"
    assert out["reason"] == "empty_forward_book"
    assert not (empty_book / "strategy_id=etf_momentum_return").exists()


def test_cli_forward_book_replay_blocks_corrupted_state_and_passes_valid_book(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    book_root = tmp_path / "paper"
    sid = "etf_momentum_return"
    write_forward_plan_v4(
        book_root,
        trade_date="2026-08-03",
        expected_execution_date="2026-08-04",
        strategy_id=sid,
        strategy_version="v2",
        action="NO_POSITION",
        plan_status="READY",
        intent=pd.DataFrame(columns=["security_code", "target_weight"]),
        carried_target=pd.DataFrame(columns=["security_code", "target_weight"]),
        planned_orders=pd.DataFrame(columns=["security_code", "target_weight"]),
        config_sha256="c1",
        data_bundle_sha256="b1",
        data_policy_id="dp1",
        evidence_set_id="e1",
        freeze_id="f1",
        release_sha256="r1",
        known_at="2026-08-03T16:00:00+08:00",
        decision_at="2026-08-03T16:05:00+08:00",
        decision_timing_version="t1",
        execution_window_start="2026-08-04T09:30:00+08:00",
        previous_settlement_sha256=None,
    )

    rc_pass = cli.main(["forward-book-replay", "--book-root", str(book_root), "--strategy-id", sid])
    assert rc_pass == 0
    out_pass = json.loads(capsys.readouterr().out)
    assert out_pass["status"] == "PASS"

    def _raise_corrupt(*args: Any, **kwargs: Any) -> Any:
        raise ForwardStateCorruptionError("tampered settlement hash")

    monkeypatch.setattr(cli, "rebuild_forward_state", _raise_corrupt)
    rc_corrupt = cli.main(
        ["forward-book-replay", "--book-root", str(book_root), "--strategy-id", sid]
    )
    assert rc_corrupt == 1
    out_corrupt = json.loads(capsys.readouterr().out)
    assert out_corrupt["status"] == "BLOCK"
    assert out_corrupt["reason"] == "forward_state_corruption"
