"""Unit tests for C5 data fetchers, failover, incremental updates, PIT, jk2bt, and bridge fixes."""

from __future__ import annotations

import importlib
import importlib.util
import io
import json
import sys
import types
from pathlib import Path

import pandas as pd
import pytest

from etf_strategy_admission.data.bundle import write_bundle_manifest
from etf_strategy_admission.data.fetchers.base import (
    load_instrument_catalog,
    parse_strict_bool,
    validate_price_continuity,
)
from etf_strategy_admission.data.fetchers.failover import (
    FailoverMarketDataFetcher,
    TencentFqklineFetcher,
    fetch_dual_basis_daily,
    parse_eastmoney_corporate_actions_html,
    resolve_corporate_actions_per_symbol,
)
from etf_strategy_admission.integrations import analysis_v2_bridge

SCRIPTS_DIR = Path(__file__).parents[2] / "scripts"


def _load_script(name: str):
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"c5_test_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# 1. Phase 0 P0: Intraday guard & known_at timezone localization
# ---------------------------------------------------------------------------


def _make_predecessor_bundle(root: Path, trade_date: str = "2026-12-15") -> None:
    root.mkdir(parents=True, exist_ok=True)
    ts = pd.Timestamp(trade_date)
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
            "trade_date": [ts],
            "security_code": ["510300.SH"],
            "open": [4.1],
            "close": [4.2],
            "amount": [100.0],
            "known_at": [pd.Timestamp(f"{trade_date} 20:30", tz="Asia/Shanghai")],
        }
    ).to_parquet(root / "etf_market_daily.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": [ts],
            "security_code": ["510300.SH"],
            "nav": [4.15],
            "iopv": [float("nan")],
            "nav_source": ["fixture"],
        }
    ).to_parquet(root / "nav_iopv.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": [ts],
            "benchmark_id": ["etf_composite_benchmark_v1"],
            "benchmark_return": [0.0],
        }
    ).to_parquet(root / "benchmark_returns.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": [ts],
            "security_code": ["510300.SH"],
            "benchmark_id": ["000300.SH"],
            "benchmark_return": [0.0],
            "benchmark_source": ["fixture"],
            "tracking_index_id": ["CSI300"],
        }
    ).to_parquet(root / "tracking_benchmark_returns.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": [ts],
            "security_code": ["000300.XSHG"],
            "high": [4000.0],
            "low": [3900.0],
            "close": [3950.0],
        }
    ).to_parquet(root / "index_market_daily.parquet", index=False)
    pd.DataFrame({"trade_date": [ts], "regime_id": ["risk_on"]}).to_parquet(
        root / "regime_daily.parquet", index=False
    )
    write_bundle_manifest(root, source_provider="fixture", source_version="1")


def test_update_bundle_blocks_before_1505_cst_and_allows_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_script("update_tencent_etf_bundle")
    previous = tmp_path / "prev"
    _make_predecessor_bundle(previous, trade_date="2026-12-15")
    monkeypatch.setattr(module, "SYMBOLS", {"510300.SH": ("sh510300", "broad", "CSI300")})
    monkeypatch.setattr(
        module, "TRACKING_INDEXES", {"510300.SH": ("sh000300", "000300.SH", "CSI300")}
    )
    monkeypatch.setattr(
        module,
        "sessions",
        lambda start, end: pd.DatetimeIndex([pd.Timestamp("2026-12-16")]),
    )

    def fake_daily(symbol: str, start: str, end: str, *, include_ohlc: bool = False, **kw: object):
        del start, end, kw
        if include_ohlc:
            return pd.DataFrame(
                {
                    "trade_date": pd.to_datetime(["2026-12-15", "2026-12-16"]),
                    "open": [3950.0, 3960.0],
                    "close": [3960.0, 3980.0],
                    "high": [3970.0, 4000.0],
                    "low": [3940.0, 3950.0],
                    "volume": [1.0, 1.0],
                    "amount": [1.0, 1.0],
                }
            )
        return pd.DataFrame(
            {
                "trade_date": pd.to_datetime(["2026-12-15", "2026-12-16"]),
                "open": [4.1, 4.2],
                "close": [4.2, 4.25],
                "amount": [100.0, 110.0],
            }
        )

    monkeypatch.setattr(module, "fetch_daily", fake_daily)
    monkeypatch.setattr(
        module,
        "fetch_nav",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("not ready")),
    )

    pointer = tmp_path / "pointer.txt"
    out_root = tmp_path / "bundles"

    # 14:59:59 Asia/Shanghai -> must block
    with pytest.raises(RuntimeError, match="15:05"):
        module.update_bundle(
            previous,
            out_root,
            "2026-12-16",
            pointer,
            now=pd.Timestamp("2026-12-16 14:59:59", tz="Asia/Shanghai"),
        )
    assert not pointer.exists()
    assert not (out_root / "bundle_date=2026-12-16").exists()

    # allow_intraday=True -> succeeds even at 14:30 CST
    dest = module.update_bundle(
        previous,
        out_root,
        "2026-12-16",
        pointer,
        allow_intraday=True,
        now=pd.Timestamp("2026-12-16 14:30:00", tz="Asia/Shanghai"),
    )
    assert dest.exists()
    assert pointer.exists()

    # 15:05:00 Asia/Shanghai -> allowed without allow_intraday
    out_root2 = tmp_path / "bundles2"
    pointer2 = tmp_path / "pointer2.txt"
    dest2 = module.update_bundle(
        previous,
        out_root2,
        "2026-12-16",
        pointer2,
        allow_intraday=False,
        now=pd.Timestamp("2026-12-16 15:05:00", tz="Asia/Shanghai"),
    )
    assert dest2.exists()


