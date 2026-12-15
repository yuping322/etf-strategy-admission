from __future__ import annotations

import importlib
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
import yaml

from etf_strategy_admission.data.bundle import write_bundle_manifest
from etf_strategy_admission.data.fetchers.failover import FailoverMarketDataFetcher, FetchResult

REPO_ROOT = Path(__file__).parents[2]


def test_partial_corporate_actions_failure_derives_fallback_for_failed_code(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    upd = importlib.import_module("update_tencent_etf_bundle")

    market = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(
                ["2026-09-02", "2026-09-03", "2026-09-02", "2026-09-03"]
            ),
            "security_code": ["510300.SH", "510300.SH", "510880.SH", "510880.SH"],
            "open": [4.0, 4.0, 3.0, 2.95],
            "close": [4.0, 4.0, 3.0, 2.95],
            "amount": [100.0, 100.0, 100.0, 100.0],
            "adj_factor": [1.0, 1.0, 1.0, 3.0 / 2.95],
        }
    )

    def flaky_ca(code: str, start: str, end: str) -> pd.DataFrame:
        del start, end
        if code == "510880.SH":
            raise RuntimeError("Eastmoney 503")
        return pd.DataFrame(
            columns=[
                "ex_date",
                "security_code",
                "action_type",
                "cash_per_share",
                "split_ratio",
                "source",
                "known_at",
            ]
        )

    errors: dict[str, str] = {}
    ca_df = upd._build_corporate_actions_frame(
        market=market,
        previous_dir=tmp_path,
        target_codes=["510300.SH", "510880.SH"],
        start="2026-09-01",
        end="2026-09-03",
        corporate_actions_fetcher=flaky_ca,
        errors_out=errors,
    )

    assert "510880.SH" in errors
    assert "Eastmoney 503" in errors["510880.SH"]
    div_rows = ca_df.loc[ca_df["security_code"].eq("510880.SH")]
    assert len(div_rows) == 1
    assert div_rows.iloc[0]["action_type"] == "cash_dividend"
    assert div_rows.iloc[0]["source"] == "derived_from_adj_factor"
    assert pytest.approx(float(div_rows.iloc[0]["cash_per_share"]), abs=1e-4) == 0.05


def test_authoritative_corporate_action_supersedes_derived_even_with_ex_date_shift(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    upd = importlib.import_module("update_tencent_etf_bundle")

    # Predecessor has a derived_from_adj_factor row on the actual jump day 2026-09-03.
    pd.DataFrame(
        {
            "ex_date": [pd.Timestamp("2026-09-03")],
            "security_code": ["510880.SH"],
            "action_type": ["cash_dividend"],
            "cash_per_share": [0.048],
            "split_ratio": [1.0],
            "source": ["derived_from_adj_factor"],
            "known_at": [pd.Timestamp("2026-09-03 20:30", tz="Asia/Shanghai")],
        }
    ).to_parquet(tmp_path / "corporate_actions.parquet", index=False)

    market = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(["2026-09-02", "2026-09-03"]),
            "security_code": ["510880.SH", "510880.SH"],
            "open": [3.0, 2.95],
            "close": [3.0, 2.95],
            "amount": [100.0, 100.0],
            "adj_factor": [1.0, 3.0 / 2.95],
        }
    )

    # Fresh authoritative record reports record date 2026-09-02, which aligns to 2026-09-03.
    def auth_ca(code: str, start: str, end: str) -> pd.DataFrame:
        del start, end
        return pd.DataFrame(
            {
                "ex_date": [pd.Timestamp("2026-09-02")],
                "security_code": [code],
                "action_type": ["cash_dividend"],
                "cash_per_share": [0.050],
                "split_ratio": [1.0],
                "source": ["eastmoney_corporate_actions"],
                "known_at": [pd.Timestamp("2026-09-04 20:30", tz="Asia/Shanghai")],
            }
        )

    ca_df = upd._build_corporate_actions_frame(
        market=market,
        previous_dir=tmp_path,
        target_codes=["510880.SH"],
        start="2026-09-01",
        end="2026-09-04",
        corporate_actions_fetcher=auth_ca,
    )

    assert len(ca_df) == 1
    assert pd.Timestamp(ca_df.iloc[0]["ex_date"]) == pd.Timestamp("2026-09-03")
    assert ca_df.iloc[0]["source"] == "eastmoney_corporate_actions"
    assert pytest.approx(float(ca_df.iloc[0]["cash_per_share"]), abs=1e-6) == 0.050


