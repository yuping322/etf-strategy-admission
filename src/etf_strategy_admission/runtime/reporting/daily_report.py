"""Pure local HTML renderer rebuilt from immutable forward artifacts."""

from __future__ import annotations

import html
import json
import re
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ...artifacts import sha256_file, write_json
from ...core.io import load_strict_json
from ...primitives import atomic_write_text

_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DANGEROUS_HREF_PREFIXES = ("javascript:", "vbscript:", "data:")


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _safe_href(raw: Any) -> str:
    text = str(raw).strip()
    lowered = text.lower()
    if any(lowered.startswith(prefix) for prefix in _DANGEROUS_HREF_PREFIXES):
        return "#"
    return _esc(text)


def _validate_safe_identifier(value: Any, field_name: str) -> str:
    text = str(value)
    if (
        not text
        or "/" in text
        or "\\" in text
        or ".." in text
        or "\x00" in text
        or not _SAFE_IDENTIFIER_RE.fullmatch(text)
    ):
        raise ValueError(f"invalid {field_name} identifier for report path: {text!r}")
    return text


def _ensure_within_root(root: Path, candidate: Path, label: str) -> Path:
    root_resolved = root.resolve()
    candidate_resolved = candidate.resolve()
    if not candidate_resolved.is_relative_to(root_resolved):
        raise ValueError(f"{label} escapes report root: {candidate}")
    return candidate_resolved


