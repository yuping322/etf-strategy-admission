"""Read-only morning check of each routine's tag, branch, job and report."""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

import pandas as pd
import yaml
from verify_paper_day import _load_strict_json, digest, published, trade_day

from etf_strategy_admission.runtime.state.forward import forward_exclusion


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def evidence_counts(root: Path, portfolio: str) -> Counter[str]:
    """Count each settled portfolio plan once, including old releases with optimistic labels."""
    counts: Counter[str] = Counter()
    book = root / "state" / "portfolio" / f"strategy_id={portfolio}"
    for path in sorted(book.glob("trade_date=*/plan_manifest.json")):
        plan = _load_strict_json(path)
        receipt = path.with_name("settlement_manifest.json")
        if not receipt.exists():
            counts["pending"] += 1
            continue
        settlement = _load_strict_json(receipt)
        if settlement.get("plan_manifest_sha256") != digest(path):
            raise ValueError(f"unbound settlement: {path.parent.name}")
        counts[forward_exclusion(plan, settlement) or "eligible"] += 1
        counts["settled"] += 1
    return counts


def summary(counts: Counter[str]) -> str:
    return (
        f"已结算 {counts['settled']} · 前瞻 {counts['eligible']} · "
        f"计划迟到或时间无效 {counts['invalid_or_late_plan']} · "
        f"结算迟到或时间无效 {counts['invalid_or_late_settlement']} · "
        f"缺失补记 {counts['missed']} · 非前瞻账本 {counts['non_forward_book']} · "
        f"受阻 {counts['blocked']} · 待结算 {counts['pending']}"
    )


def check(wf: Path, day: str) -> Counter[str]:
    data = yaml.safe_load(wf.read_text(encoding="utf-8"))
    env = data["env"]
    tag = env["CODE_VERSION_TAG"]
    branch = env["STATE_BRANCH"]
    git(
        "fetch",
        "--quiet",
        "--depth=1",
        "--no-tags",
        "origin",
        f"refs/tags/{tag}:refs/tags/{tag}",
        f"refs/heads/{branch}:refs/remotes/origin/{branch}",
    )
    if git("rev-parse", f"refs/tags/{tag}^{{commit}}") != env["CODE_VERSION_SHA"]:
        raise ValueError("pinned commit differs from tag")
    cfg_path = Path(env["CONFIG_REL"])
    cfg = yaml.safe_load(git("show", f"{tag}:{cfg_path}"))
    policy = yaml.safe_load(git("show", f"{tag}:{cfg_path.parent / cfg['portfolio_policy']}"))
    required = {s["strategy_id"] for s in cfg["strategies"] if s["enabled"] and s["required"]}
    with tempfile.TemporaryDirectory() as dest:
        git("worktree", "add", "--quiet", "--detach", dest, f"origin/{branch}")
        try:
            if not published(Path(dest), day, policy["portfolio_id"], required):
                raise ValueError(f"missing PASS report for {day}")
            return evidence_counts(Path(dest), policy["portfolio_id"])
        finally:
            git("worktree", "remove", "--force", dest)


def main() -> None:
    # Resolve as of yesterday after close, even when the runner starts late.
    now = pd.Timestamp.now(tz="Asia/Shanghai")
    day = trade_day(os.getenv("TARGET_DATE") or "auto", now.normalize() - pd.Timedelta(minutes=1))
    files = sorted(Path(".github/workflows").glob("paper-combo-*.yml"))
    expected = {str(p) for p in Path("config").glob("daily_paper_combo_*.yaml")}
    actual = [yaml.safe_load(p.read_text(encoding="utf-8"))["env"]["CONFIG_REL"] for p in files]
    if not files or set(actual) != expected or len(files) != len(expected):
        raise SystemExit("Mismatch between combo configs and scheduled workflows")
    failures = 0
    total: Counter[str] = Counter()
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as out:
        print(f"## ETF paper · {day}", file=out)
        print("PASS 表示指定日报完整。前瞻统计覆盖各组合当前账本，每笔只列首个排除原因。", file=out)
        for wf in files:
            try:
                counts = check(wf, day)
                total.update(counts)
                print(f"- {wf.stem} · PASS · {summary(counts)}", file=out)
            except Exception as exc:
                failures += 1
                print(f"::error::{wf.stem} {exc}")
                print(f"- {wf.stem} · FAILED", file=out)
        print(f"\n已核验 {len(files) - failures}/{len(files)} · {summary(total)}", file=out)
        print(f"Checked {len(files) - failures}/{len(files)} · {summary(total)}")
    if failures:
        raise SystemExit(f"{failures} paper checks failed for {day}")


if __name__ == "__main__":
    main()
