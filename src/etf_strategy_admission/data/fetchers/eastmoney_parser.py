"""Eastmoney kline and corporate-action HTML parsing/normalization helpers."""

from __future__ import annotations

import re

import pandas as pd

from ...core.parsing import normalize_trade_date
from ..corporate_actions import CORPORATE_ACTION_COLUMNS

DEFAULT_EASTMONEY_CORP_ACTIONS_ENDPOINT = "https://fundf10.eastmoney.com/fhsp_{code}.html"
_EASTMONEY_FQT = {"none": 0, "qfq": 1, "hfq": 2}


def parse_eastmoney_kline_rows(
    klines: list[object],
    security_code: str,
    start: str,
    end: str,
    *,
    include_ohlc: bool = False,
) -> pd.DataFrame:
    """Parse raw Eastmoney comma-delimited kline strings into a normalized daily frame."""
    parsed = [parts[:7] for item in klines if len(parts := str(item).split(",")) >= 7]
    if not parsed:
        raise RuntimeError(f"Eastmoney returned no valid kline rows for {security_code}")
    frame = pd.DataFrame(
        parsed,
        columns=["trade_date", "open", "close", "high", "low", "volume", "amount"],
    )
    frame["trade_date"] = pd.to_datetime(frame["trade_date"])
    for column in ["open", "close", "high", "low", "volume", "amount"]:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame = frame.dropna(subset=["trade_date", "open", "close", "amount"])
    columns = (
        ["trade_date", "open", "close", "high", "low", "volume", "amount"]
        if include_ohlc
        else ["trade_date", "open", "close", "amount"]
    )
    return (
        frame.loc[
            frame["trade_date"].between(pd.Timestamp(start), pd.Timestamp(end)),
            columns,
        ]
        .drop_duplicates("trade_date")
        .sort_values("trade_date")
        .reset_index(drop=True)
    )


