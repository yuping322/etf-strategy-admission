from __future__ import annotations

import datetime
import http.client
import http.server
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import urllib.error
from pathlib import Path
from typing import Any

import pytest
import tomllib
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_notify_module():
    path = REPO_ROOT / "tools" / "notify_webhook.py"
    spec = importlib.util.spec_from_file_location("notify_webhook_c9_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. tools/notify_webhook.py: secret redaction & HTTP/network error handling
# ---------------------------------------------------------------------------


def test_notify_webhook_redacts_prefixed_env_vars_query_params_and_headers() -> None:
    nw = _load_notify_module()

    samples = [
        ("ETF_ADMISSION_DINGTALK_SECRET=SEC_SUPER_SECRET_123", "SEC_SUPER_SECRET_123"),
        ('ETF_ADMISSION_DINGTALK_SECRET="SEC_QUOTED_456"', "SEC_QUOTED_456"),
        (
            "ETF_ADMISSION_WEBHOOK_URL=https://example.com/plain/endpoint",
            "https://example.com/plain/endpoint",
        ),
        ("query ?token=TOK_ABC_999&foo=bar", "TOK_ABC_999"),
        ("params access_token=ACC_111&sign=SIG_222&webhook=HOOK_333", "ACC_111"),
        ("params access_token=ACC_111&sign=SIG_222&webhook=HOOK_333", "SIG_222"),
        ("params access_token=ACC_111&sign=SIG_222&webhook=HOOK_333", "HOOK_333"),
        ('{"access_token": "JSON_TOK", "secret": "JSON_SEC"}', "JSON_TOK"),
        ('{"access_token": "JSON_TOK", "secret": "JSON_SEC"}', "JSON_SEC"),
        ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig", "eyJhbGciOiJIUzI1NiJ9"),
        (
            "python notify_webhook.py --secret CLI_SEC_789 --webhook-url https://hooks.example.com/abc",
            "CLI_SEC_789",
        ),
    ]
    for raw, secret_val in samples:
        masked = nw.redact_secrets(raw)
        assert secret_val not in masked, f"Secret leaked in: {masked!r}"
        assert "[REDACTED" in masked

    # Ensure ordinary non-secret prose is not falsely redacted
    benign = "design: clean | assignment=ok | 510300.SH:35.0% | status=PASS"
    assert nw.redact_secrets(benign) == benign


def test_notify_webhook_catches_http_exception_and_redacts_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    nw = _load_notify_module()

    def _truncated(*args: object, **kwargs: object) -> None:
        raise http.client.IncompleteRead(b"partial", expected=100)

    monkeypatch.setattr(nw.urllib.request, "urlopen", _truncated)

    # Best-effort mode returns 0 and never crashes
    rc_best = nw.main(
        [
            "--webhook-url",
            "https://oapi.dingtalk.com/robot/send?access_token=LEAK_TOKEN_1",
            "--title",
            "T",
            "--message",
            "M",
            "--max-retries",
            "0",
            "--best-effort",
        ]
    )
    assert rc_best == 0
    err_best = capsys.readouterr().err
    assert "webhook_send_failed:" in err_best
    assert "LEAK_TOKEN_1" not in err_best

    # Strict mode returns 1 (still caught cleanly, not unhandled exception)
    rc_strict = nw.main(
        [
            "--webhook-url",
            "https://oapi.dingtalk.com/robot/send?access_token=LEAK_TOKEN_2",
            "--title",
            "T",
            "--message",
            "M",
            "--max-retries",
            "0",
        ]
    )
    assert rc_strict == 1
    err_strict = capsys.readouterr().err
    assert "webhook_send_failed:" in err_strict
    assert "LEAK_TOKEN_2" not in err_strict


def test_notify_webhook_never_retries_4xx_but_retries_5xx_and_http_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nw = _load_notify_module()

    # 1. 4xx must fail fast on attempt 1 (no blind retries)
    calls_4xx = 0

    def _fail_403(req: Any, timeout: float = 10.0) -> None:
        nonlocal calls_4xx
        calls_4xx += 1
        raise urllib.error.HTTPError(
            req.full_url, 403, "Forbidden", hdrs={}, fp=io.BytesIO(b"forbidden")
        )

    monkeypatch.setattr(nw.urllib.request, "urlopen", _fail_403)
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        nw.send_webhook(
            webhook_url="https://hooks.example.com/robot?token=abc",
            title="t",
            text="m",
            max_retries=3,
            retry_backoff=0.0,
        )
    assert exc_info.value.code == 403
    assert calls_4xx == 1

    # 2. 5xx and http.client.HTTPException retry and succeed
    attempts = 0

    class _OkResp:
        def __enter__(self) -> _OkResp:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return b'{"errcode": 0, "errmsg": "ok"}'

    def _flaky(req: Any, timeout: float = 10.0) -> _OkResp:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise http.client.BadStatusLine("truncated")
        if attempts == 2:
            raise urllib.error.HTTPError(
                req.full_url, 503, "Service Unavailable", hdrs={}, fp=io.BytesIO(b"busy")
            )
        return _OkResp()

    monkeypatch.setattr(nw.urllib.request, "urlopen", _flaky)
    receipt = nw.send_webhook(
        webhook_url="https://hooks.example.com/robot?token=abc",
        title="t",
        text="m",
        max_retries=2,
        retry_backoff=0.0,
    )
    assert receipt["errcode"] == 0
    assert attempts == 3


# ---------------------------------------------------------------------------
# 2. Shell script syntax & timezone checks
# ---------------------------------------------------------------------------


def test_all_shell_scripts_pass_bash_syntax_check() -> None:
    scripts = sorted((REPO_ROOT / "tools").glob("*.sh"))
    assert scripts, "expected tools/*.sh scripts"
    for script in scripts:
        proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert proc.returncode == 0, f"bash -n failed for {script.name}: {proc.stderr}"


def test_refresh_strategy_wheels_uses_shanghai_timezone() -> None:
    content = (REPO_ROOT / "tools" / "refresh_strategy_wheels.sh").read_text(encoding="utf-8")
    assert "$(TZ=Asia/Shanghai date +%Y%m%d)" in content
    assert "$(date +%Y%m%d)" not in content


# ---------------------------------------------------------------------------
# 3. tools/run_gha_combo_paper.sh: trade_date, action, ERR/EXIT trap, env pass-through
# ---------------------------------------------------------------------------


def _start_capture_server() -> tuple[http.server.HTTPServer, list[dict[str, Any]]]:
    received: list[dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            received.append({"path": self.path, "body": json.loads(raw)})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"errcode": 0, "errmsg": "ok"}')

        def log_message(self, format: str, *args: object) -> None:
            return None

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, received


def test_run_gha_combo_paper_parses_trade_date_and_action_and_signs_dingtalk(
    tmp_path: Path,
) -> None:
    work_root = tmp_path / "work"
    bundle_dir = work_root / "bundles" / "bundle_2026-12-16"
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "bundle_manifest.yaml").write_text("schema_version: test\n", encoding="utf-8")
    (work_root / "current_bundle.txt").write_text("bundles/bundle_2026-12-16\n", encoding="utf-8")
    cfg_file = tmp_path / "combo.yaml"
    cfg_file.write_text("schema_version: test\n", encoding="utf-8")

    # Fake CLI that succeeds on data-bundle-verify and emits a realistic daily_paper_job/1.0 JSON
    fake_cli = tmp_path / "fake_cli.sh"
    fake_cli.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