def test_update_bundle_normalize_known_at_localizes_naive_as_shanghai() -> None:
    module = _load_script("update_tencent_etf_bundle")
    df_naive = pd.DataFrame(
        {
            "known_at": [
                pd.Timestamp("2026-08-03 20:30:00"),
                pd.Timestamp("2026-08-04 15:10:00"),
            ]
        }
    )
    norm_naive = module._normalize_known_at(df_naive)
    assert norm_naive["known_at"].iloc[0] == pd.Timestamp("2026-08-03 20:30:00", tz="Asia/Shanghai")
    assert norm_naive["known_at"].iloc[1] == pd.Timestamp("2026-08-04 15:10:00", tz="Asia/Shanghai")

    df_mixed = pd.DataFrame(
        {
            "known_at": [
                "2026-08-03 20:30:00",  # naive -> Asia/Shanghai
                "2026-08-04T12:30:00+00:00",  # UTC -> 20:30 Asia/Shanghai
                None,
            ]
        }
    )
    norm_mixed = module._normalize_known_at(df_mixed)
    assert norm_mixed["known_at"].iloc[0] == pd.Timestamp("2026-08-03 20:30:00", tz="Asia/Shanghai")
    assert norm_mixed["known_at"].iloc[1] == pd.Timestamp("2026-08-04 20:30:00", tz="Asia/Shanghai")
    assert pd.isna(norm_mixed["known_at"].iloc[2])


# ---------------------------------------------------------------------------
# 2. Phase 0 P0: Eastmoney reverse split, DOM check, per-symbol failure, no hfq->day
# ---------------------------------------------------------------------------


def test_eastmoney_reverse_split_direction_and_dom_validation() -> None:
    html = """
    <table>
      <tr><th>年份</th><th>拆分折算日</th><th>拆分类型</th><th>拆分折算比例</th></tr>
      <tr><td>2025年</td><td>2025-03-10</td><td>份额合并</td><td>2:1</td></tr>
      <tr><td>2024年</td><td>2024-06-12</td><td>份额合并</td><td>4：1</td></tr>
      <tr><td>2023年</td><td>2023-05-08</td><td>份额分拆</td><td>1:2.0000</td></tr>
      <tr><td>2022年</td><td>2022-04-01</td><td>份额折算</td><td>1:0.5</td></tr>
    </table>
    """
    ca = parse_eastmoney_corporate_actions_html(html, "510300.SH", "2022-01-01", "2026-12-31")
    by_date = ca.set_index("ex_date")

    assert by_date.loc[pd.Timestamp("2025-03-10"), "action_type"] == "reverse_split"
    assert float(by_date.loc[pd.Timestamp("2025-03-10"), "split_ratio"]) == pytest.approx(0.5)

    assert by_date.loc[pd.Timestamp("2024-06-12"), "action_type"] == "reverse_split"
    assert float(by_date.loc[pd.Timestamp("2024-06-12"), "split_ratio"]) == pytest.approx(0.25)

    assert by_date.loc[pd.Timestamp("2023-05-08"), "action_type"] == "split"
    assert float(by_date.loc[pd.Timestamp("2023-05-08"), "split_ratio"]) == pytest.approx(2.0)

    assert by_date.loc[pd.Timestamp("2022-04-01"), "action_type"] == "reverse_split"
    assert float(by_date.loc[pd.Timestamp("2022-04-01"), "split_ratio"]) == pytest.approx(0.5)

    # Empty or error HTML without dividend/split table structure must raise ValueError
    with pytest.raises(ValueError, match="empty"):
        parse_eastmoney_corporate_actions_html("", "510300.SH", "2022-01-01", "2026-12-31")
    with pytest.raises(ValueError, match="table structure"):
        parse_eastmoney_corporate_actions_html(
            "<html><body><h1>502 Bad Gateway</h1></body></html>",
            "510300.SH",
            "2022-01-01",
            "2026-12-31",
        )

    # Valid table header with no dividend rows returns empty DataFrame cleanly
    empty_valid_html = """
    <table>
      <tr><th>年份</th><th>权益登记日</th><th>除息日</th><th>每份分红</th></tr>
      <tr><td colspan="4">暂无分红信息</td></tr>
    </table>
    """
    empty_ca = parse_eastmoney_corporate_actions_html(
        empty_valid_html, "510300.SH", "2022-01-01", "2026-12-31"
    )
    assert empty_ca.empty


