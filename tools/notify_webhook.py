#!/usr/bin/env python3
"""Zero-dependency webhook notifier for ETF daily forward jobs (WP4).

Supports DingTalk (`dingding`, default, with optional HMAC-SHA256 signing),
Feishu (`feishu`), WeCom (`wecom`), Telegram (`telegram`), and `generic_json`.
Uses only the Python standard library; never exposes webhook URLs or tokens in logs.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant is not allowed: {token}")

SUPPORTED_WEBHOOK_TYPES = frozenset({"dingding", "feishu", "wecom", "telegram", "generic_json"})
_SECRET_URL_RE = re.compile(
    r"https?://[^\s\"'<>]*(?:token|key|hook|bot|secret|sign|webhook|passwd|password|auth)[^\s\"'<>]*",
    flags=re.IGNORECASE,
)
_SECRET_BEARER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")
_SECRET_KV_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])([\"']?(?:[A-Za-z0-9_.-]*[_.-])?"
    r"(?:access_token|api_key|webhook_url|webhook|secret|token|sign|passwd|password|authorization)"
    r"[\"']?\s*[=:]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s&,;}\]\)\"']+)"
)
_SECRET_CLI_RE = re.compile(
    r"(?i)(--(?:secret|token|webhook(?:-url)?|api-key))\s+(?:\"[^\"]*\"|'[^']*'|[^\s\"']+)"
)


def redact_secrets(text: str) -> str:
    """Mask webhook URLs, tokens, env assignments, and signing secrets before logging or sending."""
    masked = _SECRET_URL_RE.sub("[REDACTED_URL]", text)
    masked = _SECRET_BEARER_RE.sub(r"\1 [REDACTED]", masked)
    masked = _SECRET_KV_RE.sub(r"\1[REDACTED]", masked)
    masked = _SECRET_CLI_RE.sub(r"\1 [REDACTED]", masked)
    return masked


def _validate_webhook_url(webhook_url: str) -> None:
    parsed = urllib.parse.urlparse(webhook_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("unsupported webhook URL: must be a valid http(s) URL")


def build_dingtalk_sign_params(secret: str, timestamp_ms: int | None = None) -> tuple[str, str]:
    """Compute DingTalk custom robot HMAC-SHA256 signature parameters."""
    ts = str(int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms))
    string_to_sign = f"{ts}\n{secret}".encode()
    hmac_code = hmac.new(secret.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(hmac_code).decode("utf-8"))
    return ts, sign


def build_signed_webhook_url(
    webhook_url: str,
    secret: str = "",
    *,
    timestamp_ms: int | None = None,
) -> str:
    """Append DingTalk timestamp & sign query parameters when secret is configured."""
    _validate_webhook_url(webhook_url)
    if not secret:
        return webhook_url
    ts, sign = build_dingtalk_sign_params(secret, timestamp_ms=timestamp_ms)
    sep = "&" if "?" in webhook_url else "?"
    return f"{webhook_url}{sep}timestamp={ts}&sign={sign}"


build_dingtalk_signed_url = build_signed_webhook_url


def _tail_log_file(log_file: Path | None, tail_lines: int) -> str:
    if log_file is None or not log_file.is_file() or tail_lines <= 0:
        return ""
    try:
        lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    snippet = "\n".join(lines[-tail_lines:])
    redacted = redact_secrets(snippet)
    if len(redacted) > 2500:
        redacted = "...[truncated]\n" + redacted[-2500:]
    return redacted


def format_job_summary_markdown(
    job_manifest: dict[str, Any],
    *,
    calendar_warning: str = "",
) -> tuple[str, str]:
    """Render a compact Markdown heartbeat summary from a daily_paper_job manifest."""
    trade_date = str(job_manifest.get("trade_date", "unknown"))
    status = str(job_manifest.get("status", "UNKNOWN"))
    reason = str(job_manifest.get("reason", ""))
    data_latest = str(job_manifest.get("data_latest_date", ""))
    title = f"[ETF Forward {status}] {trade_date}"
    lines = [
        f"### ETF Daily Forward ({trade_date})",
        f"- **Status**: `{status}`" + (f" ({reason})" if reason else ""),
        f"- **Data Latest**: `{data_latest or 'N/A'}`",
    ]
    if calendar_warning:
        lines.append(f"- **Calendar Warning**: {calendar_warning}")
    portfolio = job_manifest.get("portfolio")
    if isinstance(portfolio, dict) and portfolio:
        nav = portfolio.get("nav")
        nav_str = (
            f"{float(nav):,.2f}"
            if not isinstance(nav, bool)
            and isinstance(nav, (int, float))
            and math.isfinite(float(nav))
            else "N/A"
        )
        breaches = portfolio.get("breaches") or []
        breach_rules = ", ".join(
            str(b.get("rule_id", "")) for b in breaches if isinstance(b, dict) and b.get("rule_id")
        )
        lines.append(
            f"- **Portfolio `{portfolio.get('portfolio_id', '')}`**: "
            f"`{portfolio.get('status', '')}` / `{portfolio.get('action', '')}` | "
            f"NAV `{nav_str}` | Breaches `{len(breaches)}`"
            + (f" ({breach_rules})" if breach_rules else "")
        )
        tw = portfolio.get("target_weights") or {}
        if tw:
            top = ", ".join(f"{k}:{float(v):.1%}" for k, v in sorted(tw.items()))
            lines.append(f"- **Net Targets**: {top}")
    strategies = job_manifest.get("strategies") or []
    for item in strategies:
        if not isinstance(item, dict):
            continue
        sid = item.get("strategy_id", "")
        ver = item.get("version", "")
        st = item.get("status", "")
        act = item.get("action", "")
        nav = item.get("nav")
        nav_str = (
            f"{float(nav):,.2f}"
            if not isinstance(nav, bool)
            and isinstance(nav, (int, float))
            and math.isfinite(float(nav))
            else "N/A"
        )
        lines.append(f"- **Strategy `{sid}/{ver}`**: `{st}` / `{act}` | NAV `{nav_str}`")
    return title, "\n".join(lines)


def build_webhook_payload(
    *,
    webhook_type: str,
    level: str,
    title: str,
    text: str,
    telegram_chat_id: str = "",
) -> dict[str, Any]:
    """Construct provider-specific JSON payload."""
    wtype = webhook_type.strip().lower()
    if wtype not in SUPPORTED_WEBHOOK_TYPES:
        raise ValueError(f"unsupported webhook_type: {webhook_type}")
    clean_title = redact_secrets(title)
    clean_text = redact_secrets(text)
    if wtype == "dingding":
        return {
            "msgtype": "markdown",
            "markdown": {"title": clean_title, "text": clean_text},
        }
    if wtype == "feishu":
        return {
            "msg_type": "text",
            "content": {"text": f"[{level.upper()}] {clean_title}\n{clean_text}"},
        }
    if wtype == "wecom":
        return {
            "msgtype": "markdown",
            "markdown": {"content": f"### [{level.upper()}] {clean_title}\n{clean_text}"},
        }
    if wtype == "telegram":
        if not telegram_chat_id:
            raise ValueError("telegram webhook requires telegram_chat_id")
        return {
            "chat_id": telegram_chat_id,
            "text": f"[{level.upper()}] {clean_title}\n{clean_text}",
        }
    return {
        "level": level.lower(),
        "title": clean_title,
        "message": clean_text,
    }


def send_webhook(
    *,
    webhook_url: str,
    title: str,
    text: str,
    webhook_type: str = "dingding",
    level: str = "info",
    secret: str = "",
    telegram_chat_id: str = "",
    timeout: float = 10.0,
    max_retries: int = 2,
    retry_backoff: float = 0.5,
) -> dict[str, Any]:
    """Send notification to the configured webhook channel.

    Retries transient network errors, HTTP truncation (`http.client.HTTPException`),
    and 5xx responses up to `max_retries` times. Fails fast on 4xx client errors.
    """
    wtype = webhook_type.strip().lower()
    url = (
        build_signed_webhook_url(webhook_url, secret=secret)
        if wtype == "dingding"
        else webhook_url
    )
    _validate_webhook_url(url)
    payload = build_webhook_payload(
        webhook_type=wtype,
        level=level,
        title=title,
        text=text,
        telegram_chat_id=telegram_chat_id,
    )
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    retries = max(0, int(max_retries))
    raw = ""
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            break
        except urllib.error.HTTPError as exc:
            # Never blindly retry 4xx client/auth/signature errors.
            if 400 <= exc.code < 500 or attempt >= retries:
                raise
            if retry_backoff > 0:
                time.sleep(retry_backoff * (attempt + 1))
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError):
            if attempt >= retries:
                raise
            if retry_backoff > 0:
                time.sleep(retry_backoff * (attempt + 1))
    try:
        parsed = json.loads(raw, parse_constant=_reject_json_constant)
        return parsed if isinstance(parsed, dict) else {"raw": raw}
    except (json.JSONDecodeError, ValueError):
        return {"raw": raw}


def send_dingtalk_markdown(
    *,
    webhook_url: str,
    title: str,
    text: str,
    secret: str = "",
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Backward-compatible helper for DingTalk Markdown custom robot messages."""
    return send_webhook(
        webhook_url=webhook_url,
        title=title,
        text=text,
        webhook_type="dingding",
        level="info",
        secret=secret,
        timeout=timeout,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--webhook-url",
        "--webhook",
        dest="webhook_url",
        default=os.environ.get("ETF_ADMISSION_WEBHOOK_URL")
        or os.environ.get("ETF_ADMISSION_DINGTALK_WEBHOOK", ""),
    )
    parser.add_argument(
        "--webhook-type",
        default=os.environ.get("ETF_ADMISSION_WEBHOOK_TYPE", "dingding"),
        choices=sorted(SUPPORTED_WEBHOOK_TYPES),
    )
    parser.add_argument(
        "--secret",
        default=os.environ.get("ETF_ADMISSION_DINGTALK_SECRET", ""),
    )
    parser.add_argument(
        "--telegram-chat-id",
        default=os.environ.get("ETF_ADMISSION_TELEGRAM_CHAT_ID", ""),
    )
    parser.add_argument("--level", choices=["info", "warning", "error"], default="info")
    parser.add_argument("--title", default="")
    parser.add_argument("--message", default="")
    parser.add_argument("--job-manifest", type=Path, default=None)
    parser.add_argument("--calendar-warning", default="")
    parser.add_argument("--log-file", type=Path, default=None)
    parser.add_argument("--tail-lines", type=int, default=20)
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.environ.get("ETF_ADMISSION_WEBHOOK_TIMEOUT", "10")),
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=int(os.environ.get("ETF_ADMISSION_WEBHOOK_MAX_RETRIES", "2")),
    )
    parser.add_argument("--best-effort", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    title = args.title
    text = args.message
    if args.job_manifest is not None and args.job_manifest.is_file():
        try:
            manifest = json.loads(
                args.job_manifest.read_text(encoding="utf-8"),
                parse_constant=_reject_json_constant,
            )
            if not isinstance(manifest, dict):
                raise ValueError("job_manifest root is not a JSON object")
            m_title, m_text = format_job_summary_markdown(
                manifest, calendar_warning=args.calendar_warning
            )
            title = title or m_title
            text = text or m_text
        except (json.JSONDecodeError, OSError, ValueError, TypeError) as exc:
            title = title or f"[ETF Forward {args.level.upper()}] manifest_parse_error"
            text = text or f"Failed to parse job manifest ({args.job_manifest.name}): {exc}"
    if not title:
        title = f"[ETF Forward {args.level.upper()}]"
    if not text:
        text = title

    log_tail = _tail_log_file(args.log_file, args.tail_lines)
    if log_tail:
        text = f"{text}\n\n```text\n{log_tail}\n```"

    if args.dry_run:
        payload = build_webhook_payload(
            webhook_type=args.webhook_type,
            level=args.level,
            title=title,
            text=text,
            telegram_chat_id=args.telegram_chat_id,
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
        return 0

    if not args.webhook_url:
        return 0

    try:
        receipt = send_webhook(
            webhook_url=args.webhook_url,
            title=title,
            text=text,
            webhook_type=args.webhook_type,
            level=args.level,
            secret=args.secret,
            telegram_chat_id=args.telegram_chat_id,
            timeout=args.timeout,
            max_retries=args.max_retries,
        )
        errcode = receipt.get("errcode", receipt.get("code", 0))
        telegram_failed = receipt.get("ok") is False
        if telegram_failed or errcode not in (0, None, "0"):
            msg = redact_secrets(f"webhook_error:{receipt}")
            print(msg, file=sys.stderr)
            return 0 if args.best_effort else 1
        return 0
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        TimeoutError,
        ValueError,
        OSError,
    ) as exc:
        print(redact_secrets(f"webhook_send_failed:{exc}"), file=sys.stderr)
        return 0 if args.best_effort else 1


if __name__ == "__main__":
    raise SystemExit(main())
