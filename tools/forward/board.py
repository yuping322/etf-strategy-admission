"""Display only verified review outputs."""

from .coverage import read


def percent(v):
    return "暂无" if v is None else f"{v * 100:.2f}%"


def render(out):
    report = read(out / "review.json")
    formal = report["mode"] == "automated"
    lines = [
        "# N/P 自动前瞻复评" if formal else "# N/P 工程演练复评",
        "",
        f"批次 `{report['cohort']}`　截至 {report['head']['day']} 计划日",
        "",
        "已登记的模拟前瞻。完整账含无效日，送审条件单独判断。"
        if formal
        else "工程观察。下表展示完整模拟账，不能计作合格前瞻或实盘收益。",
        "",
        "| 账户 | 已结算 | 合格 | 连续 | 扣费后收益 | 最大回撤 | 金额成交率 | 待补有效日 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for book, x in report["books"].items():
        lines.append(
            f"| {book} | {x['settled']} | {x['valid']} | {x['consecutive']} | "
            f"{percent(x['full_net'])} | {percent(x['drawdown'])} | "
            f"{percent(x['amount_fill'])} | {x['remaining']} |"
        )
    lines.extend(
        ["", f"两边共同有效 {report['paired']} 日，未解决事故 {len(report['open_incidents'])} 项。"]
    )
    lines.extend(
        [
            "",
            f"共同有效日中，目标不同 {report['paired_target_days']} 天，"
            f"成交不同 {report['paired_fill_days']} 天，"
            f"持仓不同 {report['paired_holding_days']} 天。"
            f"目标分歧共 {report['paired_target_episodes']} 段。",
            "",
            "| 账户 | 合格 / 到期 | 近 20 日 | 近 60 日 | 数据有效率 | 最长水下期 | 滑点加倍收益 |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for book, x in report["books"].items():
        short, medium = (x["windows"][n] for n in ("20", "60"))
        depth = x["longest_underwater"]
        lines.append(
            f"| {book} | {x['valid']}/{x['due']} | {short['valid']}/{short['due']} | "
            f"{medium['valid']}/{medium['due']} | {percent(x['data_validity'])} | "
            f"{depth if depth is not None else '暂无'} | {percent(x['double_slippage_net'])} |"
        )
    lines.extend(["", "滑点加倍按完整账的原成交量静态估算。窗口按已到期执行日统计。"])
    if "largest_contributor" in report:
        lines.extend(
            [
                "",
                f"完整账 N 减 P 的累计损益差为 {report['engineering_gap']:+,.2f} 元。"
                f"扣除绝对贡献最大的 {report['largest_contributor']} 后，"
                f"剩余 {report['without_largest']:+,.2f} 元。"
                "此处是持仓归因，未模拟剔除标的后重新交易。",
            ]
        )
    lines.extend(
        [
            "",
            ("达到送审条件，等待复核。" if report["send_for_review"] else "尚未达到送审条件。")
            if formal
            else "本次不作升级判断。请先核对成员证据和数据时效。",
            "",
            "[每日对照](pair.csv) · [N 损益归因](N_attribution.csv) · "
            "[P 损益归因](P_attribution.csv)",
        ]
    )
    (out / "board.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