if [ "$1" = "data-bundle-verify" ]; then
  exit 0
fi
if [ "$1" = "daily-paper-run" ]; then
  cat <<'JSON'
{
  "schema_version": "daily_paper_job/1.0",
  "job_id": "daily_paper_2026-12-16_deadbeef",
  "trade_date": "2026-12-16",
  "status": "PASS",
  "portfolio": {
    "portfolio_id": "combo_a_pf",
    "status": "READY",
    "action": "REBALANCE",
    "breaches": [],
    "target_weights": {"510300.SH": 0.6, "518880.SH": 0.4}
  },
  "strategies": [
    {"strategy_id": "etf_momentum_return", "version": "v2", "status": "PASS", "action": "REBALANCE"}
  ]
}
JSON
  exit 0
fi
exit 1
""",
        encoding="utf-8",
    )
    fake_cli.chmod(fake_cli.stat().st_mode | stat.S_IXUSR)

    # Stub python wrapper that skips incremental update script (exits 0) and delegates everything
    # else
    fake_py = tmp_path / "fake_python.sh"
    fake_py.write_text(
        f"""#!/usr/bin/env bash
if [ "${{1:-}}" = "{REPO_ROOT}/scripts/update_tencent_etf_bundle.py" ]; then
  # Write pointer to existing bundle
  while [ "$#" -gt 0 ]; do
    if [ "$1" = "--pointer" ]; then
      printf '%s\\n' "{bundle_dir}" > "$2"
      break
    fi
    shift
  done
  exit 0
