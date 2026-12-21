"""Multi-strategy portfolio backtest with net execution and fee-savings comparison (WP3)."""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pandas as pd

from ..accounting import TargetWeightAccount, assert_accounting_invariants
from ..data.contracts import ETFDataProvider, validate_price_panel
from ..data.universe import build_membership, load_universe_definition
from ..data.views import StrategyDataView
from ..execution import execute_rebalance
from ..intent.validation import validate_intents
from ..models import DecisionContext, ExecutionScenario
from ..registry import StrategyRegistry
from ..runner import (
    StrategyRequest,
    _evaluate_strategy,
    _parse_known_at_utc,
    _should_rebalance,
    build_runtime_spec,
    load_card,
    load_profile,
)
from ..taxonomy import classify_card
from .aggregator import PortfolioAllocator, _coerce_bool, load_portfolio_policy


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_optional_dataset(
    provider: ETFDataProvider, name: str, start: str, end: str
) -> pd.DataFrame | None:
    dataset_fn = getattr(provider, "dataset", None)
    if not callable(dataset_fn):
        return None
    try:
        frame = dataset_fn(name, start, end)
        if isinstance(frame, pd.DataFrame) and not frame.empty:
            return frame.copy()
    except Exception:
        return None
    return None


def _effective_open_prices(
    acc: TargetWeightAccount, open_prices: Mapping[str, float]
) -> dict[str, float]:
    eff: dict[str, float] = {}
    for code in set(acc.holdings) | set(open_prices):
        px = acc.effective_price(code, open_prices)
        if math.isfinite(px) and px > 0.0:
            eff[code] = px
    return eff


def _target_df_to_weights(frame: pd.DataFrame) -> dict[str, float]:
    if frame is None or frame.empty:
        return {}
    out: dict[str, float] = {}
    for row in frame.itertuples(index=False):
        code = str(getattr(row, "security_code"))
        w = float(getattr(row, "target_weight")) * float(getattr(row, "exposure_multiplier", 1.0))
        if w > 0:
            out[code] = out.get(code, 0.0) + w
    return out


