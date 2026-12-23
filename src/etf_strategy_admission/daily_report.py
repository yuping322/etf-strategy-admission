"""Backward-compatible facade for local HTML daily paper reporting."""

from __future__ import annotations

from pathlib import Path

from .primitives import atomic_write_text
from .runtime.reporting import daily_report as _rt
from .runtime.reporting.daily_report import (
    _DANGEROUS_HREF_PREFIXES,
    _SAFE_IDENTIFIER_RE,
    _artifact_hashes,
    _ensure_within_root,
    _esc,
    _escape_json,
    _escape_list,
    _frame_sum,
    _frame_table,
    _kv_table,
    _last_number,
    _load_session,
    _nav_history,
    _nav_svg,
    _page,
    _polyline,
    _read_json,
    _safe_href,
    _state_root,
    _status_badge,
    _validate_safe_identifier,
    _write_report_indexes,
)


def render_daily_report(job_manifest: Path, report_root: Path) -> Path:
    prev = _rt.atomic_write_text
    _rt.atomic_write_text = atomic_write_text
    try:
        return _rt.render_daily_report(job_manifest, report_root)
    finally:
        _rt.atomic_write_text = prev


__all__ = [
    "_DANGEROUS_HREF_PREFIXES",
    "_SAFE_IDENTIFIER_RE",
    "_artifact_hashes",
    "_ensure_within_root",
    "_esc",
    "_escape_json",
    "_escape_list",
    "_frame_sum",
    "_frame_table",
    "_kv_table",
    "_last_number",
    "_load_session",
    "_nav_history",
    "_nav_svg",
    "_page",
    "_polyline",
    "_read_json",
    "_safe_href",
    "_state_root",
    "_status_badge",
    "_validate_safe_identifier",
    "_write_report_indexes",
    "atomic_write_text",
    "render_daily_report",
]