fi
exec "{sys.executable}" "$@"
""",
        encoding="utf-8",
    )
    fake_py.chmod(fake_py.stat().st_mode | stat.S_IXUSR)

    summary_file = tmp_path / "step_summary.md"
    server, received = _start_capture_server()
    try:
        port = server.server_address[1]
        env = os.environ.copy()
        env.update(
            {
                "GITHUB_STEP_SUMMARY": str(summary_file),
                "ETF_ADMISSION_WEBHOOK_URL": f"http://127.0.0.1:{port}/robot/send?access_token=tok",
                "ETF_ADMISSION_WEBHOOK_TYPE": "dingding",
                "ETF_ADMISSION_DINGTALK_SECRET": "SEC_GHA_SIGN_TEST",
            }
        )
        proc = subprocess.run(
            [
                "bash",
                str(REPO_ROOT / "tools" / "run_gha_combo_paper.sh"),
                "--combo",
                "combo_a_core_def",
                "--config",
                str(cfg_file),
                "--work-root",
                str(work_root),
                "--target-date",
                "2026-12-16",
                "--python",
                str(fake_py),
                "--cli",
                str(fake_cli),
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
    finally:
        server.shutdown()

    summary = summary_file.read_text(encoding="utf-8")
    assert "**Trade Date**: `2026-12-16`" in summary
    assert "`N/A`" not in summary
    assert "| `etf_momentum_return` | `v2` | `PASS` | `REBALANCE` |" in summary
    assert len(received) == 1
    assert "timestamp=" in received[0]["path"]
    assert "sign=" in received[0]["path"]
    assert "2026-12-16" in received[0]["body"]["markdown"]["title"]


def test_run_gha_combo_paper_err_exit_trap_alerts_on_mid_pipeline_failure(tmp_path: Path) -> None:
    work_root = tmp_path / "work"
    bundle_dir = work_root / "bundles" / "bundle_2026-12-16"
    bundle_dir.mkdir(parents=True)
    (bundle_dir / "bundle_manifest.yaml").write_text("schema_version: test\n", encoding="utf-8")
    (work_root / "current_bundle.txt").write_text("bundles/bundle_2026-12-16\n", encoding="utf-8")
    cfg_file = tmp_path / "combo.yaml"
    cfg_file.write_text("schema_version: test\n", encoding="utf-8")

    # CLI fails during data-bundle-verify (before step 3 summary/notify)
    fake_cli = tmp_path / "fail_cli.sh"
    fake_cli.write_text("#!/usr/bin/env bash\nexit 17\n", encoding="utf-8")
    fake_cli.chmod(fake_cli.stat().st_mode | stat.S_IXUSR)

    fake_py = tmp_path / "fake_python.sh"
    fake_py.write_text(
        f"""#!/usr/bin/env bash