def test_update_bundle_handles_duplicate_dates_and_empty_csi300(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    upd = importlib.import_module("update_tencent_etf_bundle")

    previous = tmp_path / "previous"
    previous.mkdir()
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
    ).to_parquet(previous / "instrument_master.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-09-02")],
            "security_code": ["510300.SH"],
            "open": [4.1],
            "close": [4.2],
            "amount": [100.0],
            "known_at": [pd.Timestamp("2026-09-02 20:30", tz="Asia/Shanghai")],
        }
    ).to_parquet(previous / "etf_market_daily.parquet", index=False)
    # Empty index_market_daily (no 000300.XSHG) + minimal other tables.
    pd.DataFrame(
        columns=["trade_date", "security_code", "nav", "iopv", "nav_source"]
    ).to_parquet(previous / "nav_iopv.parquet", index=False)
    pd.DataFrame(
        columns=["trade_date", "benchmark_id", "benchmark_return"]
    ).to_parquet(previous / "benchmark_returns.parquet", index=False)
    pd.DataFrame(
        columns=[
            "trade_date",
            "security_code",
            "benchmark_id",
            "benchmark_return",
            "benchmark_source",
            "tracking_index_id",
        ]
    ).to_parquet(previous / "tracking_benchmark_returns.parquet", index=False)
    pd.DataFrame(
        columns=["trade_date", "high", "low", "close", "security_code"]
    ).to_parquet(previous / "index_market_daily.parquet", index=False)
    pd.DataFrame(columns=["trade_date", "regime_id"]).to_parquet(
        previous / "regime_daily.parquet", index=False
    )
    write_bundle_manifest(previous, source_provider="fixture", source_version="1")

    monkeypatch.setattr(upd, "SYMBOLS", {"510300.SH": ("sh510300", "broad", "CSI300")})
    monkeypatch.setattr(
        upd, "TRACKING_INDEXES", {"510300.SH": ("sh000300", "000300.SH", "CSI300")}
    )
    monkeypatch.setattr(
        upd, "sessions", lambda start, end: pd.DatetimeIndex([pd.Timestamp("2026-09-03")])
    )

    def dup_daily(
        symbol: str, start: str, end: str, *, include_ohlc: bool = False, **kwargs: object
    ) -> pd.DataFrame:
        del start, end, kwargs
        if include_ohlc:
            raise RuntimeError("index API down")
        assert symbol == "sh510300"
        # Upstream emits duplicate 2026-09-03 row!
        return pd.DataFrame(
            {
                "trade_date": pd.to_datetime(["2026-09-02", "2026-09-03", "2026-09-03"]),
                "open": [4.1, 4.2, 4.21],
                "close": [4.2, 4.3, 4.31],
                "amount": [100.0, 110.0, 115.0],
            }
        )

    monkeypatch.setattr(upd, "fetch_daily", dup_daily)
    monkeypatch.setattr(
        upd,
        "fetch_nav",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("NAV down")),
    )

    dest = upd.update_bundle(
        previous, tmp_path / "bundles", "2026-09-03", tmp_path / "current.txt"
    )
    mkt = pd.read_parquet(dest / "etf_market_daily.parquet")
    assert len(mkt) == 2
    assert pytest.approx(float(mkt.iloc[-1]["close"]), abs=1e-6) == 4.31
    reg = pd.read_parquet(dest / "regime_daily.parquet")
    assert list(reg.columns) == ["trade_date", "regime_id"]
    assert reg.empty