def test_corporate_actions_per_symbol_failure_isolation() -> None:
    market = pd.DataFrame(
        [
            {
                "trade_date": "2026-01-02",
                "security_code": "510300.SH",
                "close": 4.0,
                "adj_factor": 1.0,
            },
            {
                "trade_date": "2026-01-05",
                "security_code": "510300.SH",
                "close": 3.9,
                "adj_factor": 1.025641,
            },
            {
                "trade_date": "2026-01-02",
                "security_code": "510500.SH",
                "close": 6.0,
                "adj_factor": 1.0,
            },
            {
                "trade_date": "2026-01-05",
                "security_code": "510500.SH",
                "close": 3.0,
                "adj_factor": 2.0,
            },
        ]
    )

    def flaky_fetcher(code: str, start: str, end: str) -> pd.DataFrame:
        del start, end
        if code == "510500.SH":
            raise RuntimeError("timeout fetching 510500.SH")
        return pd.DataFrame(
            [
                {
                    "ex_date": pd.Timestamp("2026-01-05"),
                    "security_code": "510300.SH",
                    "action_type": "cash_dividend",
                    "cash_per_share": 0.10,
                    "split_ratio": 1.0,
                    "source": "eastmoney_corporate_actions",
                    "known_at": "2026-01-05T20:30:00+08:00",
                }
            ]
        )

    ca, errors = resolve_corporate_actions_per_symbol(
        ["510300.SH", "510500.SH"],
        market,
        start="2026-01-01",
        end="2026-01-10",
        fetcher=flaky_fetcher,
    )
    assert "510500.SH" in errors
    assert "510300.SH" not in errors
    assert set(ca["security_code"]) == {"510300.SH", "510500.SH"}
    row_300 = ca.loc[ca["security_code"] == "510300.SH"].iloc[0]
    assert row_300["source"] == "eastmoney_corporate_actions"
    assert float(row_300["cash_per_share"]) == pytest.approx(0.10)
    row_500 = ca.loc[ca["security_code"] == "510500.SH"].iloc[0]
    assert row_500["source"] == "derived_from_adj_factor"
    assert row_500["action_type"] == "split"
    assert float(row_500["split_ratio"]) == pytest.approx(2.0)


