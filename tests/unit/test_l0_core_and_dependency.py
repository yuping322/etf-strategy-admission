"""Unit tests for Track 2 M2 L0 shared core infrastructure and F-05 dependency lock fix."""

from __future__ import annotations

import hashlib
import warnings
import zipfile
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from etf_strategy_admission import primitives
from etf_strategy_admission.core import (
    SHANGHAI_TZ,
    TRADING_DAYS_PER_YEAR,
    annualized_volatility,
    atomic_write_csv,
    atomic_write_json,
    atomic_write_parquet,
    atomic_write_text,
    ensure_relative_path,
    load_strict_json,
    max_drawdown,
    normalize_shanghai_utc,
    normalize_trade_date,
    parse_strict_bool,
    parse_strict_bool_series,
    read_json,
    read_table,
    require_finite_float,
    sha256_bytes,
    sha256_dataframe,
    sha256_file,
    shanghai_now_iso,
    sharpe_ratio,
    should_rebalance_on_date,
)
from etf_strategy_admission.dependency.lock import (
    load_lock,
    verify_installed_release,
    write_analysis_v2_wheel_lock,
)
from etf_strategy_admission.dependency.lock import (
    write_wheel_lock as write_legacy_analysis_v2_wheel_lock,
)
from etf_strategy_admission.dependency.wheel_lock import (
    verify_wheel_lock,
    write_strategy_wheels_lock,
)
from etf_strategy_admission.dependency.wheel_lock import (
    write_wheel_lock as write_legacy_strategy_wheels_lock,
)


def _make_minimal_wheel(
    path: Path,
    *,
    dist_name: str,
    version: str,
    strategy_id: str | None = None,
) -> Path:
    dist_info = f"{dist_name.replace('-', '_')}-{version}.dist-info"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n",
        )
        if strategy_id is not None:
            zf.writestr(f"{dist_name}/strategy.yaml", f"strategy_id: {strategy_id}\n")
    return path


def test_core_hashing_bytes_file_and_dataframe(tmp_path: Path) -> None:
    payload = b"etf-strategy-admission-l0"
    expected = hashlib.sha256(payload).hexdigest()
    assert sha256_bytes(payload) == expected

    file_path = tmp_path / "sample.bin"
    file_path.write_bytes(payload)
    assert sha256_file(file_path, chunk_size=4) == expected
    with pytest.raises(ValueError, match="chunk_size"):
        sha256_file(file_path, chunk_size=0)

    df_a = pd.DataFrame(
        {
            "b": [2, 1],
            "a": [
                pd.Timestamp("2026-01-02 08:00:00+08:00"),
                pd.Timestamp("2026-01-01 08:00:00+08:00"),
            ],
        }
    )
    df_b = pd.DataFrame(
        {
            "a": [pd.Timestamp("2026-01-01 00:00:00Z"), pd.Timestamp("2026-01-02 00:00:00Z")],
            "b": [1, 2],
        }
    )
    assert sha256_dataframe(df_a) == sha256_dataframe(df_b)
    assert primitives.canonical_frame_sha256 is sha256_dataframe


def test_core_io_atomic_writers_and_readers(tmp_path: Path) -> None:
    txt_path = tmp_path / "sub" / "hello.txt"
    atomic_write_text(txt_path, "hello")
    assert txt_path.read_text(encoding="utf-8") == "hello"

    json_path = tmp_path / "sub" / "data.json"
    atomic_write_json(json_path, {"b": 1, "a": 2})
    assert read_json(json_path) == {"a": 2, "b": 1}
    assert load_strict_json(json_path) == {"a": 2, "b": 1}

    with pytest.raises(ValueError):
        atomic_write_json(tmp_path / "nan.json", {"x": float("nan")})

    bad_json = tmp_path / "bad.json"
    bad_json.write_text('{"x": NaN}', encoding="utf-8")
    with pytest.raises(ValueError, match="non-standard JSON"):
        read_json(bad_json, strict=True)
    assert np.isnan(read_json(bad_json, strict=False)["x"])

    frame = pd.DataFrame({"code": ["510300", "510500"], "weight": [0.6, 0.4]})
    pq_path = tmp_path / "weights.parquet"
    csv_path = tmp_path / "weights.csv"
    tsv_path = tmp_path / "weights.tsv"
    atomic_write_parquet(pq_path, frame)
    atomic_write_csv(csv_path, frame)
    atomic_write_csv(tsv_path, frame, sep="\t")
    pd.testing.assert_frame_equal(read_table(pq_path), frame)
    pd.testing.assert_frame_equal(read_table(csv_path, dtype={"code": str}), frame)
    pd.testing.assert_frame_equal(read_table(tsv_path, dtype={"code": str}), frame)

    with pytest.raises(ValueError, match="unsupported table format"):
        read_table(tmp_path / "weights.xml")

    assert not list(tmp_path.rglob("*.tmp"))

    assert ensure_relative_path(tmp_path, "sub/data.json") == json_path.resolve()
    with pytest.raises(ValueError, match="escapes base directory"):
        ensure_relative_path(tmp_path, "../escape.json")