def test_fetch_bundle_survives_tracking_index_failure_and_partial_ca_failure(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    fetch_mod = importlib.import_module("fetch_tencent_etf_bundle")

    monkeypatch.setattr(
        fetch_mod,
        "SYMBOLS",
        {
            "510300.SH": ("sh510300", "broad", "CSI300"),
            "510880.SH": ("sh510880", "dividend", "DIV"),
        },
    )
    monkeypatch.setattr(
        fetch_mod,
        "TRACKING_INDEXES",
        {
            "510300.SH": ("sh000300", "000300.SH", "CSI300"),
            "510880.SH": ("sh000015", "000015.SH", "DIV"),
        },
    )
    monkeypatch.setattr(
        fetch_mod,
        "fetch_nav",
        lambda *args, **kwargs: pd.DataFrame(
            columns=["trade_date", "security_code", "nav", "iopv", "nav_source"]
        ),
    )

    class StubFetcher:
        source_id = "stub"

        def fetch_daily(
            self,
            security_code: str,
            start: str,
            end: str,
            *,
            include_ohlc: bool = False,
            adjust: str = "none",
        ) -> pd.DataFrame:
            del start, end
            if security_code == "000015.SH":
                raise RuntimeError("optional tracking index down")
            if security_code == "000300.SH":
                return pd.DataFrame(
                    {
                        "trade_date": pd.to_datetime(["2026-09-02", "2026-09-03"]),
                        "open": [3900.0, 3950.0],
                        "high": [3960.0, 4000.0],
                        "low": [3890.0, 3940.0],
                        "close": [3950.0, 3980.0],
                        "amount": [1e9, 1e9],
                    }
                )
            if security_code == "510880.SH":
                close = [3.0, 2.95] if adjust == "none" else [3.0, 3.0]
                return pd.DataFrame(
                    {
                        "trade_date": pd.to_datetime(["2026-09-02", "2026-09-03"]),
                        "open": close,
                        "close": close,
                        "amount": [1e7, 1e7],
                    }
                )
            return pd.DataFrame(
                {
                    "trade_date": pd.to_datetime(["2026-09-02", "2026-09-03"]),
                    "open": [4.0, 4.1],
                    "close": [4.0, 4.1],
                    "amount": [1e7, 1e7],
                }
            )

    failover = FailoverMarketDataFetcher([StubFetcher()], max_retries=1, backoff_base=0.0)

    def flaky_ca(code: str, start: str, end: str) -> pd.DataFrame:
        del start, end
        if code == "510880.SH":
            raise RuntimeError("ca endpoint down")
        return pd.DataFrame(
            columns=[
                "ex_date",
                "security_code",
                "action_type",
                "cash_per_share",
                "split_ratio",
                "source",
                "known_at",
            ]
        )

    out_dir = tmp_path / "full_bundle"
    fetch_mod.write_bundle(
        out_dir,
        start="2026-09-02",
        end="2026-09-03",
        price_basis="raw_with_adj_factor",
        failover_fetcher=failover,
        corporate_actions_fetcher=flaky_ca,
        write_manifest=True,
    )

    assert (out_dir / "bundle_manifest.yaml").is_file()
    ca = pd.read_parquet(out_dir / "corporate_actions.parquet")
    assert len(ca.loc[ca["security_code"].eq("510880.SH")]) == 1
    tb = pd.read_parquet(out_dir / "tracking_benchmark_returns.parquet")
    assert set(tb["security_code"]) == {"510300.SH"}


def test_s3_all_bearish_respects_single_weight_cap_and_overflows_to_cash() -> None:
    from etf_strategy_admission.cards import load_card
    from etf_strategy_admission.data.views import StrategyDataView
    from etf_strategy_admission.models import DecisionContext
    from etf_strategy_admission.runtime_spec import build_runtime_spec
    from etf_strategy_admission.strategy_api import StrategyRequest
    from strategies.etf_multi_sleeve_macd.etf_multi_sleeve_macd import generate_intent

    card = load_card(REPO_ROOT / "strategies/etf_multi_sleeve_macd/strategy.yaml")
    runtime = build_runtime_spec(card, allocation=1.0, profile_id="default", mode="admission")
    dates = pd.bdate_range("2022-01-03", periods=700)
    codes = ["159949.SZ", "513100.SH", "510880.SH", "518880.SH", "511010.SH", "511880.SH"]
    rows = []
    # Downtrend across all risk assets so completed-month MACD is bearish across all sleeves.
    for code in codes:
        prices = np.linspace(10.0, 4.0, len(dates))
        for dt, px in zip(dates, prices):
            rows.append(
                {
                    "trade_date": dt,
                    "security_code": code,
                    "close": float(px),
                    "open": float(px),
                    "amount": 1e7,
                }
            )
    df = pd.DataFrame(rows)
    idx_df = pd.DataFrame(
        {
            "trade_date": dates,
            "security_code": ["000300.XSHG"] * len(dates),
            "high": np.linspace(4500.0, 3000.0, len(dates)),
            "low": np.linspace(4400.0, 2900.0, len(dates)),
            "close": np.linspace(4450.0, 2950.0, len(dates)),
        }
    )
    inst = pd.DataFrame(
        {
            "security_code": codes,
            "listing_date": ["2015-01-01"] * len(codes),
            "delisting_date": [None] * len(codes),
            "asset_type": ["etf"] * len(codes),
            "sleeve": [
                "broad_style",
                "diversifier",
                "broad_style",
                "commodity",
                "defensive",
                "defensive",
            ],
            "tracking_index_id": ["CYB50", "NDX", "DIV", "GOLD", "BOND", "CASH"],
            "clone_group_id": codes,
        }
    )
    as_of = dates[-1]
    context = DecisionContext(
        run_id="test_s3_bear",
        as_of_date=as_of.date(),
        known_cutoff=as_of + pd.Timedelta(hours=15),
        decision_at=as_of + pd.Timedelta(hours=15),
        effective_from=as_of + pd.Timedelta(days=1, hours=9, minutes=30),
        mode="admission",
        data_snapshot_id="snapshot_test",
    )
    view = StrategyDataView(
        df,
        inst,
        as_of,
        context.known_cutoff,
        _dataset_frames={"index_market_daily": idx_df},
    )
    res = generate_intent(StrategyRequest(runtime=runtime, context=context, data=view))
    intents = res.intents
    assert not intents.empty
    by_code = dict(
        zip(intents["security_code"].astype(str), intents["target_weight"].astype(float))
    )
    # Without the cap-overflow fix, 511010.SH would hit 0.75 and fail SINGLE_WEIGHT_EXCEEDED.
    assert by_code.get("511010.SH", 0.0) <= 0.50 + 1e-9
    assert by_code.get("511880.SH", 0.0) <= 0.50 + 1e-9
    assert sum(by_code.values()) <= 1.0 + 1e-9


def test_s4_non_psd_correlation_clamped_safely() -> None:
    from strategies.etf_epo_lowcorr.etf_epo_lowcorr import epo_simple_weights

    rng = np.random.default_rng(42)
    idx = pd.bdate_range("2025-01-02", periods=60)
    rets = pd.DataFrame(
        {
            "A.SH": rng.normal(0.001, 0.01, len(idx)),
            "B.SH": rng.normal(0.001, 0.01, len(idx)),
            "C.SH": rng.normal(0.001, 0.01, len(idx)),
        },
        index=idx,
    )
    rets.iloc[:15, 0] = np.nan
    rets.iloc[20:35, 1] = np.nan
    weights = epo_simple_weights(
        rets,
        shrinkage=0.0,
        pairwise=True,
        min_periods=15,
    )
    assert weights
    assert all(np.isfinite(float(v)) for v in weights.values())
    assert pytest.approx(sum(float(v) for v in weights.values()), abs=1e-6) == 1.0


def test_s5_switch_buffer_sign_safe_for_negative_scores() -> None:
    from strategies.etf_momentum_r2 import etf_momentum_r2 as s5

    src = Path(s5.__file__).read_text(encoding="utf-8")
    assert "else held_score * (1.0 - switch_buffer_ratio)" in src


def test_daily_paper_and_personal_forward_enable_auto_size_down_for_fees() -> None:
    for rel in ("config/daily_paper.yaml", "config/personal_forward.yaml"):
        cfg = yaml.safe_load((REPO_ROOT / rel).read_text(encoding="utf-8"))
        assert cfg["execution"]["auto_size_down_for_fees"] is True, f"missing in {rel}"


def test_cron_scripts_pass_bash_syntax_check() -> None:
    for rel in (
        "tools/run_daily_paper_cron.sh",
        "tools/run_personal_forward_cron.sh",
        "tools/build_daily_release.sh",
        "tools/install_daily_crontab.sh",
    ):
        res = subprocess.run(
            ["bash", "-n", str(REPO_ROOT / rel)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"{rel}: {res.stderr}"


def test_premium_discount_uses_raw_close_against_raw_nav_and_handles_missing_nav() -> None:
    from etf_strategy_admission.cards import load_card
    from etf_strategy_admission.data.views import StrategyDataView
    from etf_strategy_admission.models import DecisionContext
    from etf_strategy_admission.runtime_spec import build_runtime_spec
    from etf_strategy_admission.strategy_api import StrategyRequest
    from strategies.etf_premium_discount.etf_premium_discount import generate_intent

    card = load_card(REPO_ROOT / "strategies/etf_premium_discount/strategy.yaml")
    runtime = build_runtime_spec(card, allocation=1.0, profile_id="default", mode="admission")
    dates = pd.to_datetime(["2026-09-01", "2026-09-02", "2026-09-03"])
    codes = ["510300.SH", "510880.SH"]
    # adj_factor = 2.0: HFQ close = 5.88 vs raw NAV = 3.00 (+96% bogus premium if HFQ used!).
    # Raw close = 2.94 vs raw NAV = 3.00 (-2% true discount).
    prices = pd.DataFrame(
        {
            "trade_date": list(dates) * 2,
            "security_code": ["510300.SH"] * 3 + ["510880.SH"] * 3,
            "open": [2.94] * 6,
            "close": [2.94] * 6,
            "amount": [5e7] * 6,
            "adj_factor": [2.0] * 6,
        }
    )
    nav = pd.DataFrame(
        {
            "trade_date": list(dates) * 2,
            "security_code": ["510300.SH"] * 3 + ["510880.SH"] * 3,
            "nav": [3.00] * 6,
            "iopv": [3.00] * 6,
        }
    )
    inst = pd.DataFrame(
        {
            "security_code": codes,
            "listing_date": ["2015-01-01", "2015-01-01"],
            "delisting_date": [None, None],
            "asset_type": ["etf", "etf"],
            "sleeve": ["broad_style", "broad_style"],
            "tracking_index_id": ["CSI300", "DIV"],
            "clone_group_id": codes,
        }
    )
    as_of = dates[-1]
    ctx = DecisionContext(
        run_id="test_pd_raw",
        as_of_date=as_of.date(),
        known_cutoff=as_of + pd.Timedelta(hours=15),
        decision_at=as_of + pd.Timedelta(hours=15),
        effective_from=as_of + pd.Timedelta(days=1, hours=9, minutes=30),
        mode="admission",
        data_snapshot_id="snapshot_test",
    )
    view_with_nav = StrategyDataView(
        prices, inst, as_of, ctx.known_cutoff, _dataset_frames={"etf_nav_iopv": nav}
    )
    res = generate_intent(StrategyRequest(runtime=runtime, context=ctx, data=view_with_nav))
    assert not res.intents.empty
    assert set(res.intents["security_code"].astype(str)) == set(codes)

    # Missing etf_nav_iopv must return DATA_BLOCKED cleanly instead of KeyError.
    view_no_nav = StrategyDataView(prices, inst, as_of, ctx.known_cutoff)
    res_missing = generate_intent(StrategyRequest(runtime=runtime, context=ctx, data=view_no_nav))
    assert res_missing.status == "DATA_BLOCKED"
    assert "NAV_IOPV_UNAVAILABLE" in res_missing.reason_codes


def test_rsrs_gate_survives_nan_and_flat_low_windows() -> None:
    from strategies.etf_momentum_rsrs.etf_momentum_rsrs import rsrs_gate

    dates = pd.bdate_range("2025-01-02", periods=80)
    lows = np.linspace(3000.0, 3400.0, len(dates))
    highs = lows + 40.0
    # Inject a flat-low plateau and a NaN bar
    lows[10:30] = 3100.0
    highs[5] = np.nan
    frame = pd.DataFrame(
        {"trade_date": dates, "high": highs, "low": lows, "close": lows + 20.0}
    )
    res = rsrs_gate(frame, window=18, zscore_window=30, threshold=0.7)
    assert isinstance(res["risk_on"], bool)
    assert np.isfinite(float(res["rsrs_score"]))


def test_industry_rotation_broad_market_gate_rejects_inf() -> None:
    from strategies.etf_industry_rotation.etf_industry_rotation import broad_market_gate

    frame = pd.DataFrame(
        {
            "trade_date": pd.to_datetime(["2026-09-01", "2026-09-02"]),
            "security_code": ["000300.XSHG", "000300.XSHG"],
            "close": [0.0, 4000.0],
        }
    )
    gate = broad_market_gate(frame)
    assert gate["risk_on"] is False


def test_historical_pit_bundle_preserves_raw_with_adj_factor_price_basis(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    pit_mod = importlib.import_module("build_historical_pit_bundle")

    src = tmp_path / "src_bundle"
    src.mkdir()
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
    ).to_parquet(src / "instrument_master.parquet", index=False)
    pd.DataFrame(
        {
            "trade_date": [pd.Timestamp("2026-09-02")],
            "security_code": ["510300.SH"],
            "open": [4.0],
            "close": [4.0],
            "amount": [1e7],
            "adj_factor": [1.0],
            "known_at": [pd.Timestamp("2026-09-02 20:30", tz="Asia/Shanghai")],
        }
    ).to_parquet(src / "etf_market_daily.parquet", index=False)
    pd.DataFrame(
        columns=["ex_date", "security_code", "action_type", "cash_per_share", "split_ratio"]
    ).to_parquet(src / "corporate_actions.parquet", index=False)
    write_bundle_manifest(
        src,
        source_provider="fixture",
        source_version="1",
        price_basis="raw_with_adj_factor",
    )

    dst = tmp_path / "pit_bundle"
    out = pit_mod.build_historical_pit_bundle(src, dst)
    manifest = yaml.safe_load((out / "bundle_manifest.yaml").read_text(encoding="utf-8"))
    assert manifest["price_basis"] == "raw_with_adj_factor"


def test_notify_webhook_handles_corrupt_manifest_and_release_integrity_invalid_json(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "tools"))
    nw = importlib.import_module("notify_webhook")
    ri = importlib.import_module("release_integrity")

    bad_manifest = tmp_path / "bad_job.json"
    bad_manifest.write_text("{truncated", encoding="utf-8")
    rc = nw.main(["--job-manifest", str(bad_manifest), "--dry-run"])
    assert rc == 0

    bad_rel = tmp_path / "bad_release"
    bad_rel.mkdir()
    (bad_rel / "release_manifest.json").write_text("{corrupt", encoding="utf-8")
    receipt = ri.verify(bad_rel)
    assert receipt["status"] == "BLOCK"
    assert "release_manifest_invalid_json" in receipt["issues"]


def test_epo_lowcorr_duplicate_dates_and_jk2bt_single_weight_cap() -> None:
    from etf_strategy_admission.cards import load_card
    from etf_strategy_admission.data.views import StrategyDataView
    from etf_strategy_admission.models import DecisionContext
    from etf_strategy_admission.profiles import load_profile
    from etf_strategy_admission.runtime_spec import build_runtime_spec
    from etf_strategy_admission.strategy_api import StrategyRequest
    from strategies.etf_epo_lowcorr.etf_epo_lowcorr import generate_intent

    card = load_card(REPO_ROOT / "strategies/etf_epo_lowcorr/strategy.yaml")
    dates = pd.bdate_range("2025-01-02", periods=90)
    codes = ["510300.SH", "510880.SH", "518880.SH"]
    rng = np.random.default_rng(123)
    rows = []
    for i, code in enumerate(codes):
        drift = 0.008 if i == 0 else 0.0005
        px = 10.0 * np.exp(np.cumsum(rng.normal(drift, 0.01, len(dates))))
        for dt, p in zip(dates, px):
            rows.append(
                {
                    "trade_date": dt,
                    "security_code": code,
                    "open": float(p),
                    "close": float(p),
                    "amount": 1e7,
                }
            )
    # Inject duplicate trade_date rows to verify default & jk2bt paths do not crash.
    df = pd.concat([pd.DataFrame(rows), pd.DataFrame(rows[-6:])], ignore_index=True)
    inst = pd.DataFrame(
        {
            "security_code": codes,
            "listing_date": ["2015-01-01"] * 3,
            "delisting_date": [None] * 3,
            "asset_type": ["etf"] * 3,
            "sleeve": ["broad_style", "broad_style", "commodity"],
            "tracking_index_id": ["CSI300", "DIV", "GOLD"],
            "clone_group_id": codes,
        }
    )
    as_of = dates[-1]
    ctx = DecisionContext(
        run_id="test_epo_dup_cap",
        as_of_date=as_of.date(),
        known_cutoff=as_of + pd.Timedelta(hours=15),
        decision_at=as_of + pd.Timedelta(hours=15),
        effective_from=as_of + pd.Timedelta(days=1, hours=9, minutes=30),
        mode="admission",
        data_snapshot_id="snapshot_test",
    )
    view = StrategyDataView(df, inst, as_of, ctx.known_cutoff)

    # Default path survives duplicate trade_date rows.
    rt_default = build_runtime_spec(card, allocation=1.0, profile_id="default", mode="admission")
    res_def = generate_intent(StrategyRequest(runtime=rt_default, context=ctx, data=view))
    assert not res_def.intents.empty
    assert float(res_def.intents["target_weight"].max()) <= float(rt_default.max_single_etf_weight) + 1e-6

    # jk2bt_v1 path respects max_single_etf_weight even when EPO concentrates into 1 ETF.
    prof = load_profile(
        REPO_ROOT / "strategies/etf_epo_lowcorr/profiles/jk2bt_v1.yaml",
        strategy_id="etf_epo_lowcorr",
        strategy_version=card.version,
        profile_id="jk2bt_v1",
    )
    rt_jk = build_runtime_spec(
        card, allocation=1.0, profile_id="jk2bt_v1", profile=prof, mode="admission"
    )
    res_jk = generate_intent(StrategyRequest(runtime=rt_jk, context=ctx, data=view))
    if not res_jk.intents.empty:
        assert float(res_jk.intents["target_weight"].max()) <= float(rt_jk.max_single_etf_weight) + 1e-6