def test_tencent_hfq_refuses_silent_fallback_when_qfqday_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "data": {
            "sh510300": {
                "day": [["2026-01-02", "4.0", "4.1", "4.2", "3.9", "1000"]],
                "qfqday": [["2026-01-02", "4.0", "4.1", "4.2", "3.9", "1000"]],
                # hfqday intentionally absent while qfqday exists
            }
        }
    }

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args: object):
            return False

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=30: _FakeResp(json.dumps(payload).encode("utf-8")),
    )
    fetcher = TencentFqklineFetcher(pause=0.0)
    with pytest.raises(RuntimeError, match="missing hfqday"):
        fetcher.fetch_daily("510300.SH", "2026-01-01", "2026-01-10", adjust="hfq")

    # Verify FailoverMarketDataFetcher + fetch_dual_basis_daily fails over to backup
    class _BackupFetcher:
        source_id = "backup_eastmoney"

        def fetch_daily(
            self,
            security_code: str,
            start: str,
            end: str,
            *,
            include_ohlc: bool = False,
            adjust: str = "qfq",
        ) -> pd.DataFrame:
            del security_code, start, end, include_ohlc
            mult = 2.0 if adjust == "hfq" else 1.0
            return pd.DataFrame(
                {
                    "trade_date": pd.to_datetime(["2026-01-02"]),
                    "open": [4.0 * mult],
                    "close": [4.1 * mult],
                    "amount": [1000.0],
                }
            )

    fo = FailoverMarketDataFetcher([fetcher, _BackupFetcher()], max_retries=1, backoff_base=0.0)
    res = fetch_dual_basis_daily(fo, "510300.SH", "2026-01-01", "2026-01-10")
    assert res.failover_used is True
    assert res.source_id == "backup_eastmoney"
    assert float(res.frame["adj_factor"].iloc[0]) == pytest.approx(2.0)


def test_tencent_hfq_allows_day_when_no_adjusted_series(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = {
        "data": {
            "sh512880": {
                "day": [["2026-01-02", "1.0", "1.1", "1.2", "0.9", "1000"]],
            }
        }
    }

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args: object):
            return False

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=30: _FakeResp(json.dumps(payload).encode("utf-8")),
    )
    fetcher = TencentFqklineFetcher(pause=0.0)
    frame = fetcher.fetch_daily("512880.SH", "2026-01-01", "2026-01-10", adjust="hfq")
    assert len(frame) == 1
    assert float(frame.iloc[0]["close"]) == pytest.approx(1.1)


# ---------------------------------------------------------------------------
# 3. Phase 2 P1/P2: base.py strict bool, None coercion, price continuity
# ---------------------------------------------------------------------------


def test_base_strict_bool_and_yaml_null_validation(tmp_path: Path) -> None:
    assert parse_strict_bool("false") is False
    assert parse_strict_bool("0") is False
    assert parse_strict_bool("否") is False
    assert parse_strict_bool("N") is False
    assert parse_strict_bool("true") is True
    assert parse_strict_bool("是") is True
    with pytest.raises(ValueError, match="invalid boolean"):
        parse_strict_bool("maybe")

    # [F1-5] cross_border/cash_equivalent/include_in_index_market_daily as "false" string
    catalog_path = tmp_path / "catalog.yaml"
    catalog_path.write_text(
        """
schema_version: "instrument_catalog/1.0"
instruments:
  510300.SH:
    sleeve: broad_style
    clone_group_id: CSI300
    cross_border: "false"
    cash_equivalent: "false"
    settlement_cycle: null
    asset_type: null
    currency: null
    sector: null
    underlying_market_id: null
    tracking_index:
      code: 000300.SH
      index_id: CSI300
      role: null
      include_in_index_market_daily: "false"
""",
        encoding="utf-8",
    )
    cat = load_instrument_catalog(catalog_path)
    entry = cat.entries["510300.SH"]
    assert entry.cross_border is False
    assert entry.cash_equivalent is False
    assert entry.product_type == "domestic_equity"
    assert entry.settlement_cycle == "T+1"
    assert entry.asset_type == "etf"
    assert entry.currency == "CNY"
    assert entry.sector == "broad_style"
    assert entry.underlying_market_id == "CSI300"
    assert entry.tracking_index is not None
    assert entry.tracking_index.role == "equity_index"
    assert entry.tracking_index.include_in_index_market_daily is False

    # [F1-9] Required fields set to YAML null must raise ValueError (not become "None")
    bad_sleeve = tmp_path / "bad_sleeve.yaml"
    bad_sleeve.write_text(
        """
schema_version: "instrument_catalog/1.0"
instruments:
  510300.SH:
    sleeve: null
    clone_group_id: CSI300
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="requires sleeve and clone_group_id"):
        load_instrument_catalog(bad_sleeve)

    bad_ti = tmp_path / "bad_ti.yaml"
    bad_ti.write_text(
        """
schema_version: "instrument_catalog/1.0"
instruments:
  510300.SH:
    sleeve: broad_style
    clone_group_id: CSI300
    tracking_index:
      code: null
      index_id: CSI300
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="tracking_index requires code and index_id"):
        load_instrument_catalog(bad_ti)