def test_core_parsing_and_time() -> None:
    assert SHANGHAI_TZ == "Asia/Shanghai"
    now_iso = shanghai_now_iso()
    parsed = datetime.fromisoformat(now_iso)
    assert parsed.utcoffset() is not None
    assert parsed.utcoffset().total_seconds() == 8 * 3600

    ts_utc = normalize_shanghai_utc("2026-06-01 09:30:00")
    assert ts_utc == pd.Timestamp("2026-06-01 01:30:00+00:00")

    assert parse_strict_bool(True) is True
    assert parse_strict_bool(False) is False
    assert parse_strict_bool(1) is True
    assert parse_strict_bool(0) is False
    assert parse_strict_bool(1.0) is True
    assert parse_strict_bool(0.0) is False
    assert parse_strict_bool(-0.0) is False
    assert parse_strict_bool("yes") is True
    assert parse_strict_bool("off") is False
    for bad in (1e-15, 0.5, 2.0, float("nan"), float("inf"), "maybe", None):
        with pytest.raises(ValueError):
            parse_strict_bool(bad)

    bool_series = parse_strict_bool_series(pd.Series(["true", None, "0", np.nan]), default=True)
    assert bool_series.tolist() == [True, True, False, True]
    assert require_finite_float("3.5") == 3.5
    with pytest.raises(ValueError):
        require_finite_float(True)

    # UTC 2026-01-01 18:00 is 2026-01-02 02:00 in Asia/Shanghai.
    s = pd.Series(["2026-01-01T18:00:00Z", "invalid"])
    norm = normalize_trade_date(s)
    assert norm.iloc[0] == pd.Timestamp("2026-01-02")
    assert pd.isna(norm.iloc[1])
    assert normalize_trade_date("2026-01-01T18:00:00Z") == pd.Timestamp("2026-01-02")


def test_core_metrics() -> None:
    assert TRADING_DAYS_PER_YEAR == 252
    rets = pd.Series([0.01, -0.005, 0.02, 0.005, -0.01])
    expected_vol = float(rets.std(ddof=1) * np.sqrt(252))
    assert annualized_volatility(rets) == pytest.approx(expected_vol)
    assert annualized_volatility(rets, trading_days_per_year=52) == pytest.approx(
        float(rets.std(ddof=1) * np.sqrt(52))
    )
    expected_sharpe = float((rets.mean() / rets.std(ddof=1)) * np.sqrt(252))
    assert sharpe_ratio(rets) == pytest.approx(expected_sharpe)
    assert sharpe_ratio(pd.Series([0.0, 0.0, 0.0])) == 0.0

    assert max_drawdown(pd.Series(dtype=float)) == 0.0
    assert max_drawdown(pd.Series([1.1, 0.0])) == -1.0
    assert max_drawdown(pd.Series([1.2, 0.9, 1.0])) == pytest.approx(0.9 / 1.2 - 1.0)

    with pytest.raises(ValueError, match="trading_days_per_year"):
        annualized_volatility(rets, trading_days_per_year=0)