if [ "${{1:-}}" = "{REPO_ROOT}/scripts/update_tencent_etf_bundle.py" ]; then
  while [ "$#" -gt 0 ]; do
    if [ "$1" = "--pointer" ]; then
      printf '%s\\n' "{bundle_dir}" > "$2"
      break
    fi
    shift
  done
  exit 0
fi
exec "{sys.executable}" "$@"
""",
        encoding="utf-8",
    )
    fake_py.chmod(fake_py.stat().st_mode | stat.S_IXUSR)

    summary_file = tmp_path / "step_summary.md"
    server, received = _start_capture_server()
    try:
        port = server.server_address[1]
        env = os.environ.copy()
        env.update(
            {
                "GITHUB_STEP_SUMMARY": str(summary_file),
                "ETF_ADMISSION_WEBHOOK_URL": f"http://127.0.0.1:{port}/bot/sendMessage",
                "ETF_ADMISSION_WEBHOOK_TYPE": "telegram",
                "ETF_ADMISSION_TELEGRAM_CHAT_ID": "-100999888",
            }
        )
        proc = subprocess.run(
            [
                "bash",
                str(REPO_ROOT / "tools" / "run_gha_combo_paper.sh"),
                "--combo",
                "combo_b_balanced_6",
                "--config",
                str(cfg_file),
                "--work-root",
                str(work_root),
                "--target-date",
                "2026-12-16",
                "--python",
                str(fake_py),
                "--cli",
                str(fake_cli),
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 17
    finally:
        server.shutdown()

    assert len(received) == 1
    assert received[0]["body"]["chat_id"] == "-100999888"
    assert "FAILED" in received[0]["body"]["text"]
    assert "bundle_verify" in received[0]["body"]["text"]
    assert "FAILED" in summary_file.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 4. Cron lock scripts: flock & stale-PID deadlock prevention
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "script_name",
    ["run_daily_paper_cron.sh", "run_personal_forward_cron.sh"],
)
def test_cron_scripts_use_flock_and_clean_stale_pid_fallback(script_name: str) -> None:
    content = (REPO_ROOT / "tools" / script_name).read_text(encoding="utf-8")
    assert "command -v flock" in content
    assert "flock -n 9" in content
    # Fallback must remove stale pid file before rmdir to prevent permanent deadlock
    assert '/bin/rm -f "$LOCK_DIR/pid"' in content


@pytest.mark.skipif(shutil.which("flock") is None, reason="requires the flock CLI")
def test_cron_flock_recovers_immediately_after_sigkill(tmp_path: Path) -> None:
    lock_file = tmp_path / "daily-paper.flock"
    holder = subprocess.Popen(
        ["bash", "-c", f'exec 9>"{lock_file}"; flock -n 9 || exit 99; echo LOCKED; sleep 30'],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout is not None
    assert holder.stdout.readline().strip() == "LOCKED"

    # While holder is alive, second non-blocking flock must fail cleanly
    contender = subprocess.run(
        ["bash", "-c", f'exec 9>"{lock_file}"; flock -n 9'],
        capture_output=True,
        text=True,
    )
    assert contender.returncode != 0

    # SIGKILL the holder: kernel immediately releases flock -> no deadlock
    holder.kill()
    holder.wait(timeout=5)
    after_kill = subprocess.run(
        ["bash", "-c", f'exec 9>"{lock_file}"; flock -n 9'],
        capture_output=True,
        text=True,
    )
    assert after_kill.returncode == 0


# ---------------------------------------------------------------------------
# 5. Crontab installers: injection rejection & crontab -l failure protection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "installer_name,wrapper_name",
    [
        ("install_daily_crontab.sh", "run_daily_paper_cron.sh"),
        ("install_personal_forward_crontab.sh", "run_personal_forward_cron.sh"),
    ],
)
def test_crontab_installers_reject_malicious_release_id(
    tmp_path: Path, installer_name: str, wrapper_name: str
) -> None:
    installer = REPO_ROOT / "tools" / installer_name
    bad_ids = [
        "rel;rm -rf /",
        "rel$(whoami)",
        "../escape",
        "rel\n* * * * * evil",
        "rel with spaces",
        "-leading-dash",
    ]
    for bad_id in bad_ids:
        env = os.environ.copy()
        env["ETF_ADMISSION_RELEASE_ID"] = bad_id
        env["ETF_ADMISSION_RELEASE_ROOT"] = str(tmp_path)
        proc = subprocess.run(["bash", str(installer)], env=env, capture_output=True, text=True)
        assert proc.returncode == 2
        assert "invalid ETF_ADMISSION_RELEASE_ID" in proc.stderr


@pytest.mark.parametrize(
    "installer_name,wrapper_name",
    [
        ("install_daily_crontab.sh", "run_daily_paper_cron.sh"),
        ("install_personal_forward_crontab.sh", "run_personal_forward_cron.sh"),
    ],
)
def test_crontab_installers_refuse_wipe_on_list_error_and_handle_empty_crontab(
    tmp_path: Path, installer_name: str, wrapper_name: str
) -> None:
    installer = REPO_ROOT / "tools" / installer_name
    rel_id = "rel-2026-12-16_v1.0"
    wrapper_path = tmp_path / "releases" / rel_id / "source" / "tools" / wrapper_name
    wrapper_path.parent.mkdir(parents=True)
    wrapper_path.write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    wrapper_path.chmod(wrapper_path.stat().st_mode | stat.S_IXUSR)

    # Case A: crontab -l fails with permission denied -> MUST NOT write crontab!
    wrote_marker = tmp_path / "wrote_marker"
    fake_crontab_err = tmp_path / "fake_crontab_err.sh"
    fake_crontab_err.write_text(
        f"""#!/usr/bin/env bash