def test_validate_price_continuity_warns_on_invalid_values_and_preserves_anchor() -> None:
    frame = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(
                ["2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"]
            ),
            "close": [10.0, -5.0, 10.1, float("nan"), 20.0],
            "adj_factor": [1.0, 1.0, float("nan"), 1.0, 1.0],
        }
    )
    warnings = validate_price_continuity(None, frame, max_jump_pct=0.25)
    # Row 1: invalid close (-5.0)
    assert any(w.startswith("invalid_close:row=1:") for w in warnings)
    # Row 2: invalid adj_factor (NaN) -> NOT silently filled with 1.0
    assert any(w.startswith("invalid_adj_factor:row=2:") for w in warnings)
    # Row 3: invalid close (NaN)
    assert any(w.startswith("invalid_close:row=3:") for w in warnings)
    # Row 4: 20.0 vs preserved anchor 10.0 (from row 0) -> 100% jump detected!
    assert any(
        w.startswith("price_jump_exceeds_25pct:row=4:prev=10.000000:curr=20.000000")
        for w in warnings
    )


# ---------------------------------------------------------------------------
# 4. Phase 2 P1: analysis_v2_bridge, historical PIT, jk2bt, paper book
# ---------------------------------------------------------------------------


def test_analysis_v2_bridge_strict_bool_and_deterministic_sorting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeSource:
        def get_etf_list(self) -> pd.DataFrame:
            return pd.DataFrame(
                {
                    "etf_code": ["518880.SH", "159915.SZ", "510300.SH", "513100.SH"],
                    "cross_border": ["false", "0", "否", "true"],
                    "listing_date": ["2013-07-29", "2011-12-09", "2012-05-28", "2013-05-15"],
                }
            )

        def get_index_daily(
            self, benchmark_id: str, start_date: str, end_date: str
        ) -> pd.DataFrame:
            del benchmark_id, start_date, end_date
            # Intentionally reverse-chronological!
            return pd.DataFrame(
                {
                    "trade_date": ["2026-01-05", "2026-01-02"],
                    "close": [110.0, 100.0],
                }
            )

    fake_data_mod = types.ModuleType("analysis_v2.data")
    fake_data_mod.get_data_source = lambda: _FakeSource()  # type: ignore[attr-defined]
    fake_api_mod = types.ModuleType("analysis_v2.api")
    fake_pkg = types.ModuleType("analysis_v2")
    fake_pkg.data = fake_data_mod  # type: ignore[attr-defined]
    fake_pkg.api = fake_api_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "analysis_v2", fake_pkg)
    monkeypatch.setitem(sys.modules, "analysis_v2.data", fake_data_mod)
    monkeypatch.setitem(sys.modules, "analysis_v2.api", fake_api_mod)

    master = analysis_v2_bridge.load_etf_instrument_master()
    assert master["security_code"].tolist() == [
        "159915.SZ",
        "510300.SH",
        "513100.SH",
        "518880.SH",
    ]
    cb = master.set_index("security_code")["cross_border"].to_dict()
    assert cb == {
        "159915.SZ": False,
        "510300.SH": False,
        "513100.SH": True,
        "518880.SH": False,
    }

    bench = analysis_v2_bridge.load_analysis_v2_benchmark("000300.SH", "2026-01-01", "2026-01-10")
    assert len(bench) == 1
    assert bench["trade_date"].iloc[0] == pd.Timestamp("2026-01-05")
    assert float(bench["benchmark_return"].iloc[0]) == pytest.approx(0.10)


def test_build_historical_pit_bundle_localizes_naive_known_at_shanghai() -> None:
    module = _load_script("build_historical_pit_bundle")
    df = pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-07-10")],
            "security_code": ["510300.SH"],
            "open": [4.1],
            "close": [4.2],
            "amount": [100.0],
            "known_at": [pd.Timestamp("2026-07-10 20:30:00")],  # naive!
        }
    )
    out, evidence = module._reconstruct_market_known_at(df)
    assert out["captured_at"].iloc[0] == pd.Timestamp("2026-07-10 20:30:00", tz="Asia/Shanghai")
    # Not shifted to 2026-07-11 04:30+08:00, so NOT falsely flagged as late capture!
    assert evidence["late_operational_capture_row_count"] == 0


