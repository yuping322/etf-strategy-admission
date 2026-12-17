"""Unit tests for C3 time semantics, data contracts, and core primitives."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from etf_strategy_admission.artifacts import prepare_run, sha256_json, write_json
from etf_strategy_admission.data.bundle import (
    DATASET_READINESS_POLICY,
    verify_bundle_manifest,
    write_bundle_manifest,
)
from etf_strategy_admission.data.catalog import load_dataset_specs
from etf_strategy_admission.data.contracts import (
    upgrade_instrument_master,
    validate_corporate_actions,
    validate_price_panel,
)
from etf_strategy_admission.data.export import export_bundle
from etf_strategy_admission.data.requirements import DataRequirements, load_data_requirements
from etf_strategy_admission.data.trading_calendar import (
    CalendarCoverageError,
    session_on_or_before,
    sessions,
)
from etf_strategy_admission.data.views import StrategyDataView
from etf_strategy_admission.primitives import (
    atomic_write_text,
    canonical_frame_sha256,
    ensure_relative_path,
    load_strict_json,
    normalize_shanghai_utc,
    parse_strict_bool,
    parse_strict_bool_series,
    require_finite_float,
)


def _sample_instruments() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "listing_date": "2015-01-01",
                "asset_type": "etf",
                "sleeve": "broad",
                "tracking_index_id": "CSI300",
                "clone_group_id": "CSI300",
            },
            {
                "security_code": "513100.SH",
                "listing_date": "2015-01-01",
                "asset_type": "etf",
                "sleeve": "cross_border",
                "tracking_index_id": "NDX",
                "clone_group_id": "NDX",
            },
        ]
    )


def _sample_prices() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "510300.SH",
                "open": 4.0,
                "high": 4.2,
                "low": 3.9,
                "close": 4.1,
                "amount": 1e8,
                "adj_factor": 1.0,
            }
        ]
    )


# ---------------------------------------------------------------------------
# 1. primitives.py
# ---------------------------------------------------------------------------


def test_normalize_shanghai_utc_scalar_and_mixed_series() -> None:
    naive_ts = normalize_shanghai_utc("2026-08-03 15:00:00")
    assert naive_ts == pd.Timestamp("2026-08-03T07:00:00Z")

    aware_ts = normalize_shanghai_utc("2026-08-03T07:00:00Z")
    assert aware_ts == pd.Timestamp("2026-08-03T07:00:00Z")

    mixed = pd.Series(
        [
            "2026-08-03 15:00:00",  # naive Asia/Shanghai -> 07:00Z
            "2026-08-03T15:00:00+08:00",  # explicit +08:00 -> 07:00Z
            "2026-08-03T07:00:00Z",  # UTC -> 07:00Z
            "2026-08-03T03:00:00-04:00",  # EDT -> 07:00Z
            None,
        ]
    )
    out = normalize_shanghai_utc(mixed)
    assert str(out.dtype) == "datetime64[ns, UTC]"
    assert out.iloc[0] == pd.Timestamp("2026-08-03T07:00:00Z")
    assert out.iloc[1] == pd.Timestamp("2026-08-03T07:00:00Z")
    assert out.iloc[2] == pd.Timestamp("2026-08-03T07:00:00Z")
    assert out.iloc[3] == pd.Timestamp("2026-08-03T07:00:00Z")
    assert pd.isna(out.iloc[4])

    with pytest.raises(ValueError, match="invalid timestamp"):
        normalize_shanghai_utc("not-a-timestamp")
    assert pd.isna(normalize_shanghai_utc("not-a-timestamp", errors="coerce"))


def test_parse_strict_bool_and_series() -> None:
    for truthy in (True, np.bool_(True), 1, 1.0, "true", "TRUE", "1", "yes", "y", "on"):
        assert parse_strict_bool(truthy) is True
    for falsy in (False, np.bool_(False), 0, 0.0, "false", "FALSE", "0", "no", "n", "off"):
        assert parse_strict_bool(falsy) is False
    for invalid in (None, float("nan"), float("inf"), "", "maybe", 2, -1):
        with pytest.raises(ValueError, match="invalid boolean"):
            parse_strict_bool(invalid, field_name="flag")

    series = pd.Series(["false", "0", np.nan, None, "true", 1, False])
    parsed = parse_strict_bool_series(series, default=False)
    assert parsed.tolist() == [False, False, False, False, True, True, False]
    assert parsed.dtype == bool


def test_require_finite_float_and_strict_json_and_atomic_write(tmp_path: Path) -> None:
    assert require_finite_float("3.14") == pytest.approx(3.14)
    assert require_finite_float(0) == 0.0
    for bad in (float("nan"), float("inf"), float("-inf"), True, False, None, "abc"):
        with pytest.raises(ValueError, match="finite float"):
            require_finite_float(bad, field_name="price")

    target = tmp_path / "nested" / "data.json"
    atomic_write_text(target, '{"ok": 1.5}')
    assert load_strict_json(target) == {"ok": 1.5}
    assert list(target.parent.iterdir()) == [target]

    bad_json = tmp_path / "bad.json"
    bad_json.write_text('{"x": NaN}', encoding="utf-8")
    with pytest.raises(ValueError, match="non-standard JSON constant"):
        load_strict_json(bad_json)

    inf_json = tmp_path / "inf.json"
    inf_json.write_text('{"x": Infinity}', encoding="utf-8")
    with pytest.raises(ValueError, match="non-standard JSON constant"):
        load_strict_json(inf_json)


def test_ensure_relative_path_blocks_traversal(tmp_path: Path) -> None:
    base = tmp_path / "base"
    base.mkdir()
    inside = ensure_relative_path(base, "sub/file.parquet")
    assert inside == (base / "sub" / "file.parquet").resolve()

    with pytest.raises(ValueError, match="escapes base directory"):
        ensure_relative_path(base, "../outside.parquet")

    with pytest.raises(ValueError, match="escapes base directory"):
        ensure_relative_path(base, "/etc/passwd")

    outside_file = tmp_path / "secret.txt"
    outside_file.write_text("secret", encoding="utf-8")
    link = base / "link.txt"
    link.symlink_to(outside_file)
    with pytest.raises(ValueError, match="escapes base directory"):
        ensure_relative_path(base, "link.txt")


def test_canonical_frame_sha256_schema_dtype_and_precision() -> None:
    df_a = pd.DataFrame(
        {
            "b": [2, 1],
            "a": pd.Series(
                [pd.Timestamp("2026-08-04"), pd.Timestamp("2026-08-03")], dtype="datetime64[ns]"
            ),
        }
    )
    df_b = pd.DataFrame(
        {
            "a": pd.Series(
                [pd.Timestamp("2026-08-03"), pd.Timestamp("2026-08-04")], dtype="datetime64[us]"
            ),
            "b": [1, 2],
        }
    )
    assert canonical_frame_sha256(df_a) == canonical_frame_sha256(df_b)

    # Dtype difference must change digest
    df_float = df_b.assign(b=df_b["b"].astype(float))
    assert canonical_frame_sha256(df_b) != canonical_frame_sha256(df_float)

    # Empty frames with different schemas must produce distinct digests
    empty1 = pd.DataFrame({"x": pd.Series(dtype="int64")})
    empty2 = pd.DataFrame({"y": pd.Series(dtype="int64")})
    assert canonical_frame_sha256(empty1) != canonical_frame_sha256(empty2)


# ---------------------------------------------------------------------------
# 2. artifacts.py
# ---------------------------------------------------------------------------


def test_artifacts_reject_nan_and_path_traversal(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        sha256_json({"val": float("nan")})
    with pytest.raises(ValueError):
        sha256_json({"val": float("inf")})
    with pytest.raises(ValueError):
        write_json(tmp_path / "out.json", {"val": float("nan")})
    assert not (tmp_path / "out.json").exists()

    write_json(tmp_path / "ok.json", {"val": 1.0})
    assert load_strict_json(tmp_path / "ok.json") == {"val": 1.0}

    for bad_run_id in ("../escape", "..", ".", "a/b", "a\\b", "", "   "):
        with pytest.raises(ValueError, match="invalid run_id"):
            prepare_run(tmp_path, bad_run_id)


# ---------------------------------------------------------------------------
# 3. trading_calendar.py
# ---------------------------------------------------------------------------


def test_trading_calendar_does_not_resurrect_historical_holidays(tmp_path: Path) -> None:
    override_file = tmp_path / "overlapping_overrides.yaml"
    override_file.write_text(
        yaml.safe_dump(
            {
                "schema_version": "xshg_calendar_overrides/1.0",
                "exchange": "XSHG",
                "coverage_start": "2026-01-01",
                "coverage_end": "2027-12-31",
                "source_evidence": "TEST_OVERLAP",
                "extra_holidays": ["2027-01-01"],
                "extra_sessions": [],
            }
        ),
        encoding="utf-8",
    )
    # 2026-01-01 (New Year) and 2026-10-01 (National Day) are statutory XSHG holidays
    # within exchange_calendars base coverage; overlapping overrides must NOT resurrect them.
    s_2026 = sessions("2026-01-01", "2026-10-10", overrides_path=override_file)
    assert pd.Timestamp("2026-01-01") not in s_2026
    assert pd.Timestamp("2026-10-01") not in s_2026
    assert pd.Timestamp("2026-01-05") in s_2026

    # 2027 extrapolation strictly after base_last still works and respects extra_holidays
    s_2027 = sessions("2027-01-01", "2027-01-08", overrides_path=override_file)
    assert pd.Timestamp("2027-01-01") not in s_2027
    assert pd.Timestamp("2027-01-04") in s_2027


def test_session_on_or_before_raises_out_of_coverage() -> None:
    assert session_on_or_before(pd.Timestamp("2026-08-03")) == pd.Timestamp("2026-08-03")
    # Weekend rolls back to Friday
    assert session_on_or_before(pd.Timestamp("2026-08-02")) == pd.Timestamp("2026-07-31")

    with pytest.raises(CalendarCoverageError, match="outside calendar coverage"):
        session_on_or_before(pd.Timestamp("2028-01-05"))

    with pytest.raises(CalendarCoverageError, match="outside calendar coverage"):
        session_on_or_before(pd.Timestamp("1980-01-01"))


# ---------------------------------------------------------------------------
# 4. views.py
# ---------------------------------------------------------------------------


def test_views_mixed_tz_known_at_and_nat_pit_guards() -> None:
    instruments = _sample_instruments()
    prices = pd.DataFrame(
        [
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.1,
                "amount": 1e8,
                "known_at": "2026-08-03 15:30:00",  # naive Shanghai -> 07:30Z
            },
            {
                "trade_date": pd.Timestamp("2026-08-03"),
                "security_code": "513100.SH",
                "open": 1.0,
                "close": 1.1,
                "amount": 1e7,
                "known_at": "2026-08-03T07:45:00Z",  # UTC -> 15:45+08:00
            },
        ]
    )
    # Cutoff 16:00+08:00 (08:00Z) should PASS (previously utc=True made naive 15:30 -> 15:30Z >
    # 08:00Z!)
    view = StrategyDataView(
        _price_frame=prices,
        _instrument_frame=instruments,
        as_of=pd.Timestamp("2026-08-03"),
        known_cutoff=pd.Timestamp("2026-08-03T16:00:00+08:00"),
    )
    assert len(view.prices()) == 2

    # Naive Shanghai 16:30:00 is AFTER 16:00+08:00 cutoff -> must raise
    future_mixed = prices.copy()
    future_mixed.loc[0, "known_at"] = "2026-08-03 16:30:00"
    with pytest.raises(ValueError, match="future known_at"):
        StrategyDataView(
            _price_frame=future_mixed,
            _instrument_frame=instruments,
            as_of=pd.Timestamp("2026-08-03"),
            known_cutoff=pd.Timestamp("2026-08-03T16:00:00+08:00"),
        )

    # NaT known_at must be rejected
    nat_known = prices.copy()
    nat_known.loc[0, "known_at"] = pd.NaT
    with pytest.raises(ValueError, match="invalid/NaT known_at"):
        StrategyDataView(
            _price_frame=nat_known,
            _instrument_frame=instruments,
            as_of=pd.Timestamp("2026-08-03"),
            known_cutoff=pd.Timestamp("2026-08-03T16:00:00+08:00"),
        )

    # NaT ex_date must be rejected
    bad_ca = pd.DataFrame(
        [{"security_code": "510300.SH", "ex_date": pd.NaT, "action_type": "cash_dividend"}]
    )
    with pytest.raises(ValueError, match="invalid/NaT ex_date"):
        StrategyDataView(
            _price_frame=_sample_prices(),
            _instrument_frame=instruments,
            as_of=pd.Timestamp("2026-08-03"),
            known_cutoff=pd.Timestamp("2026-08-03T16:00:00+08:00"),
            _dataset_frames={"corporate_actions": bad_ca},
        )

    # NaT effective_from must be rejected (no PIT bypass)
    nat_eff = instruments.copy()
    nat_eff["effective_from"] = [pd.Timestamp("2020-01-01"), pd.NaT]
    with pytest.raises(ValueError, match="invalid/NaT effective_from"):
        StrategyDataView(
            _price_frame=_sample_prices(),
            _instrument_frame=nat_eff,
            as_of=pd.Timestamp("2026-08-03"),
            known_cutoff=pd.Timestamp("2026-08-03T16:00:00+08:00"),
        )


# ---------------------------------------------------------------------------
# 5. contracts.py
# ---------------------------------------------------------------------------


def test_upgrade_instrument_master_rowwise_cross_border() -> None:
    frame = _sample_instruments()
    frame["cross_border"] = ["false", "true"]
    upgraded = upgrade_instrument_master(frame)
    by_code = upgraded.set_index("security_code")
    assert by_code.loc["510300.SH", "product_type"] == "domestic_equity"
    assert bool(by_code.loc["510300.SH", "cross_border"]) is False
    assert by_code.loc["513100.SH", "product_type"] == "cross_border"
    assert bool(by_code.loc["513100.SH", "cross_border"]) is True


def test_validate_price_panel_normalized_dups_finite_and_ohlc() -> None:
    # Duplicate after trade_date normalization
    dup = pd.DataFrame(
        [
            {
                "trade_date": "2026-08-03",
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.1,
                "amount": 100.0,
            },
            {
                "trade_date": "2026-08-03 15:00:00",
                "security_code": "510300.SH",
                "open": 4.0,
                "close": 4.1,
                "amount": 100.0,
            },
        ]
    )
    with pytest.raises(ValueError, match="duplicate date/security"):
        validate_price_panel(dup)

    # Zero, negative, +inf, -inf prices rejected
    for bad_close in (0.0, -1.0, float("inf"), float("-inf")):
        bad = _sample_prices()
        bad.loc[0, "close"] = bad_close
        with pytest.raises(ValueError, match="invalid close"):
            validate_price_panel(bad)

    # OHLC out of bounds rejected
    bad_high = _sample_prices()
    bad_high.loc[0, "high"] = 3.95  # below open (4.0) and close (4.1)
    with pytest.raises(ValueError, match="out-of-bounds OHLC"):
        validate_price_panel(bad_high)

    bad_low = _sample_prices()
    bad_low.loc[0, "low"] = 4.05  # above open (4.0)
    with pytest.raises(ValueError, match="out-of-bounds OHLC"):
        validate_price_panel(bad_low)


def test_validate_corporate_actions_strict_required_and_finite_positive() -> None:
    # Missing cash_per_share for cash_dividend
    with pytest.raises(ValueError, match="missing required column: cash_per_share"):
        validate_corporate_actions(
            pd.DataFrame(
                [
                    {
                        "security_code": "510300.SH",
                        "ex_date": "2026-08-03",
                        "action_type": "cash_dividend",
                    }
                ]
            )
        )

    # NaN / inf / zero cash_per_share rejected
    for bad_val in (float("nan"), float("inf"), 0.0, -0.1):
        with pytest.raises(ValueError, match="cash_per_share must be finite and positive"):
            validate_corporate_actions(
                pd.DataFrame(
                    [
                        {
                            "security_code": "510300.SH",
                            "ex_date": "2026-08-03",
                            "action_type": "cash_dividend",
                            "cash_per_share": bad_val,
                        }
                    ]
                )
            )

    # Missing or non-finite/non-positive split_ratio rejected
    with pytest.raises(ValueError, match="missing required column: split_ratio"):
        validate_corporate_actions(
            pd.DataFrame(
                [{"security_code": "510300.SH", "ex_date": "2026-08-03", "action_type": "split"}]
            )
        )
    for bad_ratio in (float("nan"), float("inf"), 0.0, -2.0):
        with pytest.raises(ValueError, match="split_ratio must be finite and positive"):
            validate_corporate_actions(
                pd.DataFrame(
                    [
                        {
                            "security_code": "510300.SH",
                            "ex_date": "2026-08-03",
                            "action_type": "split",
                            "split_ratio": bad_ratio,
                        }
                    ]
                )
            )


# ---------------------------------------------------------------------------
# 6. bundle.py, export.py, requirements.py, catalog.py
# ---------------------------------------------------------------------------


def test_bundle_default_price_basis_blocks_corporate_actions_and_guards_paths(
    tmp_path: Path,
) -> None:
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    _sample_instruments().to_parquet(bundle_dir / "instrument_master.parquet", index=False)
    _sample_prices().to_parquet(bundle_dir / "etf_market_daily.parquet", index=False)
    pd.DataFrame(
        [
            {
                "security_code": "510300.SH",
                "ex_date": pd.Timestamp("2026-08-03"),
                "action_type": "cash_dividend",
                "cash_per_share": 0.05,
                "split_ratio": 1.0,
            }
        ]
    ).to_parquet(bundle_dir / "corporate_actions.parquet", index=False)

    # Omitted price_basis must default fail-closed to qfq_legacy and block corporate_actions
    manifest_path = write_bundle_manifest(bundle_dir)
    receipt = verify_bundle_manifest(bundle_dir, manifest_path)
    assert receipt["status"] == "BLOCK"
    assert "qfq_legacy_conflicts_with_corporate_actions" in receipt["issues"]

    # Missing logical_name in tables must NOT fold into "None"
    raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    raw["tables"].append({"relative_path": "etf_market_daily.parquet", "row_count": 1})
    bad_manifest = tmp_path / "bad_manifest.yaml"
    bad_manifest.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    bad_receipt = verify_bundle_manifest(bundle_dir, bad_manifest)
    assert bad_receipt["status"] == "BLOCK"
    assert any("manifest_table_missing_logical_name" in issue for issue in bad_receipt["issues"])
    assert all(item["logical_name"] != "None" for item in bad_receipt["checked"])

    # Path traversal in dataset_readiness relative_path must abort immediately
    outside = tmp_path / "outside.parquet"
    _sample_prices().to_parquet(outside, index=False)
    traversal_manifest = tmp_path / "traversal_manifest.yaml"
    raw_trav = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    for entry in raw_trav["tables"]:
        if entry.get("logical_name") == "etf_market_daily":
            entry["relative_path"] = "../outside.parquet"
    raw_trav["dataset_readiness"] = {
        "policy_version": DATASET_READINESS_POLICY,
        "target_session": "2026-08-03",
        "captured_at": "2026-08-03T20:30:00+08:00",
        "datasets": {
            "etf_market_daily": {
                "role": "core_forward",
                "entity_key": "security_code",
                "expected_entities": ["510300.SH", "513100.SH"],
                "latest_date_by_entity": {"510300.SH": "2026-08-03", "513100.SH": None},
                "missing_entities": ["513100.SH"],
                "fetch_errors": {},
                "status": "LATE",
            },
            "nav_iopv": {
                "role": "optional_review",
                "entity_key": "security_code",
                "expected_entities": ["510300.SH", "513100.SH"],
                "latest_date_by_entity": {"510300.SH": None, "513100.SH": None},
                "missing_entities": ["510300.SH", "513100.SH"],
                "fetch_errors": {},
                "status": "LATE",
            },
        },
    }
    traversal_manifest.write_text(yaml.safe_dump(raw_trav, sort_keys=False), encoding="utf-8")
    trav_receipt = verify_bundle_manifest(bundle_dir, traversal_manifest)
    assert trav_receipt["status"] == "BLOCK"
    assert "dataset_readiness_path_traversal:etf_market_daily" in trav_receipt["issues"]


def test_export_bundle_preserves_benchmark_id_corporate_actions_and_governance(
    tmp_path: Path,
) -> None:
    class MockProvider:
        def instrument_master(self) -> pd.DataFrame:
            return _sample_instruments()

        def prices(self, start: str, end: str) -> pd.DataFrame:
            return _sample_prices()

        def dataset(self, name: str, _start: str, _end: str) -> pd.DataFrame:
            assert name == "corporate_actions"
            return pd.DataFrame(
                [
                    {
                        "security_code": "510300.SH",
                        "ex_date": pd.Timestamp("2026-08-03"),
                        "action_type": "cash_dividend",
                        "cash_per_share": 0.05,
                        "split_ratio": 1.0,
                    }
                ]
            )

        def benchmark_returns(self, benchmark_id: str, _start: str, _end: str) -> pd.DataFrame:
            return pd.DataFrame(
                [{"trade_date": pd.Timestamp("2026-08-03"), "benchmark_return": 0.01}]
            )

        def snapshot(self) -> dict[str, object]:
            return {"provider_id": "mock_provider"}

    dest = tmp_path / "exported_bundle"
    manifest_path = export_bundle(
        MockProvider(),
        dest,
        start="2026-08-01",
        end="2026-08-10",
        datasets=["corporate_actions"],
        benchmark_id="CSI300_TR",
        source_version="v2.1",
        price_basis="raw_with_adj_factor",
        adjustment_policy="raw_with_adj_factor/v1",
        known_at_policy="operational_capture/v1",
        pit_policy="strict_pit/v1",
        exporter_release="rel-2026.12",
    )
    assert (dest / "corporate_actions.parquet").exists()
    bench = pd.read_parquet(dest / "benchmark_returns.parquet")
    assert "benchmark_id" in bench.columns
    assert bench["benchmark_id"].iloc[0] == "CSI300_TR"

    raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert raw["benchmark_id"] == "CSI300_TR"
    assert raw["price_basis"] == "raw_with_adj_factor"
    assert raw["adjustment_policy"] == "raw_with_adj_factor/v1"
    assert raw["known_at_policy"] == "operational_capture/v1"
    assert raw["pit_policy"] == "strict_pit/v1"
    assert raw["exporter_release"] == "rel-2026.12"
    assert verify_bundle_manifest(dest, manifest_path)["status"] == "PASS"


def test_requirements_and_catalog_strict_booleans(tmp_path: Path) -> None:
    req_file = tmp_path / "requirements.yaml"
    req_file.write_text(
        yaml.safe_dump(
            {
                "schema_version": "strategy_data_requirements/1.0",
                "strategy_id": "demo",
                "strategy_version": "1.0.0",
                "datasets": [
                    {
                        "logical_name": "etf_nav_iopv",
                        "required": "false",
                        "fields": ["nav"],
                        "known_at_policy": "t_close",
                    }
                ],
                "pit": {
                    "allow_future_rows": "false",
                    "require_effective_interval": "0",
                },
            }
        ),
        encoding="utf-8",
    )
    req = load_data_requirements(req_file, strategy_id="demo", strategy_version="1.0.0")
    # "false" / "0" must NOT be treated as True
    assert req.validate(frames={}) == []

    # Direct DataRequirements.validate with string "false" must also parse strictly
    direct = DataRequirements(
        strategy_id="demo",
        strategy_version="1.0.0",
        raw={
            "datasets": [{"logical_name": "missing_ds", "required": "0", "fields": ["x"]}],
            "pit": {"require_effective_interval": "false"},
        },
        sha256="abc",
    )
    assert direct.validate(frames={}) == []

    # Invalid boolean string in allow_future_rows must raise ValueError
    bad_req = tmp_path / "bad_requirements.yaml"
    bad_req.write_text(
        yaml.safe_dump(
            {
                "schema_version": "strategy_data_requirements/1.0",
                "strategy_id": "demo",
                "strategy_version": "1.0.0",
                "datasets": [],
                "pit": {"allow_future_rows": "maybe"},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="invalid boolean"):
        load_data_requirements(bad_req, strategy_id="demo", strategy_version="1.0.0")

    # Catalog optional="false" parses as False
    cat_file = tmp_path / "catalog.yaml"
    cat_file.write_text(
        yaml.safe_dump(
            {
                "schema_version": "etf_data_catalog/1.0",
                "datasets": [
                    {
                        "logical_name": "etf_market_daily",
                        "schema_version": "etf_market_daily/1.0",
                        "known_at_rule": "t_close",
                        "optional": "false",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    specs = load_dataset_specs(cat_file)
    assert specs[0].optional is False
