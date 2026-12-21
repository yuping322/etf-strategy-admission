from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
import yaml

from etf_strategy_admission.automated_governance import build_data_technical_policy
from etf_strategy_admission.data.bundle import verify_bundle_manifest, write_bundle_manifest


def test_incremental_market_update_preserves_unchanged_known_at_before_parquet(
    tmp_path: Path, monkeypatch: object
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "scripts"))
    module = importlib.import_module("update_tencent_etf_bundle")

    old = pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-07-31"), pd.Timestamp("2026-08-03")],
            "security_code": ["510300.SH", "510300.SH"],
            "open": [4.1, 4.2],
            "close": [4.2, 4.3],
            "amount": [100.0, 110.0],
            "known_at": [
                pd.Timestamp("2026-07-31 20:30", tz="Asia/Shanghai"),
                pd.Timestamp("2026-08-03 20:30", tz="Asia/Shanghai"),
            ],
        }
    )
    new = pd.DataFrame(
        {
            "trade_date": [
                pd.Timestamp("2026-07-31"),
                pd.Timestamp("2026-08-03"),
                pd.Timestamp("2026-08-04"),
            ],
            "security_code": ["510300.SH", "510300.SH", "510300.SH"],
            "open": [4.1, 4.2, 4.3],
            "close": [4.2, 4.31, 4.4],
            "amount": [100.0, 110.0, 120.0],
            "known_at": ["2026-08-04T12:30:00+00:00"] * 3,
        }
    )

    merged = module._merge_market_rows_preserving_known_at(
        module._normalize_known_at(old),
        module._normalize_known_at(new),
    )
    output = tmp_path / "etf_market_daily.parquet"
    merged.to_parquet(output, index=False)
    round_trip = pd.read_parquet(output)

    assert str(round_trip["known_at"].dtype) == "datetime64[us, Asia/Shanghai]"
    assert round_trip["known_at"].dt.tz is not None
    known_at = round_trip.set_index("trade_date")["known_at"]
    assert known_at.loc[pd.Timestamp("2026-07-31")] == pd.Timestamp(
        "2026-07-31 20:30", tz="Asia/Shanghai"
    )
    assert known_at.loc[pd.Timestamp("2026-08-03")] == pd.Timestamp(
        "2026-08-04 20:30", tz="Asia/Shanghai"
    )
    assert known_at.loc[pd.Timestamp("2026-08-04")] == pd.Timestamp(
        "2026-08-04 20:30", tz="Asia/Shanghai"
    )


def test_legacy_market_without_known_at_uses_current_operational_capture(
    monkeypatch: object,
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "scripts"))
    module = importlib.import_module("update_tencent_etf_bundle")
    captured_at = pd.Timestamp("2026-08-29 10:00", tz="Asia/Shanghai")
    frame = pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-07-31")],
            "security_code": ["510300.SH"],
            "open": [4.1],
            "close": [4.2],
            "amount": [100.0],
        }
    )

    normalized = module._ensure_operational_known_at(frame, captured_at)

    assert normalized["known_at"].iloc[0] == captured_at


def _write_incremental_predecessor(root: Path) -> None:
    root.mkdir()
    pd.DataFrame(
        {
            "security_code": ["510300.SH"],
            "listing_date": ["2015-01-01"],
            "delisting_date": [None],
            "asset_type": ["etf"],
            "sleeve": ["broad_style"],
            "tracking_index_id": ["CSI300"],
            "clone_group_id": ["510300.SH"],
        }
    ).to_parquet(root / "instrument_master.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-09-02")],
            "security_code": ["510300.SH"],
            "open": [4.1],
            "close": [4.2],
            "amount": [100.0],
            "known_at": [pd.Timestamp("2026-09-02 20:30", tz="Asia/Shanghai")],
        }
    ).to_parquet(root / "etf_market_daily.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-09-02")],
            "security_code": ["510300.SH"],
            "nav": [4.15],
            "iopv": [float("nan")],
            "nav_source": ["fixture"],
        }
    ).to_parquet(root / "nav_iopv.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-09-02")],
            "benchmark_id": ["etf_composite_benchmark_v1"],
            "benchmark_return": [0.0],
        }
    ).to_parquet(root / "benchmark_returns.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-09-02")],
            "security_code": ["510300.SH"],
            "benchmark_id": ["000300.SH"],
            "benchmark_return": [0.0],
            "benchmark_source": ["fixture"],
            "tracking_index_id": ["CSI300"],
        }
    ).to_parquet(root / "tracking_benchmark_returns.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-09-02")],
            "security_code": ["000300.XSHG"],
            "high": [4000.0],
            "low": [3900.0],
            "close": [3950.0],
        }
    ).to_parquet(root / "index_market_daily.parquet", index=False)
    pd.DataFrame(
        {"trade_date": [pd.Timestamp("2026-09-02")], "regime_id": ["risk_on"]}
    ).to_parquet(root / "regime_daily.parquet", index=False)
    write_bundle_manifest(root, source_provider="fixture", source_version="1")