def test_core_rebalance_calendar() -> None:
    cal = pd.bdate_range("2026-01-05", "2026-01-16")
    assert should_rebalance_on_date({"type": "daily"}, "2026-01-06", "2026-01-05", calendar=cal)
    assert not should_rebalance_on_date(
        {"type": "daily", "hold_days": 3}, "2026-01-07", "2026-01-05", calendar=cal
    )
    assert should_rebalance_on_date(
        {"type": "daily", "hold_days": 3}, "2026-01-08", "2026-01-05", calendar=cal
    )

    # 2026-01-05 is Monday (weekday=1), 2026-01-07 is Wednesday (weekday=3).
    assert should_rebalance_on_date({"type": "weekly", "weekday": 1}, "2026-01-05", None)
    assert not should_rebalance_on_date({"type": "weekly", "weekday": 1}, "2026-01-07", None)
    assert not should_rebalance_on_date({"type": "weekly"}, "2026-01-07", "2026-01-05")
    assert should_rebalance_on_date({"type": "weekly"}, "2026-01-12", "2026-01-05")

    assert should_rebalance_on_date({"type": "monthly"}, "2026-01-05", None)
    assert not should_rebalance_on_date({"type": "monthly"}, "2026-01-20", "2026-01-05")
    assert should_rebalance_on_date({"type": "monthly"}, "2026-02-02", "2026-01-20")

    with pytest.raises(ValueError, match="hold_days"):
        should_rebalance_on_date({"type": "daily", "hold_days": 0}, "2026-01-06", "2026-01-05")
    with pytest.raises(ValueError, match="unsupported strategy rebalance cadence"):
        should_rebalance_on_date({"type": "quarterly"}, "2026-01-06", "2026-01-05")


def test_primitives_backward_compat_reexports() -> None:
    assert primitives.SHANGHAI_TZ == SHANGHAI_TZ
    assert primitives.atomic_write_text is atomic_write_text
    assert primitives.ensure_relative_path is ensure_relative_path
    assert primitives.load_strict_json is load_strict_json
    assert primitives.normalize_shanghai_utc is normalize_shanghai_utc
    assert primitives.parse_strict_bool is parse_strict_bool
    assert primitives.parse_strict_bool_series is parse_strict_bool_series
    assert primitives.require_finite_float is require_finite_float


def test_dependency_wheel_lock_f05_unambiguous_and_deprecated_aliases(tmp_path: Path) -> None:
    wheel_dir = tmp_path / "wheels"
    wheel_dir.mkdir()
    analysis_whl = _make_minimal_wheel(
        tmp_path / "analysis_v2-1.0.0-py3-none-any.whl",
        dist_name="analysis_v2",
        version="1.0.0",
    )
    _make_minimal_wheel(
        wheel_dir / "etf_demo-0.2.0-py3-none-any.whl",
        dist_name="etf_demo",
        version="0.2.0",
        strategy_id="etf_demo",
    )

    out_new = tmp_path / "analysis_v2.lock.yaml"
    out_legacy = tmp_path / "analysis_v2_legacy.lock.yaml"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        write_analysis_v2_wheel_lock(analysis_whl, out_new, source_commit="deadbeef")
    assert not any(issubclass(w.category, DeprecationWarning) for w in caught)

    with pytest.warns(DeprecationWarning, match="write_analysis_v2_wheel_lock"):
        write_legacy_analysis_v2_wheel_lock(analysis_whl, out_legacy, source_commit="deadbeef")
    assert yaml.safe_load(out_new.read_text(encoding="utf-8")) == yaml.safe_load(
        out_legacy.read_text(encoding="utf-8")
    )
    lock = load_lock(out_new)
    receipt = verify_installed_release(lock, artifact_path=analysis_whl, require_locked=True)
    assert "artifact_hash_mismatch" not in receipt["issues"]

    strat_new = tmp_path / "strategy_wheels.lock.yaml"
    strat_legacy = tmp_path / "strategy_wheels_legacy.lock.yaml"
    with warnings.catch_warnings(record=True) as caught_strat:
        warnings.simplefilter("always")
        write_strategy_wheels_lock(wheel_dir, strat_new)
    assert not any(issubclass(w.category, DeprecationWarning) for w in caught_strat)

    with pytest.warns(DeprecationWarning, match="write_strategy_wheels_lock"):
        write_legacy_strategy_wheels_lock(wheel_dir, strat_legacy)
    assert strat_new.read_text(encoding="utf-8") == strat_legacy.read_text(encoding="utf-8")
    assert verify_wheel_lock(strat_new, wheel_dir)["status"] == "PASS"