def render_daily_report(job_manifest: Path, report_root: Path) -> Path:
    report_root_resolved = report_root.resolve()
    report_root_resolved.mkdir(parents=True, exist_ok=True)
    manifest = _read_json(job_manifest)
    date = _validate_safe_identifier(manifest.get("trade_date", "unknown"), "trade_date")
    target = _ensure_within_root(
        report_root_resolved, report_root_resolved / f"date={date}", "report date directory"
    )
    target.mkdir(parents=True, exist_ok=True)
    report_manifest_path = _ensure_within_root(
        report_root_resolved, target / "manifest.json", "report manifest"
    )
    job_sha = sha256_file(job_manifest)
    if report_manifest_path.exists():
        existing = _read_json(report_manifest_path)
        existing_job = str(existing.get("job_manifest_sha256", ""))
        if existing_job and existing_job != job_sha:
            # A release or bundle change creates a new immutable job for the
            # same trade date. Keep the old date report intact and publish the
            # new report under a deterministic job-qualified directory.
            job_id = _validate_safe_identifier(manifest.get("job_id", "unknown"), "job_id")
            target = _ensure_within_root(
                report_root_resolved,
                report_root_resolved / f"date={date}__job_id={job_id}",
                "job report directory",
            )
            target.mkdir(parents=True, exist_ok=True)
            report_manifest_path = _ensure_within_root(
                report_root_resolved, target / "manifest.json", "report manifest"
            )

    state_root = _state_root(job_manifest)
    rows = list(manifest.get("strategies", []))
    strategy_pages: list[tuple[str, str]] = []
    report_artifacts: list[dict[str, str]] = []
    summary_rows: list[str] = []
    for row in rows:
        sid_raw = _validate_safe_identifier(row.get("strategy_id", "unknown"), "strategy_id")
        sid = _esc(sid_raw)
        session = Path(str(row["artifact_path"])) if row.get("artifact_path") else None
        artifacts = _load_session(session)
        settlement_session = (
            Path(str(row["settlement_artifact_path"]))
            if row.get("settlement_artifact_path")
            else None
        )
        if settlement_session is not None and settlement_session != session:
            settled = _load_session(settlement_session)
            for key in ("settlement", "execution", "holdings", "cash", "daily_pnl"):
                artifacts[key] = settled.get(key, artifacts.get(key))
        history = _nav_history(state_root, sid_raw)
        nav = _last_number(artifacts.get("daily_pnl"), "nav", row.get("nav"))
        daily_pnl = row.get("daily_pnl")
        if daily_pnl is None:
            _nav_open = _last_number(artifacts.get("daily_pnl"), "nav_open")
            _nav_close = _last_number(artifacts.get("daily_pnl"), "nav_close", nav)
            if _nav_open is not None and _nav_close is not None:
                daily_pnl = _nav_close - _nav_open
        cash = _last_number(artifacts.get("cash"), "cash", row.get("cash"))
        holdings = artifacts.get("holdings", pd.DataFrame())
        execution = artifacts.get("execution", pd.DataFrame())
        fees = row.get(
            "fees",
            _frame_sum(execution, "commission", "exchange_fee", "tax", "premium_discount_cost"),
        )
        slippage = row.get("slippage", _frame_sum(execution, "slippage_cost"))
        fill_ratio = row.get("fill_ratio", _last_number(artifacts.get("daily_pnl"), "fill_ratio"))
        drift = row.get(
            "target_drift", _last_number(artifacts.get("daily_pnl"), "actual_target_drift")
        )
        blocks = list(row.get("blocks", []))
        plan = artifacts.get("plan", {})
        status = str(row.get("status", "UNKNOWN"))
        metrics = {
            "NAV": nav,
            "Daily PnL": daily_pnl,
            "Cash": cash,
            "Fees": fees,
            "Slippage": slippage,
            "Fill ratio": fill_ratio,
            "Target drift": drift,
            "Positions": (
                int(
                    (
                        pd.to_numeric(holdings["shares"], errors="coerce").fillna(0.0) > 1e-12
                    ).sum()
                )
                if isinstance(holdings, pd.DataFrame) and "shares" in holdings.columns
                else (int(len(holdings)) if isinstance(holdings, pd.DataFrame) else 0)
            ),
            "Action": plan.get("action", row.get("action", "")),
            "Next execution": plan.get("expected_execution_date", ""),
        }
        body = (
            f"<h1>{sid}</h1>{_status_badge(status)}"
            f"<p>Blocks: {_escape_list(blocks)}</p>"
            f"<h2>NAV / Drawdown</h2>{_nav_svg(history)}"
            f"<h2>Account</h2>{_kv_table(metrics)}"
            f"<h2>TargetPortfolioIntent</h2>{_frame_table(artifacts.get('target'))}"
            f"<h2>Planned target difference</h2>{_frame_table(artifacts.get('planned_orders'))}"
            f"<h2>Executions / rejects / partial fills</h2>{_frame_table(execution)}"
            f"<h2>Holdings</h2>{_frame_table(holdings)}"
            f"<h2>Cash ledger</h2>{_frame_table(artifacts.get('cash'))}"
            f"<h2>DailyPnL</h2>{_frame_table(artifacts.get('daily_pnl'))}"
            f"<h2>Health and hard blocks</h2><pre>{_escape_json(row)}</pre>"
            + (
                "<p>Immutable session: "
                f'<a href="{_safe_href(session)}">{_esc(session)}</a></p>'
                if session is not None
                else ""
            )
        )
        page = _ensure_within_root(
            report_root_resolved, target / f"strategy_id={sid_raw}.html", "strategy report page"
        )
        _ensure_within_root(target, page, "strategy report page")
        atomic_write_text(page, _page(f"ETF Paper · {sid_raw} · {date}", body))
        strategy_pages.append((sid_raw, page.name))
        summary_rows.append(
            "<tr>"
            f'<td><a href="{_safe_href(page.name)}">{sid}</a></td>'
            f"<td>{_esc(row.get('version', ''))}</td>"
            f"<td>{_status_badge(status)}</td>"
            f"<td>{_esc(nav if nav is not None else '—')}</td>"
            f"<td>{_esc(daily_pnl if daily_pnl is not None else '—')}</td>"
            f"<td>{_escape_list(blocks)}</td></tr>"
        )
        if session is not None and session.exists():
            report_artifacts.extend(_artifact_hashes(session))
        if settlement_session is not None and settlement_session != session:
            report_artifacts.extend(_artifact_hashes(settlement_session))

    portfolio_html = ""
    portfolio = manifest.get("portfolio")
    if isinstance(portfolio, dict) and portfolio:
        p_id = _validate_safe_identifier(
            portfolio.get("portfolio_id", "portfolio"), "portfolio_id"
        )
        p_status = str(portfolio.get("status", "UNKNOWN"))
        p_page_name = f"portfolio_id={p_id}.html"
        p_page = _ensure_within_root(
            report_root_resolved, target / p_page_name, "portfolio report page"
        )
        _ensure_within_root(target, p_page, "portfolio report page")
        p_metrics = {
            "Portfolio ID": p_id,
            "Status": p_status,
            "Action": portfolio.get("action", ""),
            "NAV": portfolio.get("nav"),
            "Daily PnL": portfolio.get("daily_pnl"),
            "Cash": portfolio.get("cash"),
            "Cash Weight": portfolio.get("cash_weight"),
            "Fees": portfolio.get("fees"),
            "Risk Breaches": len(portfolio.get("breaches") or []),
        }
        target_weights = portfolio.get("target_weights") or {}
        attr_map = (
            portfolio.get("post_cap_attribution_by_code")
            or portfolio.get("attribution_by_code")
            or {}
        )
        tw_rows = "".join(
            f"<tr><td>{_esc(code)}</td><td>{float(weight):.4f}</td>"
            f"<td>{_esc(json.dumps(attr_map.get(code, {}), ensure_ascii=False, allow_nan=False))}"
            "</td></tr>"
            for code, weight in sorted(target_weights.items())
        )
        tw_table = (
            "<table><thead><tr><th>Security</th><th>Net Target Weight</th>"
            f"<th>Strategy Attribution</th></tr></thead><tbody>{tw_rows}</tbody></table>"
            if tw_rows
            else "<p>No target positions (100% cash).</p>"
        )
        breaches = portfolio.get("breaches") or []
        breach_html = (
            f"<h3>Risk Breaches ({len(breaches)})</h3><pre>{_escape_json(breaches)}</pre>"
            if breaches
            else ""
        )
        portfolio_html = (
            f"<h2>Portfolio Summary</h2>"
            f'<p><a href="{_safe_href(p_page_name)}">'
            f"Open Portfolio Detail ({_esc(p_id)})</a></p>"
            f"{_kv_table(p_metrics)}"
            f"<h3>Net Target Weights</h3>{tw_table}{breach_html}"
        )
        p_frames = [
            pd.read_parquet(fp)
            for fp in sorted(
                (state_root / "portfolio" / f"strategy_id={p_id}").glob(
                    "trade_date=*/daily_portfolio_pnl.parquet"
                )
            )
        ]
        p_history = (
            pd.concat(p_frames, ignore_index=True).sort_values("trade_date", kind="mergesort")
            if p_frames
            else pd.DataFrame()
        )
        p_session = (
            Path(str(portfolio["artifact_path"])) if portfolio.get("artifact_path") else None
        )
        p_artifacts = _load_session(p_session)
        p_settlement_session = (
            Path(str(portfolio["settlement_artifact_path"]))
            if portfolio.get("settlement_artifact_path")
            else None
        )
        if p_settlement_session is not None and p_settlement_session != p_session:
            p_settled = _load_session(p_settlement_session)
            for key in ("settlement", "execution", "holdings", "cash", "daily_pnl"):
                p_artifacts[key] = p_settled.get(key, p_artifacts.get(key))
        if p_session is not None and p_session.exists():
            report_artifacts.extend(_artifact_hashes(p_session))
        if p_settlement_session is not None and p_settlement_session != p_session:
            if p_settlement_session.exists():
                report_artifacts.extend(_artifact_hashes(p_settlement_session))
        p_body = (
            f'<p><a href="index.html">Back to {_esc(date)}</a></p>'
            f"<h1>Portfolio {_esc(p_id)} · {_esc(date)}</h1>"
            f"<p>{_status_badge(p_status)}</p>"
            f"<h2>Portfolio Summary</h2>{_kv_table(p_metrics)}"
            f"<h2>NAV / Drawdown</h2>{_nav_svg(p_history)}"
            f"<h2>Net Target Weights &amp; Attribution</h2>{tw_table}{breach_html}"
            f"<h2>Net Execution</h2>{_frame_table(p_artifacts.get('execution'))}"
            f"<h2>Portfolio Holdings</h2>{_frame_table(p_artifacts.get('holdings'))}"
            f"<h2>Portfolio Cash</h2>{_frame_table(p_artifacts.get('cash'))}"
        )
        atomic_write_text(p_page, _page(f"ETF Portfolio · {p_id} · {date}", p_body))

    body = (
        "<h1>ETF Daily Paper Trading</h1>"
        f"<p>Date: <b>{_esc(date)}</b> · Overall: "
        f"{_status_badge(str(manifest.get('status', 'UNKNOWN')))}</p>"
        f"<p>Reason: {_esc(manifest.get('reason', '—'))}</p>"
        f"<p>Data latest: {_esc(manifest.get('data_latest_date', ''))} · "
        f"Bundle: <code>{_esc(manifest.get('bundle_sha256', ''))}</code></p>"
        f"<p>Release: <code>{_esc(manifest.get('release_id', ''))}</code> · "
        f"<code>{_esc(manifest.get('release_sha256', ''))}</code></p>"
        + portfolio_html
        + "<h2>Strategies</h2><table><thead><tr><th>Strategy</th><th>Version</th>"
        "<th>Status</th><th>NAV</th>"
        f"<th>Daily PnL</th><th>Blocks</th></tr></thead>"
        f"<tbody>{''.join(summary_rows)}</tbody></table>"
        "<p>Job artifact: "
        f'<a href="{_safe_href(job_manifest)}">{_esc(job_manifest)}</a></p>'
    )
    index = _ensure_within_root(report_root_resolved, target / "index.html", "report index")
    atomic_write_text(index, _page(f"ETF Daily Paper · {date}", body))
    report_manifest = {
        "schema_version": "daily_paper_report/2.0",
        "trade_date": date,
        "status": manifest.get("status", "UNKNOWN"),
        "bundle_sha256": manifest.get("bundle_sha256", ""),
        "release_id": manifest.get("release_id", ""),
        "release_sha256": manifest.get("release_sha256", ""),
        "job_manifest": str(job_manifest),
        "job_manifest_sha256": job_sha,
        "index": str(index),
        "index_sha256": sha256_file(index),
        "strategies": [name for _, name in strategy_pages],
        "artifacts": report_artifacts,
    }
    write_json(report_manifest_path, report_manifest)
    _write_report_indexes(report_root_resolved, target)
    return index


