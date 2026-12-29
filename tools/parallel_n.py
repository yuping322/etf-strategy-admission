"""Dedicated N engineering paper account. Never imports positions from another cohort."""

import os
import shutil
from pathlib import Path

import pandas as pd

from tools.forward import runner as r
from tools.forward.coverage import target

COHORT = "growth_20261229_r1"
BOOK = f"shadow_N_{COHORT}"


def settle(root, work, source, last, day, pin, book):
    r.require(book == BOOK, "wrong N account")
    state = root / "state"
    head = root / "head.json"
    identity = {"book": BOOK, "commit": pin}
    if last:
        previous = r.read(head)
        r.require(previous["identity"] == identity and previous["day"] == last, "wrong receipt")
        r.require(state.is_dir() and previous["files"] == r.inventory(state), "corrupt ledger")
        r.require(day >= last, "would rewind")
        if day == last:
            return "已核验，未重复记账"
    else:
        r.require(not root.exists(), "cannot reset account")
    recovery = r.skipped_days(last, day) if last else []
    bundle = work / "bundle"
    shutil.copytree(source / f"bundle_date={day}", bundle)
    info = r.bundle_info(bundle, day)
    _, configs, _ = r.experiment()
    provider = r.ParquetETFProvider(bundle, require_manifest=True)
    registry = r.discover_installed_strategy_registry(provider.instrument_master())
    check = r.verify_registry_lock(r.LOCK, registry, project_root=r.ROOT)
    r.require(check["status"] == "PASS", "strategy lock mismatch")
    replayed = r.execute(
        "N",
        configs["N"],
        state,
        work / "N",
        provider,
        registry,
        day,
        COHORT,
        r.sha256_json(identity),
    )
    r.require(len(replayed) == 5, "expected portfolio and four component replays")
    receipt = {
        "identity": identity,
        "day": day,
        "recovery": recovery,
        "bundle": info,
        "replayed": replayed,
        "files": r.inventory(state),
    }
    temp = root / "new.json"
    r.dump(temp, receipt)
    temp.replace(head)
    return f"组合和四个子策略回放一致，间隔交易日 {len(recovery)}"


def main():
    day = target(pd.Timestamp.now(tz=r.ZONE))
    pin = os.environ["PIN"]
    result = settle(
        Path("var/parallel_n").resolve(),
        Path("var/work").resolve(),
        Path("var/input/bundles"),
        os.environ["LAST"],
        day,
        pin,
        os.environ["BOOK"],
    )
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        print(
            f"## ETF N · 核心成长 · 并行一代 · {day}\n\n模拟演练 {BOOK} · {pin[:12]} · {result}",
            file=out,
        )
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print(f"day={day}", file=out)


if __name__ == "__main__":
    main()