if [ "${{1:-}}" = "-l" ]; then
  echo "crontab: permission denied" >&2
  exit 1
fi
echo "WIPED" > "{wrote_marker}"
exit 0
""",
        encoding="utf-8",
    )
    fake_crontab_err.chmod(fake_crontab_err.stat().st_mode | stat.S_IXUSR)

    env = os.environ.copy()
    env["ETF_ADMISSION_RELEASE_ID"] = rel_id
    env["ETF_ADMISSION_RELEASE_ROOT"] = str(tmp_path / "releases")
    env["ETF_ADMISSION_CRONTAB_BIN"] = str(fake_crontab_err)

    proc_err = subprocess.run(["bash", str(installer)], env=env, capture_output=True, text=True)
    assert proc_err.returncode == 2
    assert "refusing to overwrite" in proc_err.stderr
    assert not wrote_marker.exists()

    # Case B: crontab -l says "no crontab for user" -> proceeds and installs 1 line
    store_file = tmp_path / "crontab_store.txt"
    fake_crontab_ok = tmp_path / "fake_crontab_ok.sh"
    fake_crontab_ok.write_text(
        f"""#!/usr/bin/env bash
if [ "${{1:-}}" = "-l" ]; then
  if [ ! -f "{store_file}" ]; then
    echo "no crontab for testuser" >&2
    exit 1
  fi
  cat "{store_file}"
  exit 0
fi
if [ "${{1:-}}" = "-" ]; then
  cat > "{store_file}"
  exit 0