def _load_session(session: Path | None) -> dict[str, Any]:
    if session is None or not session.exists():
        return {}
    result: dict[str, Any] = {}
    for key, filename in (
        ("plan", "plan_manifest.json"),
        ("settlement", "settlement_manifest.json"),
    ):
        path = session / filename
        if path.exists():
            result[key] = _read_json(path)
    target_name = (
        "target_portfolio_intent.parquet"
        if result.get("plan", {}).get("action") == "REBALANCE"
        else "carried_target_portfolio_intent.parquet"
    )
    for key, filename in (
        ("target", target_name),
        ("planned_orders", "planned_orders.parquet"),
        ("execution", "execution.parquet"),
        ("holdings", "holdings.parquet"),
        ("cash", "cash.parquet"),
        ("daily_pnl", "daily_portfolio_pnl.parquet"),
    ):
        path = session / filename
        result[key] = pd.read_parquet(path) if path.exists() else pd.DataFrame()
    return result


def _state_root(job_manifest: Path) -> Path:
    return job_manifest.resolve().parents[2]


def _nav_history(state_root: Path, strategy_id: str) -> pd.DataFrame:
    rows: list[pd.DataFrame] = []
    root = state_root / "paper" / f"strategy_id={strategy_id}"
    for path in sorted(root.glob("trade_date=*/daily_portfolio_pnl.parquet")):
        rows.append(pd.read_parquet(path))
    if not rows:
        return pd.DataFrame(columns=["trade_date", "nav"])
    return pd.concat(rows, ignore_index=True).sort_values("trade_date", kind="mergesort")


