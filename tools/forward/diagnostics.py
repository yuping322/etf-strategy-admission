"""Diagnostics from reconciled settlement artifacts. Scenarios never feed accounting."""

from __future__ import annotations

import pandas as pd
import yaml


def longest(mask):
    groups = (~mask).cumsum()
    return int(mask.groupby(groups).sum().max()) if len(mask) else 0


def windows(valid, due):
    arrived = valid[due]
    return {
        "longest_valid": longest(arrived),
        "windows": {
            str(n): {"valid": int(arrived.tail(n).sum()), "due": min(n, len(arrived))}
            for n in (20, 60)
        },
    }


def settlement(folder, holdings, trades, instruments):
    targets = pd.read_parquet(folder / "target_portfolio_intent.parquet")
    weights = dict(zip(holdings.security_code, holdings.actual_weight, strict=True))
    buckets = {}
    shock = 0.0
    unknown = []
    for code, weight in weights.items():
        meta = instruments.get(code, {})
        name = meta.get("macro_bucket", "UNKNOWN")
        buckets[name] = buckets.get(name, 0) + weight
        duration = meta.get("duration_years")
        if duration is not None:
            shock -= 0.008 * duration * weight
        elif "BOND" in name or name == "UNKNOWN":
            unknown.append(code)
    return {
        "target": sorted(
            (r.security_code, round(r.target_weight, 10))
            for r in targets.itertuples()
            if r.target_weight
        ),
        "filled": sorted(
            (r.security_code, r.side, r.filled_shares)
            for r in trades.itertuples()
            if r.filled_shares
        ),
        "positions": sorted((r.security_code, r.shares) for r in holdings.itertuples() if r.shares),
        "bucket_weights": buckets,
        "rate_80bp_known_duration": shock,
        "unmapped_or_missing_duration": sorted(unknown),
    }


def compare(pairs, facts):
    for key in ("target", "filled", "positions"):
        pairs[key + "_diff"] = [
            facts["N"][e][key] != facts["P"][e][key]
            if e in facts["N"] and e in facts["P"]
            else None
            for e in pairs.execution_date
        ]
    mask = pairs.paired & pairs.target_diff.eq(True)
    return {
        "paired_target_days": int(mask.sum()),
        "paired_target_episodes": int((mask & ~mask.shift(fill_value=False)).sum()),
        "paired_fill_days": int((pairs.paired & pairs.filled_diff.eq(True)).sum()),
        "paired_holding_days": int((pairs.paired & pairs.positions_diff.eq(True)).sum()),
    }


def by_bucket(diff, path, out):
    instruments = yaml.safe_load(path.read_text(encoding="utf-8"))["instruments"]
    detail = diff.drop(columns="residual").T
    detail.index = [instruments.get(c, {}).get("macro_bucket", "UNKNOWN") for c in detail.index]
    groups = detail.groupby(level=0).sum().T
    groups.to_csv(out / "bucket_difference.csv")
    total = float(groups.sum().sum())
    return {name: float(total - values.sum()) for name, values in groups.items()}