def run_portfolio_backtest(
    *,
    policy_path: Path,
    provider: ETFDataProvider,
    registry: StrategyRegistry,
    output_root: Path,
    run_id: str,
    start_date: str | None = None,
    end_date: str | None = None,
    initial_capital: float = 1_000_000.0,
    scenario: ExecutionScenario | None = None,
    profile_map: Mapping[str, str] | None = None,
    price_basis: str | None = None,
    universe_memberships_path: Path | None = None,
) -> dict[str, Any]:
    """Run an immutable multi-strategy portfolio backtest with net-order execution."""
    resolved_output_root = Path(output_root).expanduser().resolve()
    resolved_run_dir = (resolved_output_root / run_id).resolve()
    if (
        not resolved_run_dir.is_relative_to(resolved_output_root)
        or resolved_run_dir == resolved_output_root
    ):
        raise ValueError(f"run_id escapes output_root: {run_id}")

    policy = load_portfolio_policy(policy_path)
    allocator = PortfolioAllocator(policy)
    exec_scenario = scenario or ExecutionScenario(scenario_id="portfolio_backtest_next_open_v1")

    instruments = provider.instrument_master()
    prices = provider.prices(start_date or "2000-01-01", end_date or "2099-12-31").copy()
    validate_price_panel(prices)
    prices["trade_date"] = pd.to_datetime(prices["trade_date"])
    if start_date:
        prices = prices.loc[prices["trade_date"].ge(pd.Timestamp(start_date))]
    if end_date:
        prices = prices.loc[prices["trade_date"].le(pd.Timestamp(end_date))]
    if prices.empty:
        raise ValueError("portfolio backtest price panel is empty for requested window")

    start_str = str(prices["trade_date"].min().date())
    end_str = str(prices["trade_date"].max().date())
    resolved_basis = price_basis or str(
        getattr(provider, "price_basis", "qfq_legacy") or "qfq_legacy"
    )
    from ..runner import synthesize_missing_corporate_actions_from_adj_factor

    corporate_actions = (
        synthesize_missing_corporate_actions_from_adj_factor(
            prices,
            _load_optional_dataset(provider, "corporate_actions", start_str, end_str),
            price_basis=resolved_basis,
        )
        if resolved_basis == "raw_with_adj_factor"
        else None
    )
    optional_frames: dict[str, pd.DataFrame] = {}
    for ds_name in (
        "etf_nav_iopv",
        "etf_benchmark_daily",
        "etf_market_intraday",
        "index_market_daily",
        "regime_daily",
        "macro_bond_yield",
        "index_valuation",
        "macro_fx_usdcny",
        "etf_share_flow",
        "etf_nav_premium",
        "etf_option_iv_surface",
        "industry_membership",
        "cross_border_calendar",
    ):
        loaded = _load_optional_dataset(provider, ds_name, start_str, end_str)
        if loaded is not None:
            optional_frames[ds_name] = loaded

    trade_dates = sorted(pd.Timestamp(d) for d in prices["trade_date"].unique())
    calendar = pd.DatetimeIndex(trade_dates)

    # Resolve component strategies and independent shadow accounts for fee comparison
    sub_runtimes: dict[tuple[str, str], tuple[Any, Any]] = {}
    sub_universes: dict[tuple[str, str], tuple[str | None, pd.DataFrame | None]] = {}
    sub_price_modes: dict[tuple[str, str], str] = {}
    sub_accounts: dict[tuple[str, str], TargetWeightAccount] = {}
    sub_last_rebalance: dict[tuple[str, str], pd.Timestamp | None] = {}
    sub_pending_targets: dict[tuple[str, str], pd.DataFrame] = {}
    sub_last_weights: dict[tuple[str, str], dict[str, float]] = {}

    for spec in policy.strategy_weights:
        key = (spec.strategy_id, spec.version)
        entry = registry.resolve(spec.strategy_id, spec.version)
        card = load_card(entry.card_path)
        profile_paths = entry.profile_paths or {}
        key_str = f"{spec.strategy_id}/{spec.version}"
        pmap = profile_map or {}
        prof_id = pmap.get(key_str) or pmap.get(spec.strategy_id)
        if prof_id is None:
            version_matched = [pid for pid in profile_paths if pid.endswith(f"_{spec.version}")]
            prof_id = (
                version_matched[0]
                if version_matched
                else next(iter(profile_paths.keys()), "fixture_v1")
            )
        profile = (
            load_profile(
                profile_paths[prof_id],
                strategy_id=spec.strategy_id,
                strategy_version=spec.version,
                profile_id=prof_id,
            )
            if prof_id in profile_paths
            else None
        )
        runtime = build_runtime_spec(
            card,
            allocation=spec.weight,
            profile_id=prof_id,
            mode="backtest",
            profile=profile,
            strategy_entrypoint=entry.strategy_entrypoint,
        )
        sub_runtimes[key] = (entry.strategy, runtime)
        uni_id: str | None = None
        uni_frame: pd.DataFrame | None = None
        if profile is not None and universe_memberships_path is not None:
            raw_uni = str(profile.raw.get("universe", "")).strip()
            if raw_uni and universe_memberships_path.is_file():
                try:
                    defn = load_universe_definition(universe_memberships_path, raw_uni)
                    uni_frame = build_membership(
                        instruments,
                        universe_id=raw_uni,
                        tradable_codes=defn["tradable_codes"],
                        signal_only_codes=defn["signal_only_codes"],
                        source_evidence_id=defn["source_evidence_id"],
                        effective_from=defn["effective_from"],
                    )
                    uni_id = raw_uni
                except (KeyError, ValueError):
                    uni_id = None
                    uni_frame = None
        sub_universes[key] = (uni_id, uni_frame)
        raw_pm = (
            str((profile.raw.get("signal") or {}).get("price_mode", "")).strip().lower()
            if profile
            else ""
        )
        contract = classify_card(card.raw)
        if raw_pm in {"raw", "hfq"}:
            sub_price_modes[key] = raw_pm
        elif (
            contract.profile_id == "relative_value"
            or card.family == "relative_value"
            or spec.strategy_id == "etf_premium_discount"
        ):
            sub_price_modes[key] = "raw"
        else:
            sub_price_modes[key] = "hfq"
        sub_accounts[key] = TargetWeightAccount(
            capital_base=initial_capital,
            cash=initial_capital,
            holdings={},
            previous_nav=initial_capital,
            previous_cash=initial_capital,
        )
        sub_last_rebalance[key] = None
        sub_pending_targets[key] = pd.DataFrame(
            columns=["trade_date", "security_code", "target_weight", "exposure_multiplier"]
        )
        sub_last_weights[key] = {}

    account = TargetWeightAccount(
        capital_base=initial_capital,
        cash=initial_capital,
        holdings={},
        previous_nav=initial_capital,
        previous_cash=initial_capital,
    )
    target_records: list[dict[str, Any]] = []
    breach_records: list[dict[str, Any]] = []
    exec_frames: list[pd.DataFrame] = []
    pending_target = pd.DataFrame(
        columns=["trade_date", "security_code", "target_weight", "exposure_multiplier"]
    )
    pending_rebalance = False
    sub_pending_rebalance: dict[tuple[str, str], bool] = {key: False for key in sub_runtimes}

    instruments = instruments.copy()
    for dcol in ("listing_date", "delisting_date", "effective_from", "effective_to"):
        if dcol in instruments.columns and instruments[dcol].notna().any():
            instruments[dcol] = pd.to_datetime(instruments[dcol], errors="coerce")
    for k, (uid, uframe) in list(sub_universes.items()):
        if uframe is not None:
            uf = uframe.copy()
            for dcol in ("effective_from", "effective_to"):
                if dcol in uf.columns and uf[dcol].notna().any():
                    uf[dcol] = pd.to_datetime(uf[dcol], errors="coerce")
            sub_universes[k] = (uid, uf)

    prices = prices.sort_values(["trade_date", "security_code"]).reset_index(drop=True)
    if "known_at" in prices.columns:
        parsed_k = _parse_known_at_utc(prices["known_at"])
        if not parsed_k.isna().any():
            prices["known_at"] = parsed_k
    price_dates_arr = prices["trade_date"].to_numpy()
    day_bars_map: dict[pd.Timestamp, pd.DataFrame] = {
        pd.Timestamp(d): grp for d, grp in prices.groupby("trade_date", sort=False)
    }
    optional_indexed: dict[str, tuple[pd.DataFrame, Any]] = {}
    for name, frame in optional_frames.items():
        sorted_opt = frame.copy()
        if "known_at" in sorted_opt.columns:
            parsed_ok = _parse_known_at_utc(sorted_opt["known_at"])
            if not parsed_ok.isna().any():
                sorted_opt["known_at"] = parsed_ok
        if "trade_date" in sorted_opt.columns:
            sorted_opt["trade_date"] = pd.to_datetime(sorted_opt["trade_date"])
            sorted_opt = sorted_opt.sort_values("trade_date").reset_index(drop=True)
            optional_indexed[name] = (sorted_opt, sorted_opt["trade_date"].to_numpy())
        else:
            optional_indexed[name] = (sorted_opt, None)

    overlay_cfg = policy.vol_target_overlay or {}
    use_vol_overlay = _coerce_bool(overlay_cfg.get("enabled", False))
    use_meta_weights = policy.allocation_mode in {"hrp", "inv_vol"}
    raw_vlb = overlay_cfg.get("vol_lookback", overlay_cfg.get("lookback", 20))
    vol_lookback = max(2, int(raw_vlb)) if isinstance(raw_vlb, (int, float, str)) else 20
    meta_cfg = policy.meta_weighting or {}
    raw_mlb = meta_cfg.get("lookback", 60)
    meta_lookback = max(5, int(raw_mlb)) if isinstance(raw_mlb, (int, float, str)) else 60
    portfolio_nav_history: list[tuple[pd.Timestamp, float]] = []
    sub_nav_history: dict[tuple[str, str], list[tuple[pd.Timestamp, float]]] = {
        key: [] for key in sub_runtimes
    }

    for idx, dt in enumerate(trade_dates):
        day_bars = day_bars_map[dt]
        open_prices = {
            str(r.security_code): float(r.open)
            for r in day_bars.itertuples(index=False)
            if pd.notna(getattr(r, "open", None)) and float(getattr(r, "open")) > 0
        }
        close_prices = {
            str(r.security_code): float(r.close)
            for r in day_bars.itertuples(index=False)
            if pd.notna(getattr(r, "close", None)) and float(getattr(r, "close")) > 0
        }

        # 1. Settle net portfolio account
        account.on_session_start()
        if corporate_actions is not None:
            account.apply_corporate_actions(dt, corporate_actions)
        account.apply_delistings(dt, instruments, open_prices)
        if idx > 0 and pending_rebalance:
            eff_open = _effective_open_prices(account, open_prices)
            nav_open = float(account.cash or 0.0) + sum(
                float(sh) * account.effective_price(c, open_prices)
                for c, sh in account.holdings.items()
            )
            exec_res = execute_rebalance(
                run_id=run_id,
                strategy_id=policy.portfolio_id,
                strategy_version="portfolio",
                intent_id=f"{policy.portfolio_id}_{dt.date().isoformat()}",
                trade_date=dt,
                current_prices=eff_open,
                execution_bars=day_bars,
                target_weights=_target_df_to_weights(pending_target),
                current_holdings=account.holdings,
                cash=float(account.cash or 0.0),
                nav=nav_open,
                scenario=exec_scenario,
                instrument_master=instruments,
                locked_shares=account.locked_shares,
            )
            account.apply_execution(
                exec_res.records,
                exec_res.cash_after,
                exec_res.holdings_after,
                instrument_master=instruments,
            )
            day_nav_row = account.close_day(
                dt,
                close_prices,
                _target_df_to_weights(pending_target),
                exec_res.records,
                exec_res.total_fees,
            )
            if not exec_res.records.empty:
                exec_frames.append(exec_res.records)
        else:
            day_nav_row = account.close_day(
                dt,
                close_prices,
                _target_df_to_weights(pending_target),
                pd.DataFrame(),
                0.0,
            )

        # 2. Settle shadow sub-strategy accounts & evaluate scheduled signals at dt close
        bounded_prices: pd.DataFrame | None = None
        bounded_frames: dict[str, pd.DataFrame] | None = None

        day_sub_targets: dict[tuple[str, str], dict[str, float]] = {}
        day_sub_navs: dict[tuple[str, str], float] = {}
        any_sub_rebalanced = False
        for spec in policy.strategy_weights:
            key = (spec.strategy_id, spec.version)
            strat_fn, runtime = sub_runtimes[key]
            sub_acc = sub_accounts[key]
            sub_acc.on_session_start()
            if corporate_actions is not None:
                sub_acc.apply_corporate_actions(dt, corporate_actions)
            sub_acc.apply_delistings(dt, instruments, open_prices)
            if idx > 0 and sub_pending_rebalance[key]:
                sub_eff_open = _effective_open_prices(sub_acc, open_prices)
                sub_nav_open = float(sub_acc.cash or 0.0) + sum(
                    float(sh) * sub_acc.effective_price(c, open_prices)
                    for c, sh in sub_acc.holdings.items()
                )
                sub_exec = execute_rebalance(
                    run_id=f"{run_id}_{spec.strategy_id}",
                    strategy_id=spec.strategy_id,
                    strategy_version=spec.version,
                    intent_id=f"{spec.strategy_id}_{dt.date().isoformat()}",
                    trade_date=dt,
                    current_prices=sub_eff_open,
                    execution_bars=day_bars,
                    target_weights=_target_df_to_weights(sub_pending_targets[key]),
                    current_holdings=sub_acc.holdings,
                    cash=float(sub_acc.cash or 0.0),
                    nav=sub_nav_open,
                    scenario=exec_scenario,
                    instrument_master=instruments,
                    locked_shares=sub_acc.locked_shares,
                )
                sub_acc.apply_execution(
                    sub_exec.records,
                    sub_exec.cash_after,
                    sub_exec.holdings_after,
                    instrument_master=instruments,
                )
                sub_day_row = sub_acc.close_day(
                    dt,
                    close_prices,
                    _target_df_to_weights(sub_pending_targets[key]),
                    sub_exec.records,
                    sub_exec.total_fees,
                )
            else:
                sub_day_row = sub_acc.close_day(
                    dt,
                    close_prices,
                    _target_df_to_weights(sub_pending_targets[key]),
                    pd.DataFrame(),
                    0.0,
                )
            raw_sub_nav = sub_day_row.get("nav")
            if (
                isinstance(raw_sub_nav, (int, float))
                and math.isfinite(float(raw_sub_nav))
                and float(raw_sub_nav) > 0
            ):
                day_sub_navs[key] = float(raw_sub_nav)
            sub_pending_rebalance[key] = False

            scheduled = _should_rebalance(runtime, dt, sub_last_rebalance[key], calendar=calendar)
            if scheduled:
                next_dt = (
                    trade_dates[idx + 1]
                    if idx + 1 < len(trade_dates)
                    else (dt + pd.offsets.BDay(1))
                )
                effective_from_ts = (
                    next_dt.tz_localize("Asia/Shanghai") + pd.Timedelta(hours=9, minutes=30)
                    if next_dt.tzinfo is None
                    else next_dt.tz_convert("Asia/Shanghai").replace(
                        hour=9, minute=30, second=0, microsecond=0
                    )
                )
                effective_from = effective_from_ts.to_pydatetime()
                cutoff_ts = (
                    dt.tz_localize("Asia/Shanghai") + pd.Timedelta(hours=16)
                    if dt.tzinfo is None
                    else dt.tz_convert("Asia/Shanghai").replace(
                        hour=16, minute=0, second=0, microsecond=0
                    )
                )
                if "known_at" in day_bars.columns and not day_bars.empty:
                    obs_known = _parse_known_at_utc(day_bars["known_at"]).dropna()
                    if not obs_known.empty:
                        cutoff_ts = pd.Timestamp(obs_known.max()).tz_convert("Asia/Shanghai")
                if cutoff_ts >= effective_from_ts:
                    cutoff_ts = effective_from_ts - pd.Timedelta(seconds=1)
                cutoff = cutoff_ts.to_pydatetime()
                cutoff_utc = cutoff_ts.tz_convert("UTC")
                if bounded_prices is None or bounded_frames is None:
                    p_cut = int(price_dates_arr.searchsorted(dt.to_datetime64(), side="right"))
                    bounded_prices = prices.iloc[:p_cut]
                    if "known_at" in bounded_prices.columns and not bounded_prices.empty:
                        prices_known_utc = _parse_known_at_utc(bounded_prices["known_at"])
                        bounded_prices = bounded_prices.loc[prices_known_utc.le(cutoff_utc)]
                    bounded_frames = {"etf_market_daily": bounded_prices}
                    for name, (opt_df, opt_arr) in optional_indexed.items():
                        if opt_arr is not None:
                            o_cut = int(opt_arr.searchsorted(dt.to_datetime64(), side="right"))
                            cur_opt = opt_df.iloc[:o_cut]
                            if "known_at" in cur_opt.columns and not cur_opt.empty:
                                opt_known_utc = _parse_known_at_utc(cur_opt["known_at"])
                                cur_opt = cur_opt.loc[opt_known_utc.le(cutoff_utc)]
                            bounded_frames[name] = cur_opt
                        elif "ex_date" in opt_df.columns:
                            ex_dt = pd.to_datetime(opt_df["ex_date"], errors="coerce")
                            cur_opt = opt_df.loc[ex_dt.le(dt)]
                            if "known_at" in cur_opt.columns and not cur_opt.empty:
                                opt_known_utc = _parse_known_at_utc(cur_opt["known_at"])
                                cur_opt = cur_opt.loc[opt_known_utc.le(cutoff_utc)]
                            bounded_frames[name] = cur_opt
                        elif "effective_from" in opt_df.columns:
                            eff_dt = pd.to_datetime(opt_df["effective_from"], errors="coerce")
                            cur_opt = opt_df.loc[eff_dt.le(dt)]
                            if "known_at" in cur_opt.columns and not cur_opt.empty:
                                opt_known_utc = _parse_known_at_utc(cur_opt["known_at"])
                                cur_opt = cur_opt.loc[opt_known_utc.le(cutoff_utc)]
                            bounded_frames[name] = cur_opt
                        else:
                            cur_opt = opt_df
                            if "known_at" in cur_opt.columns and not cur_opt.empty:
                                opt_known_utc = _parse_known_at_utc(cur_opt["known_at"])
                                cur_opt = cur_opt.loc[opt_known_utc.le(cutoff_utc)]
                            bounded_frames[name] = cur_opt
                sub_last_rebalance[key] = dt
                context = DecisionContext(
                    run_id=f"{run_id}_{spec.strategy_id}",
                    as_of_date=dt.date(),
                    known_cutoff=cutoff,
                    decision_at=cutoff,
                    effective_from=effective_from,
                    mode="backtest",
                    data_snapshot_id=run_id,
                )
                uni_id, uni_frame = sub_universes[key]
                sub_frames = dict(bounded_frames)
                if uni_frame is not None:
                    sub_frames["universe_membership"] = uni_frame
                data_view = StrategyDataView(
                    bounded_prices,
                    instruments,
                    dt,
                    pd.Timestamp(cutoff),
                    _dataset_frames=sub_frames,
                    universe_id=uni_id,
                    price_mode=sub_price_modes[key],
                )
                p_state = sub_acc.state_view(dt, close_prices)
                res = _evaluate_strategy(
                    strat_fn,
                    StrategyRequest(
                        runtime=runtime,
                        context=context,
                        data=data_view,
                        trigger="schedule",
                        portfolio_state=p_state,
                    ),
                )
                if res.status == "READY":
                    valid_intents = res.intents
                    if valid_intents is not None and not valid_intents.empty:
                        validation = validate_intents(
                            valid_intents,
                            runtime=runtime,
                            context=context,
                            instruments=data_view.instrument_master(),
                            cash_target_weight=(
                                res.snapshot.cash_target_weight
                                if res.snapshot is not None
                                else None
                            ),
                            hard_risk_blocks=False,
                        )
                        if not validation.rejected.empty:
                            reasons = validation.reason_codes or tuple(
                                validation.rejected["rule_id"].astype(str).drop_duplicates()
                            )
                            raise ValueError(
                                f"portfolio sub-strategy intent validation rejected "
                                f"{spec.strategy_id}/{spec.version} on {dt.date()}: {reasons}"
                            )
                        valid_intents = validation.valid
                    w_map: dict[str, float] = {}
                    if valid_intents is not None and not valid_intents.empty:
                        for item in valid_intents.itertuples(index=False):
                            c = str(getattr(item, "security_code"))
                            w = float(getattr(item, "target_weight")) * float(
                                getattr(item, "exposure_multiplier", 1.0)
                            )
                            if w > 0:
                                w_map[c] = w_map.get(c, 0.0) + w
                    sub_last_weights[key] = w_map
                    sub_pending_rebalance[key] = True
                    any_sub_rebalanced = True
                    sub_pending_targets[key] = (
                        pd.DataFrame(
                            [
                                {
                                    "trade_date": dt,
                                    "security_code": c,
                                    "target_weight": w,
                                    "exposure_multiplier": 1.0,
                                }
                                for c, w in sorted(w_map.items())
                            ]
                        )
                        if w_map
                        else pd.DataFrame(
                            columns=[
                                "trade_date",
                                "security_code",
                                "target_weight",
                                "exposure_multiplier",
                            ]
                        )
                    )
                # NO_REBALANCE / NO_SIGNAL / EMPTY_SIGNAL hold last target weights
                # (never implicitly liquidate).
            day_sub_targets[key] = sub_last_weights[key]

        realized_ann_vol: float | None = None
        if use_vol_overlay:
            prior_navs = [nav for d, nav in portfolio_nav_history if d < dt]
            if len(prior_navs) >= 3:
                nav_s = pd.Series(prior_navs, dtype=float)
                rets = nav_s.pct_change().dropna().tail(vol_lookback)
                if len(rets) >= 2:
                    vol_val = float(rets.std(ddof=1) * math.sqrt(243.0))
                    if math.isfinite(vol_val) and vol_val > 0.0:
                        realized_ann_vol = vol_val

        strategy_returns_pit: pd.DataFrame | None = None
        if use_meta_weights:
            ret_cols: dict[tuple[str, str], pd.Series] = {}
            for spec in policy.strategy_weights:
                skey = (spec.strategy_id, spec.version)
                prior_sub = [(d, nav) for d, nav in sub_nav_history[skey] if d < dt]
                if len(prior_sub) >= 3:
                    idx_dates = pd.DatetimeIndex([d for d, _ in prior_sub])
                    sub_s = pd.Series([nav for _, nav in prior_sub], index=idx_dates, dtype=float)
                    sub_r = sub_s.pct_change().dropna().tail(meta_lookback)
                    if not sub_r.empty:
                        ret_cols[skey] = sub_r
            if ret_cols:
                strategy_returns_pit = pd.DataFrame(ret_cols).sort_index()

        agg = allocator.aggregate(
            day_sub_targets,
            instrument_master=instruments,
            strategy_returns_pit=strategy_returns_pit,
            realized_ann_vol=realized_ann_vol,
            as_of_date=dt,
        )
        raw_port_nav = day_nav_row.get("nav")
        if (
            isinstance(raw_port_nav, (int, float))
            and math.isfinite(float(raw_port_nav))
            and float(raw_port_nav) > 0
        ):
            portfolio_nav_history.append((dt, float(raw_port_nav)))
        for skey, snav in day_sub_navs.items():
            sub_nav_history[skey].append((dt, snav))
        for code, weight in sorted(agg.target_weights.items()):
            target_records.append(
                {
                    "trade_date": dt,
                    "security_code": code,
                    "target_weight": float(weight),
                    "exposure_multiplier": 1.0,
                    "raw_weight": float(agg.raw_weights.get(code, 0.0)),
                    "status": agg.status,
                }
            )
        for b in agg.breaches:
            breach_records.append(
                {
                    "trade_date": dt,
                    "rule_id": b.rule_id,
                    "scope": b.scope,
                    "observed_weight": float(b.observed_weight),
                    "limit_weight": float(b.limit_weight),
                    "action": b.action,
                }
            )
        prev_target_weights = _target_df_to_weights(pending_target)
        weights_changed = (use_vol_overlay or use_meta_weights) and any(
            abs(float(agg.target_weights.get(c, 0.0)) - float(prev_target_weights.get(c, 0.0)))
            > 1e-9
            for c in (set(agg.target_weights) | set(prev_target_weights))
        )
        if agg.status in {"READY", "CAPPED"} and (any_sub_rebalanced or weights_changed):
            pending_rebalance = True
            pending_target = (
                pd.DataFrame(
                    [
                        {
                            "trade_date": dt,
                            "security_code": code,
                            "target_weight": float(weight),
                            "exposure_multiplier": 1.0,
                        }
                        for code, weight in sorted(agg.target_weights.items())
                    ]
                )
                if agg.target_weights
                else pd.DataFrame(
                    columns=["trade_date", "security_code", "target_weight", "exposure_multiplier"]
                )
            )
        else:
            pending_rebalance = False

    run_dir = resolved_run_dir
    if run_dir.exists():
        raise FileExistsError(f"portfolio backtest run directory already exists: {run_dir}")
    run_dir.mkdir(parents=True, exist_ok=False)

    target_df = (
        pd.DataFrame(target_records)
        if target_records
        else pd.DataFrame(
            columns=[
                "trade_date",
                "security_code",
                "target_weight",
                "exposure_multiplier",
                "raw_weight",
                "status",
            ]
        )
    )
    breach_df = (
        pd.DataFrame(breach_records)
        if breach_records
        else pd.DataFrame(
            columns=["trade_date", "rule_id", "scope", "observed_weight", "limit_weight", "action"]
        )
    )
    exec_df = pd.concat(exec_frames, ignore_index=True) if exec_frames else pd.DataFrame()
    holdings_df = account.holdings_frame()
    cash_df = account.cash_frame()
    pnl_df = account.daily_pnl()
    if not pnl_df.empty:
        assert_accounting_invariants(pnl_df, cash_ledger=cash_df, holdings=holdings_df)

    target_df.to_parquet(run_dir / "portfolio_target.parquet", index=False)
    breach_df.to_parquet(run_dir / "risk_breaches.parquet", index=False)
    exec_df.to_parquet(run_dir / "execution.parquet", index=False)
    holdings_df.to_parquet(run_dir / "holdings.parquet", index=False)
    cash_df.to_parquet(run_dir / "cash.parquet", index=False)
    pnl_df.to_parquet(run_dir / "daily_portfolio_pnl.parquet", index=False)

    final_nav = float(pnl_df["nav"].iloc[-1]) if not pnl_df.empty else initial_capital
    net_fees = (
        float(pd.to_numeric(cash_df["fees"], errors="coerce").fillna(0.0).sum())
        if not cash_df.empty and "fees" in cash_df.columns
        else 0.0
    )
    weighted_independent_fees = 0.0
    for spec in policy.strategy_weights:
        sub_cash = sub_accounts[(spec.strategy_id, spec.version)].cash_frame()
        if not sub_cash.empty and "fees" in sub_cash.columns:
            weighted_independent_fees += spec.weight * float(
                pd.to_numeric(sub_cash["fees"], errors="coerce").fillna(0.0).sum()
            )

    result_payload: dict[str, Any] = {
        "schema_version": "portfolio_backtest_result/1.0",
        "run_id": run_id,
        "portfolio_id": policy.portfolio_id,
        "policy_sha256": _sha256_file(policy_path),
        "price_basis": resolved_basis,
        "start_date": start_str,
        "end_date": end_str,
        "trading_days": len(trade_dates),
        "initial_capital": initial_capital,
        "final_nav": round(final_nav, 4),
        "total_return": round(final_nav / initial_capital - 1.0, 6),
        "net_fees": round(net_fees, 4),
        "weighted_independent_fees": round(weighted_independent_fees, 4),
        "fee_savings": round(weighted_independent_fees - net_fees, 4),
        "breach_count": len(breach_records),
        "status": "PASS",
    }
    _atomic_write_text(
        run_dir / "result.json",
        json.dumps(result_payload, indent=2, sort_keys=True, allow_nan=False) + "\n",
    )
    _atomic_write_text(
        run_dir / "report.md",
        f"# Portfolio Backtest Report: {policy.portfolio_id}\n\n"
        f"- Run ID: `{run_id}`\n"
        f"- Window: `{start_str}` to `{end_str}` ({len(trade_dates)} trading days)\n"
        f"- Price Basis: `{resolved_basis}`\n"
        f"- Final NAV: `{result_payload['final_nav']}` "
        f"(Total Return: `{result_payload['total_return']:.2%}`)\n"
        f"- Net Execution Fees: `{result_payload['net_fees']}` vs "
        f"Weighted Independent Fees: `{result_payload['weighted_independent_fees']}` "
        f"(Fee Savings: `{result_payload['fee_savings']}`)\n"
        f"- Risk Breaches Recorded: `{len(breach_records)}`\n",
    )
    files_manifest = {
        f.name: _sha256_file(f)
        for f in sorted(run_dir.iterdir())
        if f.is_file() and f.name != "manifest.json" and not f.name.startswith(".")
    }
    _atomic_write_text(
        run_dir / "manifest.json",
        json.dumps(
            {
                "schema_version": "portfolio_backtest_manifest/1.0",
                "run_id": run_id,
                "portfolio_id": policy.portfolio_id,
                "files": files_manifest,
            },
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n",
    )
    return {**result_payload, "run_dir": str(run_dir)}