def _nav_svg(history: pd.DataFrame) -> str:
    if history.empty or "nav" not in history:
        return '<p class="muted">Not settled yet.</p>'
    values = pd.to_numeric(history["nav"], errors="coerce")
    values = values.loc[values.notna() & np.isfinite(values.to_numpy(dtype=float))]
    if values.empty:
        return '<p class="muted">NAV unavailable.</p>'
    nav = values.to_numpy(dtype=float)
    peak = pd.Series(nav).cummax().clip(lower=1.0).to_numpy()
    drawdown = nav / peak - 1.0
    nav_points = _polyline(nav, 10, 10, 680, 100)
    dd_points = _polyline(drawdown, 10, 130, 680, 80)
    return (
        '<svg viewBox="0 0 700 230" role="img" aria-label="NAV and drawdown">'
        '<text x="10" y="15">NAV</text>'
        f'<polyline points="{nav_points}" fill="none" stroke="#2563eb" stroke-width="3"/>'
        '<text x="10" y="135">Drawdown</text>'
        f'<polyline points="{dd_points}" fill="none" stroke="#dc2626" stroke-width="2"/>'
        "</svg>"
    )


def _polyline(values: Any, x: float, y: float, width: float, height: float) -> str:
    series = [float(value) for value in values]
    low, high = min(series), max(series)
    span = high - low or 1.0
    step = width / max(len(series) - 1, 1)
    return " ".join(
        f"{x + index * step:.2f},{y + height - (value - low) / span * height:.2f}"
        for index, value in enumerate(series)
    )