def test_jk2bt_intraday_30m_8_buckets_and_extract_cutoff_anti_lookahead(
    tmp_path: Path,
) -> None:
    intraday_mod = _load_script("build_jk2bt_intraday_bundle")
    extract_mod = _load_script("extract_jk2bt_source_signals")

    # Build a full 1-minute A-share day (09:30..11:30 and 13:00..15:00) plus lunch/after-hours noise
    morning = pd.date_range("2026-01-05 09:30", "2026-01-05 11:30", freq="1min")
    afternoon = pd.date_range("2026-01-05 13:00", "2026-01-05 15:00", freq="1min")
    noise = pd.to_datetime(["2026-01-05 09:25", "2026-01-05 12:00", "2026-01-05 15:05"])
    all_times = morning.append(afternoon).append(noise)

    base = tmp_path / "base"
    _make_predecessor_bundle(base, trade_date="2026-01-05")
    source = tmp_path / "minute.parquet"
    closes = [100.0 + i * 0.01 for i in range(len(all_times))]
    pd.DataFrame(
        {
            "trade_time": all_times,
            "code": ["510300.SH"] * len(all_times),
            "close": closes,
        }
    ).to_parquet(source, index=False)

    out = tmp_path / "intraday_bundle"
    intraday_mod.build_bundle(
        base_bundle=base,
        source_table=source,
        output=out,
        start="2026-01-05",
        end="2026-01-05",
        bundle_id="test_30m",
    )
    bars = pd.read_parquet(out / "etf_market_intraday.parquet")
    expected_buckets = pd.to_datetime(
        [
            "2026-01-05 09:30",
            "2026-01-05 10:00",
            "2026-01-05 10:30",
            "2026-01-05 11:00",
            "2026-01-05 13:00",
            "2026-01-05 13:30",
            "2026-01-05 14:00",
            "2026-01-05 14:30",
        ]
    )
    assert len(bars) == 8
    assert bars["trade_date"].tolist() == expected_buckets.tolist()
    # 11:30 close should be the last close of the 11:00 bucket
    idx_1130 = list(all_times).index(pd.Timestamp("2026-01-05 11:30"))
    idx_1500 = list(all_times).index(pd.Timestamp("2026-01-05 15:00"))
    by_ts = bars.set_index("trade_date")["close"]
    assert float(by_ts.loc[pd.Timestamp("2026-01-05 11:00")]) == pytest.approx(closes[idx_1130])
    assert float(by_ts.loc[pd.Timestamp("2026-01-05 14:30")]) == pytest.approx(closes[idx_1500])

    # Verify extract_jk2bt_source_signals 30m alignment produces identical 8 buckets
    minute_df = pd.DataFrame(
        {
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [10.0] * len(all_times),
            "amount": [1000.0] * len(all_times),
        },
        index=all_times,
    )
    ext_bars = extract_mod._intraday_frame_from_table(
        minute_df, pd.Timestamp("2026-01-05 15:00"), "30m", include_now=True
    )
    assert len(ext_bars) == 8
    assert ext_bars.index.tolist() == expected_buckets.tolist()

    # Verify daily cutoff anti-lookahead: intraday cutoff 2026-01-05 10:00 MUST NOT leak 2026-01-05
    # daily bar
    daily_df = pd.DataFrame(
        {
            "open": [4.0, 4.1],
            "high": [4.1, 4.2],
            "low": [3.9, 4.0],
            "close": [4.05, 4.15],
            "volume": [100.0, 200.0],
            "amount": [405.0, 830.0],
        },
        index=pd.to_datetime(["2026-01-02", "2026-01-05"]),
    )
    no_leak = extract_mod._daily_frame_from_table(
        daily_df, pd.Timestamp("2026-01-05 10:00:00"), include_now=False
    )
    assert no_leak.index.tolist() == [pd.Timestamp("2026-01-02")]

    # Verify minute unit passthrough exists in history() implementation
    src_text = (SCRIPTS_DIR / "extract_jk2bt_source_signals.py").read_text(encoding="utf-8")
    assert "attribute_history(\n                            symbol, count, unit=unit" in src_text