def _patch_incremental_sources(monkeypatch: Any, module: Any, *, core_ready: bool) -> None:
    monkeypatch.setattr(module, "SYMBOLS", {"510300.SH": ("sh510300", "broad", "CSI300")})
    monkeypatch.setattr(
        module,
        "TRACKING_INDEXES",
        {"510300.SH": ("sh000300", "000300.SH", "CSI300")},
    )
    monkeypatch.setattr(
        module,
        "sessions",
        lambda start, end: pd.DatetimeIndex([pd.Timestamp("2026-09-03")]),
    )

    def fake_daily(
        symbol: str,
        start: str,
        end: str,
        *,
        include_ohlc: bool = False,
        **kwargs: object,
    ) -> pd.DataFrame:
        del start, end, kwargs
        if include_ohlc:
            return pd.DataFrame(
                {
                    "trade_date": pd.to_datetime(["2026-09-02", "2026-09-03"]),
                    "open": [3900.0, 3950.0],
                    "close": [3950.0, 3980.0],
                    "high": [3970.0, 4000.0],
                    "low": [3890.0, 3940.0],
                    "volume": [1.0, 1.0],
                    "amount": [1.0, 1.0],
                }
            )
        assert symbol == "sh510300"
        dates = ["2026-09-02", "2026-09-03"] if core_ready else ["2026-09-02"]
        return pd.DataFrame(
            {
                "trade_date": pd.to_datetime(dates),
                "open": [4.1] * len(dates),
                "close": [4.2] * len(dates),
                "amount": [100.0] * len(dates),
            }
        )

    monkeypatch.setattr(module, "fetch_daily", fake_daily)
    monkeypatch.setattr(
        module,
        "fetch_nav",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("NAV not published")),
    )


def test_optional_nav_failure_publishes_core_ready_bundle_with_late_evidence(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "scripts"))
    module = importlib.import_module("update_tencent_etf_bundle")
    previous = tmp_path / "previous"
    _write_incremental_predecessor(previous)
    _patch_incremental_sources(monkeypatch, module, core_ready=True)
    pointer = tmp_path / "current.txt"

    destination = module.update_bundle(
        previous,
        tmp_path / "bundles",
        "2026-09-03",
        pointer,
    )

    receipt = verify_bundle_manifest(destination)
    manifest = yaml.safe_load((destination / "bundle_manifest.yaml").read_text())
    readiness = manifest["dataset_readiness"]
    assert receipt["status"] == "PASS"
    assert readiness["datasets"]["etf_market_daily"]["status"] == "READY"
    assert readiness["datasets"]["nav_iopv"]["status"] == "LATE"
    assert readiness["datasets"]["nav_iopv"]["missing_entities"] == ["510300.SH"]
    assert "NAV not published" in readiness["datasets"]["nav_iopv"]["fetch_errors"][
        "510300.SH"
    ]
    assert pointer.read_text().strip() == str(destination.resolve())
    policy = build_data_technical_policy(destination)
    assert policy["technical_status"] == "PASS"
    assert policy["dataset_readiness"]["datasets"]["nav_iopv"]["status"] == "LATE"


def test_missing_core_security_still_blocks_publication(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "scripts"))
    module = importlib.import_module("update_tencent_etf_bundle")
    previous = tmp_path / "previous"
    _write_incremental_predecessor(previous)
    _patch_incremental_sources(monkeypatch, module, core_ready=False)

    with pytest.raises(RuntimeError, match="510300.SH"):
        module.update_bundle(
            previous,
            tmp_path / "bundles",
            "2026-09-03",
            tmp_path / "current.txt",
        )

    assert not (tmp_path / "current.txt").exists()
    assert not (tmp_path / "bundles" / "bundle_date=2026-09-03").exists()


def test_nav_scope_and_intraday_range_revisions(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(__file__).parents[2]
    monkeypatch.syspath_prepend(str(root / "scripts"))
    fetch = importlib.import_module("fetch_tencent_etf_bundle")
    update = importlib.import_module("update_tencent_etf_bundle")
    monkeypatch.delenv("ETF_ADMISSION_NAV_UNIVERSE", raising=False)
    assert fetch.selected_nav_codes(None) is None
    monkeypatch.setenv("ETF_ADMISSION_NAV_UNIVERSE", "qdii_relative_value_10_pool")
    codes = fetch.selected_nav_codes(root / "config/universe_memberships.yaml")
    assert "513500.SH" in codes and "510300.SH" not in codes
    old = pd.DataFrame([dict(
        security_code="513500.SH", trade_date=pd.Timestamp("2026-12-17"),
        open=1., close=1., amount=100., high=1.1, low=.9, known_at="2026-12-17",
    )])
    revised = old.assign(high=1.2, known_at="2026-12-18")
    merged = update._merge_market_rows_preserving_known_at(old, revised)
    assert merged.iloc[0].high == 1.2
    assert merged.iloc[0].known_at == "2026-12-18"