def _frame_table(value: Any) -> str:
    if not isinstance(value, pd.DataFrame) or value.empty:
        return '<p class="muted">No rows.</p>'
    frame = value.copy()
    columns = list(frame.columns)
    header = "".join(f"<th>{_esc(column)}</th>" for column in columns)
    rows = "".join(
        "<tr>"
        + "".join(f"<td>{_esc(row[column])}</td>" for column in columns)
        + "</tr>"
        for _, row in frame.iterrows()
    )
    return (
        '<div class="scroll"><table><thead><tr>'
        f"{header}</tr></thead><tbody>{rows}</tbody></table></div>"
    )


def _kv_table(values: dict[str, Any]) -> str:
    rows = "".join(
        "<tr>"
        f"<th>{_esc(key)}</th>"
        f"<td>{_esc(value if value is not None else '—')}</td></tr>"
        for key, value in values.items()
    )
    return f'<table class="kv">{rows}</table>'


def _last_number(frame: Any, column: str, fallback: Any = None) -> float | Any:
    if not isinstance(frame, pd.DataFrame) or frame.empty or column not in frame:
        return fallback
    value = pd.to_numeric(frame[column], errors="coerce").dropna()
    return float(value.iloc[-1]) if not value.empty else fallback


def _frame_sum(frame: Any, *columns: str) -> float:
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return 0.0
    total = 0.0
    for column in columns:
        if column in frame:
            total += float(pd.to_numeric(frame[column], errors="coerce").sum())
    return total


def _artifact_hashes(session: Path) -> list[dict[str, str]]:
    return [
        {"path": str(path), "sha256": sha256_file(path)}
        for path in sorted(session.iterdir())
        if path.is_file()
    ]


def _write_report_indexes(report_root: Path, target: Path) -> None:
    all_dates = sorted(report_root.glob("date=*/index.html"))
    links = "".join(
        f'<li><a href="{_esc(p.parent.name)}/index.html">'
        f"{_esc(p.parent.name.removeprefix('date='))}</a></li>"
        for p in all_dates
    )
    root_index = _ensure_within_root(report_root, report_root / "index.html", "root report index")
    atomic_write_text(
        root_index,
        _page("ETF Paper Reports", f"<h1>ETF Paper Reports</h1><ul>{links}</ul>"),
    )
    latest_index = _ensure_within_root(
        report_root, report_root / "latest.html", "latest report redirect"
    )
    target_name_escaped = _esc(target.name)
    atomic_write_text(
        latest_index,
        _page(
            "Latest ETF Paper Report",
            f'<meta http-equiv="refresh" content="0; url={target_name_escaped}/index.html">'
            f'<p><a href="{target_name_escaped}/index.html">Open latest report</a></p>',
        ),
    )


def _status_badge(status: str) -> str:
    css_token = re.sub(r"[^a-z0-9_-]+", "_", str(status).lower()).strip("_") or "unknown"
    return f'<span class="status {_esc(css_token)}">{_esc(status)}</span>'


def _escape_list(values: list[Any]) -> str:
    return "<br>".join(_esc(value) for value in values) or "—"


def _escape_json(value: Any) -> str:
    return _esc(json.dumps(value, indent=2, ensure_ascii=False, default=str, allow_nan=False))


def _read_json(path: Path) -> dict[str, Any]:
    return load_strict_json(path)


def _page(title: str, body: str) -> str:
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width">'
        f"<title>{_esc(title)}</title>"
        "<style>body{font:15px system-ui,sans-serif;max-width:1200px;"
        "margin:2rem auto;padding:0 1rem;color:#172033}"
        "table{border-collapse:collapse;width:100%}th,td{border:1px solid #ccd3df;"
        "padding:.45rem;text-align:left}"
        "th{background:#eef2f8}.kv{max-width:700px}.scroll{overflow:auto}.muted{color:#667085}"
        "code,pre{background:#f5f7fa;padding:.2rem}pre{overflow:auto}.status{font-weight:700;"
        "padding:.15rem .4rem;border-radius:.3rem;background:#e5e7eb}"
        ".pass{background:#dcfce7}.partial,.blocked_data,.blocked_signal{background:#fef3c7}."
        "failed,.data_blocked,.blocked_accounting{background:#fee2e2}"
        "svg{width:100%;height:auto;background:#f7f9fc}</style></head>"
        f"<body>{body}</body></html>"
    )