fi
exit 1
""",
        encoding="utf-8",
    )
    fake_crontab_ok.chmod(fake_crontab_ok.stat().st_mode | stat.S_IXUSR)
    env["ETF_ADMISSION_CRONTAB_BIN"] = str(fake_crontab_ok)

    proc_ok = subprocess.run(["bash", str(installer)], env=env, capture_output=True, text=True)
    assert proc_ok.returncode == 0, proc_ok.stderr
    stored = store_file.read_text(encoding="utf-8")
    assert wrapper_name in stored
    assert rel_id in stored


# ---------------------------------------------------------------------------
# 6. Workflows, pyproject.toml, .gitignore, xshg_calendar_overrides.yaml
# ---------------------------------------------------------------------------


def test_combo_workflows_staggered_cron_secrets_and_failure_alerts() -> None:
    wf_dir = REPO_ROOT / ".github" / "workflows"
    expected = [
        (
            "paper-combo-a-core-def.yml",
            "combo_a_core_def",
            "paper-state/combo-a-core-def",
        ),
        (
            "paper-combo-b-balanced-6.yml",
            "combo_b_balanced_6",
            "paper-state/combo-b-balanced-6",
        ),
        (
            "paper-combo-c-alpha-div.yml",
            "combo_c_alpha_div",
            "paper-state/combo-c-alpha-div",
        ),
    ]
    crons: list[str] = []
    for filename, combo_name, state_branch in expected:
        wf = wf_dir / filename
        raw = wf.read_text(encoding="utf-8")
        doc = yaml.safe_load(raw)
        # Note: YAML 1.1 parses bare `on:` as boolean True
        on_block = doc.get("on") or doc.get(True)
        assert isinstance(on_block, dict)
        assert "push" not in on_block
        sched = on_block["schedule"]
        assert len(sched) == 1
        crons.append(sched[0]["cron"])

        pin = on_block["workflow_dispatch"]["inputs"]["code_ref"]["default"]
        assert pin.startswith(wf.stem + "-r")
        assert pin in doc["name"]
        assert combo_name.replace("_", "-") in doc["name"]
        env = doc["env"]
        assert env["CODE_VERSION_TAG"] == pin
        assert env["COMBO_NAME"] == combo_name
        assert env["STATE_BRANCH"] == state_branch

        assert "secrets.ETF_ADMISSION_DINGTALK_SECRET" in raw
        assert "secrets.ETF_ADMISSION_TELEGRAM_CHAT_ID" in raw
        assert "if: failure()" in raw

    # All 3 schedules must be staggered on distinct minutes (avoid Thundering Herd)
    assert len(set(crons)) == 3
    minutes = [int(c.split()[0]) for c in crons]
    assert len(set(minutes)) == 3


def test_pyproject_caps_pandas_and_declares_optional_dependencies() -> None:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    pandas_specs = [d for d in deps if d.startswith("pandas")]
    assert len(pandas_specs) == 1
    assert ">=2.0" in pandas_specs[0]

    opt_deps = data["project"].get("optional-dependencies")
    assert isinstance(opt_deps, dict) and "dev" in opt_deps


def test_gitignore_excludes_secret_env_and_build_artifacts() -> None:
    lines = {
        line.strip()
        for line in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    for required in (".env", "cron.env", "*.log", "dist/", "build/"):
        assert required in lines


def test_xshg_calendar_overrides_valid_yaml_and_weekday_integrity() -> None:
    from etf_strategy_admission.data.trading_calendar import load_calendar_overrides

    path = REPO_ROOT / "config" / "xshg_calendar_overrides.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == "xshg_calendar_overrides/1.0"
    assert raw["exchange"] == "XSHG"

    holidays = raw["extra_holidays"]
    assert holidays == sorted(set(holidays))
    start = datetime.date.fromisoformat(raw["coverage_start"])
    end = datetime.date.fromisoformat(raw["coverage_end"])
    for item in holidays:
        d = datetime.date.fromisoformat(item)
        assert start <= d <= end
        assert d.weekday() < 5, f"{item} is not a weekday"

    loaded = load_calendar_overrides(path)
    assert loaded is not None
    assert len(loaded.extra_holidays) == len(holidays)
