"""Read-only review before an isolated personal upgrade or paired enrollment."""

import argparse
import json
from pathlib import Path

import pandas as pd

from .evidence import experiment, require
from .qualification import inspect_source


def assess(audit: Path, source: Path, out: Path, pnl: Path) -> dict:
    coverage = pd.read_csv(audit / "coverage.csv")
    history = coverage.loc[coverage.book.eq("personal") & coverage.due.eq(True)].copy()
    require(
        not history.empty and history.execution_date.is_unique,
        "missing or duplicate personal sessions",
    )
    baselines = pd.read_csv(audit / "personal_baselines.csv", keep_default_na=False)
    require(not baselines.empty and baselines.freeze_id.is_unique, "missing or duplicate freezes")
    original = pd.read_parquet(pnl)
    original["execution_date"] = pd.to_datetime(original.trade_date).dt.strftime("%Y-%m-%d")
    require(
        original.strategy_id.eq("etf_momentum_return").all()
        and original.strategy_version.eq("v2").all(),
        "wrong book",
    )
    require(
        set(history.execution_date) == set(original.execution_date), "different session windows"
    )
    history = history.merge(
        original[["execution_date", "valid_forward_session", "net_return"]].rename(
            columns={"valid_forward_session": "recorded", "net_return": "original_return"}
        ),
        on="execution_date",
        validate="one_to_one",
    )
    require(
        history.net_return.sub(history.original_return).abs().le(1e-10).fillna(False).all(),
        "pnl mismatch",
    )
    for field in ("technical_pass", "valid_forward_session", "recorded", "settled", "chain_ok"):
        require(history[field].isin([True, False]).all(), f"unknown {field}")
    diff = history.loc[history.recorded != history.technical_pass]
    spec, _, members = experiment()
    checks = []
    for key, digest in members.items():
        folder = source.joinpath(*key)
        error = ""
        try:
            require(folder.resolve().is_relative_to(source.resolve()), "source outside root")
            inspect_source(folder, key, digest, spec["observed_through"])
        except (KeyError, ValueError, TypeError, OSError) as exc:
            error = str(exc)
        checks.append(
            dict(
                strategy_id=key[0],
                version=key[1],
                profile_id=key[2],
                profile_sha256=digest,
                source_ok=not error,
                issue=error,
            )
        )
    result = dict(
        due=len(history),
        recorded=int(history.recorded.sum()),
        qualified_by_audit=int(history.valid_forward_session.sum()),
        technical=int(history.technical_pass.sum()),
        disagreements=len(diff),
        disputed_dates=diff.execution_date.tolist(),
        historical_baseline_issues=int(baselines.issues.ne("").sum()),
        personal_history="blocked"
        if len(diff)
        or baselines.issues.ne("").any()
        or not (history.chain_ok.all() and history.settled.all())
        else "review_only",
        np_verified_sources=sum(row["source_ok"] for row in checks),
        np_required=len(members),
        np_enrollment="ready_for_registration"
        if checks and all(row["source_ok"] for row in checks)
        else "blocked",
    )
    out.mkdir(parents=True, exist_ok=False)
    diff[
        [
            "execution_date",
            "deadline",
            "recorded",
            "valid_forward_session",
            "technical_pass",
            "reason",
            "release",
        ]
    ].to_csv(out / "disputes.csv", index=False)
    pd.DataFrame(checks).to_csv(out / "required_sources.csv", index=False)
    (out / "review.json").write_text(
        json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("audit", "source", "out", "pnl"):
        parser.add_argument("--" + option, type=Path, required=True)
    result = assess(**vars(parser.parse_args()))
    print(json.dumps(result, allow_nan=False))
    if "blocked" in (result["personal_history"], result["np_enrollment"]):
        raise SystemExit(2)