def test_build_paper_book_multi_scenario_isolation_and_state_json(tmp_path: Path) -> None:
    module = _load_script("build_paper_book_from_run")
    run_root = tmp_path / "run_001"
    strat_root = run_root / "strategies" / "strat_a"
    strat_root.mkdir(parents=True)

    (strat_root / "profile_snapshot.json").write_text(
        json.dumps({"sha256": "p_hash"}), encoding="utf-8"
    )
    (strat_root / "runtime_spec.json").write_text(
        json.dumps({"card_sha256": "r_hash"}), encoding="utf-8"
    )

    # Scenario A has 3 dates; Scenario B has 2 dates (different holdings & intents)
    pd.DataFrame(
        {
            "as_of_date": pd.to_datetime(["2026-01-02", "2026-01-05", "2026-01-02"]),
            "scenario_id": ["scen_a", "scen_a", "scen_b"],
            "security_code": ["510300.SH", "510300.SH", "510500.SH"],
            "target_weight": [1.0, 1.0, 0.5],
        }
    ).to_parquet(strat_root / "target_portfolio_intent.parquet", index=False)

    pd.DataFrame(
        {
            "trade_date": pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-05"]),
            "scenario_id": ["scen_a", "scen_a", "scen_b"],
            "security_code": ["510300.SH", "510300.SH", "510500.SH"],
            "requested_notional": [1000.0, 500.0, 2000.0],
        }
    ).to_parquet(strat_root / "order_ledger.parquet", index=False)

    pd.DataFrame(
        {
            "trade_date": pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-05"]),
            "scenario_id": ["scen_a", "scen_a", "scen_b"],
            "security_code": ["510300.SH", "510300.SH", "510500.SH"],
            "execution_status": ["FILLED", "FILLED", "FILLED"],
        }
    ).to_parquet(strat_root / "execution_board.parquet", index=False)

    pd.DataFrame(
        {
            "trade_date": pd.to_datetime(["2026-01-05", "2026-01-06", "2026-01-05"]),
            "scenario_id": ["scen_a", "scen_a", "scen_b"],
            "security_code": ["510300.SH", "510300.SH", "510500.SH"],
            "shares": [1000.0, 1200.0, 500.0],
            "market_value": [4000.0, 4800.0, 3000.0],
        }
    ).to_parquet(strat_root / "holdings.parquet", index=False)

    pd.DataFrame(
        {
            "trade_date": pd.to_datetime(
                ["2026-01-02", "2026-01-05", "2026-01-06", "2026-01-02", "2026-01-05"]
            ),
            "scenario_id": ["scen_a", "scen_a", "scen_a", "scen_b", "scen_b"],
            "net_return": [0.0, 0.05, 0.02, 0.0, 0.10],
            "nav_open": [1_000_000.0, 1_000_000.0, 1_050_000.0, 1_000_000.0, 1_000_000.0],
            "nav": [1_000_000.0, 1_050_000.0, 1_071_000.0, 1_000_000.0, 1_100_000.0],
            "cash": [1_000_000.0, 996_000.0, 1_066_200.0, 1_000_000.0, 1_097_000.0],
        }
    ).to_parquet(strat_root / "daily_portfolio_pnl.parquet", index=False)

    out_b = tmp_path / "book_scen_b"
    res = module.build_paper_book(
        run_root,
        strategy_id="strat_a",
        strategy_version="v1",
        output_root=out_b,
        scenario_id="scen_b",
    )
    assert res["status"] == "PASS"
    assert res["settled_sessions"] == 1

    # Verify holdings & intent in scen_b session only contain scen_b (510500.SH), NOT scen_a
    # (510300.SH)
    sess_dir = out_b / "strategy_id=strat_a" / "trade_date=2026-01-02"
    sess_holdings = pd.read_parquet(sess_dir / "holdings.parquet")
    sess_intent = pd.read_parquet(sess_dir / "target_portfolio_intent.parquet")
    assert sess_holdings["security_code"].tolist() == ["510500.SH"]
    assert sess_intent["security_code"].tolist() == ["510500.SH"]

    # Verify state.json was exported with accurate values
    state_path = out_b / "strategy_id=strat_a" / "state.json"
    assert state_path.exists()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["schema_version"] == "paper_book_state/2.0"
    assert state["strategy_id"] == "strat_a"
    assert state["scenario_id"] == "scen_b"
    assert state["nav"] == pytest.approx(1_100_000.0)
    assert state["cash"] == pytest.approx(1_097_000.0)
    assert state["holdings"] == {"510500.SH": 500.0}
    assert state["last_planned_date"] == "2026-01-02"
    assert state["last_settled_date"] == "2026-01-05"
    assert isinstance(state["last_session_hash"], str) and len(state["last_session_hash"]) == 64