def parse_eastmoney_corporate_actions_html(
    html: str,
    security_code: str,
    start: str,
    end: str,
    *,
    known_at: str | None = None,
) -> pd.DataFrame:
    """Parse Eastmoney fund dividend & split HTML tables into corporate_actions/1.0."""
    start_ts = pd.Timestamp(start)
    end_ts = pd.Timestamp(end)
    capture_ts = known_at or pd.Timestamp.now(tz="Asia/Shanghai").isoformat()
    rows: list[dict[str, object]] = []
    if not isinstance(html, str) or not html.strip():
        raise ValueError(f"Eastmoney corporate actions HTML is empty for {security_code}")

    tables = re.findall(r"<table[^>]*>.*?</table>", html, flags=re.IGNORECASE | re.DOTALL)
    matched_tables = 0
    for table in tables:
        tr_list = re.findall(r"<tr[^>]*>(.*?)</tr>", table, flags=re.IGNORECASE | re.DOTALL)
        if not tr_list:
            continue
        headers = [
            re.sub(r"<[^>]+>", "", cell).strip()
            for cell in re.findall(
                r"<t[hd][^>]*>(.*?)</t[hd]>", tr_list[0], flags=re.IGNORECASE | re.DOTALL
            )
        ]
        header_text = " ".join(headers)
        is_dividend = ("除息日" in header_text) and (
            "每份分红" in header_text or "分红" in header_text
        )
        is_split = ("拆分折算日" in header_text or "拆分日" in header_text) and (
            "拆分折算比例" in header_text or "拆分比例" in header_text
        )
        if not (is_dividend or is_split):
            continue
        matched_tables += 1
        for tr in tr_list[1:]:
            cells = [
                re.sub(r"<[^>]+>", "", cell).strip()
                for cell in re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.IGNORECASE | re.DOTALL)
            ]
            if len(cells) < 3:
                continue
            if is_dividend:
                ex_date_idx = next((i for i, h in enumerate(headers) if "除息日" in h), 2)
                amt_idx = next((i for i, h in enumerate(headers) if "分红" in h), 3)
                if ex_date_idx >= len(cells) or amt_idx >= len(cells):
                    continue
                ex_dt = pd.to_datetime(cells[ex_date_idx], errors="coerce")
                amt_cell = cells[amt_idx]
                amt_header = headers[amt_idx] if amt_idx < len(headers) else ""
                m_per_n = re.search(
                    r"每\s*([0-9]+(?:\.[0-9]+)?)\s*份[^0-9]*([0-9]+(?:\.[0-9]+)?)",
                    amt_cell,
                )
                m_per_one = re.search(
                    r"每份[^0-9]*([0-9]+(?:\.[0-9]+)?)",
                    amt_cell,
                )
                if m_per_n:
                    unit = float(m_per_n.group(1))
                    cash_val = float(m_per_n.group(2)) / unit if unit > 0 else 0.0
                elif m_per_one:
                    cash_val = float(m_per_one.group(1))
                else:
                    m_amt = re.search(r"([0-9]+(?:\.[0-9]+)?)", amt_cell)
                    if not m_amt:
                        continue
                    m_hdr_unit = re.search(r"每\s*([0-9]+(?:\.[0-9]+)?)\s*份", amt_header)
                    hdr_unit = float(m_hdr_unit.group(1)) if m_hdr_unit else 1.0
                    cash_val = float(m_amt.group(1)) / hdr_unit if hdr_unit > 0 else 0.0
                if pd.isna(ex_dt) or cash_val <= 0 or ex_dt < start_ts or ex_dt > end_ts:
                    continue
                rows.append(
                    {
                        "ex_date": normalize_trade_date(ex_dt),
                        "security_code": security_code,
                        "action_type": "cash_dividend",
                        "cash_per_share": round(cash_val, 6),
                        "split_ratio": 1.0,
                        "source": "eastmoney_corporate_actions",
                        "known_at": capture_ts,
                    }
                )
            elif is_split:
                ex_date_idx = next(
                    (i for i, h in enumerate(headers) if "拆分" in h and "日" in h), 1
                )
                ratio_idx = next((i for i, h in enumerate(headers) if "比例" in h), 3)
                if ex_date_idx >= len(cells) or ratio_idx >= len(cells):
                    continue
                ex_dt = pd.to_datetime(cells[ex_date_idx], errors="coerce")
                ratio_cell = cells[ratio_idx]
                m_colon = re.search(
                    r"([0-9]+(?:\.[0-9]+)?)\s*[:：]\s*([0-9]+(?:\.[0-9]+)?)",
                    ratio_cell,
                )
                if m_colon is not None:
                    lhs = float(m_colon.group(1))
                    rhs = float(m_colon.group(2))
                    if lhs <= 0 or rhs <= 0:
                        continue
                    ratio_val = rhs / lhs
                else:
                    m_num = re.search(r"([0-9]+(?:\.[0-9]+)?)", ratio_cell)
                    if m_num is None:
                        continue
                    ratio_val = float(m_num.group(1))
                if pd.isna(ex_dt):
                    continue
                if ratio_val <= 0 or abs(ratio_val - 1.0) <= 1e-6:
                    continue
                if ex_dt < start_ts or ex_dt > end_ts:
                    continue
                rows.append(
                    {
                        "ex_date": normalize_trade_date(ex_dt),
                        "security_code": security_code,
                        "action_type": "split" if ratio_val > 1.0 else "reverse_split",
                        "cash_per_share": 0.0,
                        "split_ratio": round(ratio_val, 6),
                        "source": "eastmoney_corporate_actions",
                        "known_at": capture_ts,
                    }
                )

    if matched_tables == 0:
        raise ValueError(
            f"Eastmoney corporate actions HTML missing expected dividend/split table structure "
            f"for {security_code}"
        )
    if not rows:
        return pd.DataFrame(columns=CORPORATE_ACTION_COLUMNS)
    frame = pd.DataFrame(rows, columns=CORPORATE_ACTION_COLUMNS)
    return (
        frame.drop_duplicates(subset=["ex_date", "security_code", "action_type"], keep="last")
        .sort_values(["security_code", "ex_date"])
        .reset_index(drop=True)
    )


__all__ = [
    "DEFAULT_EASTMONEY_CORP_ACTIONS_ENDPOINT",
    "_EASTMONEY_FQT",
    "parse_eastmoney_corporate_actions_html",
    "parse_eastmoney_kline_rows",
]
