#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Cloud SOXL daily scenario engine.

Design:
1) Fetch the exact AgentNews Finance 00:00 UTC update for the target UTC date.
2) Fetch current SOXL price/technical data.
3) Fetch current Direxion SOXL page and extract the latest visible top holdings.
4) Check earnings calendars for those holdings for today and the next US trading day.
5) Build an informational bull/base/bear scenario report.
6) Send a detailed Telegram report and a compact KakaoTalk "My Chatroom" report.

Secrets are read ONLY from environment variables / GitHub Actions Secrets.
"""

from __future__ import annotations

import datetime as dt
import io
import pandas as pd
import json
import math
import os
import re
import sys
import time
import xml.etree.ElementTree as ElementTree
from datetime import datetime, timezone, timedelta
from pathlib import Path
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import requests
import yfinance as yf
from bs4 import BeautifulSoup
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")
UTC = dt.timezone.utc

AGENTNEWS_BASE = "https://agentnews.md"

# AgentNews's 00:00 UTC digest is not always published the instant the
# workflow starts. These constants define the retry window and MUST stay
# in sync with the workflow YAML: the cron start time (00:30 UTC) and the
# job's timeout-minutes (75) both assume a deadline of 01:30 UTC here.
#
# Weekday vs weekend get different deadlines based on the actual archive
# at agentnews.md/finance/archive/: over the last ~80 days, weekdays had
# the 00:00 UTC page essentially every time (published ~15-20 min after
# midnight UTC in the samples checked), while weekends had NO update at
# all roughly 80% of the time -- and on the rare weekend day something
# did appear, there was no discernible pattern to when. Retrying for the
# full hour on a weekend would mostly just burn Actions minutes for
# nothing, so weekends get a short grace period instead of either the
# full window or no retry at all.
AGENTNEWS_RETRY_DEADLINE_UTC = (1, 30)           # weekday deadline (hour, minute) UTC
AGENTNEWS_WEEKEND_RETRY_DEADLINE_UTC = (0, 45)   # weekend deadline -- much shorter
AGENTNEWS_RETRY_INTERVAL_SECONDS = 300   # wait 5 minutes between retries
DIREXION_URL = "https://www.direxion.com/product/daily-semiconductor-bull-bear-3x-etfs"
TELEGRAM_URL = "https://api.telegram.org/bot{token}/sendMessage"
KAKAO_TOKEN_URL = "https://kauth.kakao.com/oauth/token"
KAKAO_SEND_URL = "https://kapi.kakao.com/v2/api/talk/memo/default/send"
# "나에게 보내기" 기본(텍스트) 템플릿의 text 필드 글자수 한도.
KAKAO_TEXT_LIMIT = 380

# Telegram의 ⑪ 섹션에 노출할 AgentNews 매칭 경제지표 최대 개수.
# _economic_event_lines()는 최대 8건까지 후보를 반환하지만, 하루에 실제로
# 의미 있는 주요 지표가 여러 건 겹치는 경우는 드물기 때문에 가독성을 위해
# 여기서 상위 몇 건만 자른다. 넘는 건수는 문구로만 안내한다.
ECON_EVENTS_DISPLAY_LIMIT = 3

SOXL = "SOXL"
MACRO_TICKERS = {
    # 2Y is NOT fetched from Yahoo ^IRX anymore.
    # ^IRX is a 13-week Treasury bill yield, not the 2-year Treasury yield.
    "10Y Treasury": "^TNX",
    "DXY": "DX-Y.NYB",
    "Oil": "CL=F",
    "Nasdaq": "^IXIC",
    "SOX": "^SOX",
    "VIX": "^VIX",
}

# Primary source: U.S. Treasury official Daily Treasury Par Yield Curve.
# Fallback source: FRED DGS2 (2-Year Constant Maturity Treasury yield).
#
# We deliberately do NOT use Yahoo ^IRX because ^IRX is a 13-week Treasury
# bill yield, not the 2-year Treasury yield.
TREASURY_RATES_URL = (
    "https://home.treasury.gov/resource-center/data-chart-center/"
    "interest-rates/TextView"
)
FRED_2Y_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS2"

# Raw XML data feed (NOT "pages/xmlview", which is the browser-friendly
# HTML-wrapped view). Per home.treasury.gov's own developer docs this
# endpoint REQUIRES both a `data` and a `field_tdr_date_value` query
# parameter -- hitting the bare endpoint 404s, which was the original bug.
TREASURY_XML_BASE = (
    "https://home.treasury.gov/resource-center/"
    "data-chart-center/interest-rates/pages/xml"
)
# Fallback list only. The report prefers live Direxion holdings.
FALLBACK_HOLDINGS = [
    ("MU", 8.55),
    ("AMD", 8.10),
    ("NVDA", 6.82),
    ("INTC", 6.34),
    ("AVGO", 6.08),
    ("AMAT", 5.78),
    ("KLAC", 5.65),
    ("MRVL", 5.23),
    ("LRCX", 4.90),
    ("TSM", 4.27),
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 SOXL-cloud-report/1.0",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


@dataclass
class Holding:
    ticker: str
    name: str
    weight: float


@dataclass
class EarningsEvent:
    ticker: str
    name: str
    date: str
    timing: str
    eps_est: float | None
    revenue_est: float | None
    note: str


def http_get(url: str, **kwargs) -> requests.Response:
    kwargs.setdefault("headers", HEADERS)
    kwargs.setdefault("timeout", 25)
    r = requests.get(url, **kwargs)
    r.raise_for_status()
    return r


def utc_now() -> dt.datetime:
    return dt.datetime.now(UTC)


def target_dates(now_utc: dt.datetime) -> tuple[dt.date, dt.date]:
    """
    Report date is the current Korea date (KST), while the next date is the
    next U.S. stock-market trading day.

    This is intentional: the daily report is delivered in Korea, so a report
    generated on Sunday night / Monday morning KST should label the holiday
    Monday (09/07) as "today" and Tuesday (09/08) as the next trading day.
    """
    today = now_utc.astimezone(KST).date()

    # NYSE holiday approximation. Keep the known 2026 holidays explicit.
    holidays = {
        dt.date(2026, 1, 1), dt.date(2026, 1, 19), dt.date(2026, 2, 16),
        dt.date(2026, 4, 3), dt.date(2026, 5, 25), dt.date(2026, 6, 19),
        dt.date(2026, 7, 3), dt.date(2026, 9, 7), dt.date(2026, 11, 26),
        dt.date(2026, 12, 25),
    }

    d = today + dt.timedelta(days=1)
    while d.weekday() >= 5 or d in holidays:
        d += dt.timedelta(days=1)

    return today, d


def _agentnews_markdown_headers() -> dict[str, str]:
    """
    AgentNews supports content negotiation: request Markdown explicitly.
    Keep this separate from HEADERS because the normal report requests are
    HTML-oriented.
    """
    return {
        "User-Agent": "SOXL-cloud-report/1.1",
        "Accept": "text/markdown",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }


def _agentnews_date_tokens(target: dt.date) -> set[str]:
    return {
        target.isoformat(),
        target.strftime("%Y/%m/%d"),
        target.strftime("%m/%d"),
        target.strftime("%m-%d"),
        target.strftime("%b %d"),
        target.strftime("%B %d"),
    }


def _validate_agentnews_exact_00z(
    markdown: str,
    target: dt.date,
    content_type: str = "",
) -> tuple[bool, str]:
    """
    Verify that the returned AgentNews content is actually the requested
    calendar date's 00:00 UTC edition.

    Important:
      - HTTP 200 alone is NOT considered success.
      - A page with another update time is rejected.
      - If the body cannot prove both the requested date and 00:00 UTC,
        it is rejected.
    """
    if not markdown or not markdown.strip():
        return False, "empty AgentNews response"

    body = markdown.strip()
    lower = body.lower()
    tokens = _agentnews_date_tokens(target)

    # 1) The requested date must be visible in the returned content.
    has_expected_date = any(token.lower() in lower for token in tokens)
    if not has_expected_date:
        return (
            False,
            f"requested date {target.isoformat()} not found in AgentNews content",
        )

    # 2) The exact midnight UTC marker must be visible.
    midnight_patterns = (
        r"\b00:00\s*utc\b",
        r"\b00:00\s*gmt\b",
        r"\b00:00z\b",
        r"\b00:00\s*z\b",
        r"\bmidnight\s*utc\b",
    )
    has_midnight = any(
        re.search(pattern, lower, flags=re.IGNORECASE)
        for pattern in midnight_patterns
    )
    if not has_midnight:
        return (
            False,
            "content does not explicitly identify the edition as 00:00 UTC",
        )

    # 3) If update URLs appear in the body, they must not point to a different
    # date or a different hour. This prevents a current-page/other-edition
    # response from being mistaken for the requested edition.
    update_refs = re.findall(
        r"/finance/updates/(20\d{2}-\d{2}-\d{2})-(\d{2})/",
        body,
        flags=re.IGNORECASE,
    )
    for ref_date, ref_hour in update_refs:
        if ref_date != target.isoformat() or ref_hour != "00":
            return (
                False,
                f"content contains a different AgentNews update reference: "
                f"{ref_date}-{ref_hour}",
            )

    # 4) We asked for Markdown. Do not fail solely because a proxy labels it
    # text/plain, but explicitly reject an HTML response that did not actually
    # negotiate to Markdown when it clearly looks like an HTML document.
    ctype = (content_type or "").lower()
    looks_html = bool(re.search(r"<html\b|<!doctype\s+html", lower))
    if "text/html" in ctype and looks_html:
        return (
            False,
            "server returned HTML instead of the requested Markdown representation",
        )

    return True, "verified exact requested date + 00:00 UTC"


def _save_agentnews_markdown(
    target: dt.date,
    markdown: str,
    source_url: str,
    content_type: str,
    verification_reason: str,
) -> None:
    """
    Persist the raw Markdown and a small verification manifest.

    GitHub Actions can upload these files as artifacts if desired; the report
    itself does not depend on the cache.
    """
    cache_dir = Path("agentnews_cache")
    cache_dir.mkdir(parents=True, exist_ok=True)

    stem = f"agentnews_{target.isoformat()}_00"
    md_path = cache_dir / f"{stem}.md"
    meta_path = cache_dir / f"{stem}.json"

    md_path.write_text(markdown, encoding="utf-8")

    metadata = {
        "requested_date": target.isoformat(),
        "edition": "00:00 UTC",
        "source_url": source_url,
        "content_type": content_type,
        "verified": True,
        "verification_reason": verification_reason,
        "saved_at_utc": utc_now().isoformat(),
    }
    meta_path.write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(f"AgentNews Markdown saved: {md_path}")
    print(f"AgentNews verification manifest saved: {meta_path}")


def _fetch_agentnews_markdown_url(
    url: str,
    target: dt.date,
) -> tuple[str | None, str | None, str]:
    """
    Fetch one AgentNews URL as Markdown and validate it.

    Returns:
        (source_url, markdown_text, status_message)
    """
    try:
        r = requests.get(
            url,
            headers=_agentnews_markdown_headers(),
            timeout=30,
            allow_redirects=True,
        )

        content_type = r.headers.get("Content-Type", "")
        r.raise_for_status()

        markdown = r.text
        ok, reason = _validate_agentnews_exact_00z(
            markdown,
            target,
            content_type,
        )

        if not ok:
            print(
                f"AgentNews candidate rejected: {url} | {reason} | "
                f"Content-Type={content_type!r}"
            )
            return None, None, reason

        final_url = str(r.url)
        print(
            f"AgentNews exact 00:00 UTC verified: {final_url} | "
            f"Content-Type={content_type!r} | "
            f"{len(markdown):,} chars"
        )

        _save_agentnews_markdown(
            target,
            markdown,
            final_url,
            content_type,
            reason,
        )

        return final_url, markdown, reason

    except requests.RequestException as exc:
        reason = f"request failed: {type(exc).__name__}: {exc}"
        print(f"AgentNews request failed: {url} | {reason}")
        return None, None, reason
    except Exception as exc:
        reason = f"unexpected fetch error: {type(exc).__name__}: {exc}"
        print(f"AgentNews fetch failed: {url} | {reason}")
        return None, None, reason


def fetch_agentnews_00z(target: dt.date) -> tuple[str | None, str]:
    """
    Fetch the exact 00:00 UTC AgentNews edition as Markdown.

    Priority:
      1) exact dated 00:00 URL with Accept: text/markdown
      2) official /finance.md ONLY if its returned content itself proves that
         it is the requested date's exact 00:00 UTC edition

    Never substitute another AgentNews update time.
    """
    exact_url = f"{AGENTNEWS_BASE}/finance/updates/{target.isoformat()}-00/"

    # Primary: exact date URL.
    source_url, markdown, reason = _fetch_agentnews_markdown_url(
        exact_url,
        target,
    )
    if source_url is not None and markdown is not None:
        return source_url, markdown

    # Secondary: official agent-readable Markdown feed. This is NOT a time
    # substitution: it is accepted only when the body independently proves
    # the requested date + 00:00 UTC edition.
    finance_md_url = f"{AGENTNEWS_BASE}/finance.md"
    print(
        f"Exact dated Markdown candidate unavailable; checking official "
        f"finance.md only for independent exact-edition verification: "
        f"{finance_md_url}"
    )

    source_url, markdown, md_reason = _fetch_agentnews_markdown_url(
        finance_md_url,
        target,
    )
    if source_url is not None and markdown is not None:
        print("AgentNews finance.md independently verified as exact 00:00 UTC.")
        return source_url, markdown

    return None, (
        f"EXACT 00:00 UTC AgentNews update unavailable for {target.isoformat()}. "
        f"No other AgentNews update time was substituted. "
        f"Exact URL reason: {reason}; finance.md reason: {md_reason}."
    )


def fetch_agentnews_00z_with_retry(
    target: dt.date,
    deadline: dt.datetime,
    interval_seconds: int = AGENTNEWS_RETRY_INTERVAL_SECONDS,
) -> tuple[str | None, str]:
    """
    Retry the Markdown collector until the absolute UTC deadline.

    Each attempt independently validates the date and 00:00 UTC edition.
    A successful HTTP response with the wrong date/time is NOT success.
    """
    attempt = 1

    while True:
        agent_url, agent_text = fetch_agentnews_00z(target)

        if agent_url is not None:
            if attempt > 1:
                print(f"AgentNews exact Markdown became available on retry #{attempt}.")
            return agent_url, agent_text

        now = utc_now()
        if now >= deadline:
            print(
                f"AgentNews exact Markdown still unavailable after "
                f"{attempt} attempt(s); deadline {deadline.isoformat()} reached. "
                "Proceeding without the AgentNews section."
            )
            return None, agent_text

        wait_s = min(
            interval_seconds,
            max((deadline - now).total_seconds(), 0),
        )
        print(
            f"AgentNews exact Markdown not verified yet (attempt {attempt}). "
            f"Retrying in {int(wait_s)}s "
            f"(deadline {deadline.isoformat()})."
        )
        time.sleep(wait_s)
        attempt += 1

def safe_history(ticker: str, period: str = "3mo") -> pd.DataFrame:
    try:
        df = yf.download(ticker, period=period, auto_adjust=False, progress=False, threads=False)
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        return df.dropna(how="all")
    except Exception:
        return pd.DataFrame()


def last_close(ticker: str) -> float | None:
    df = safe_history(ticker, "10d")
    if df.empty or "Close" not in df:
        return None
    try:
        return float(df["Close"].dropna().iloc[-1])
    except Exception:
        return None


def technical_snapshot() -> dict[str, Any]:
    df = safe_history(SOXL, "1y")
    if df.empty:
        return {}
    c = df["Close"].dropna()
    if len(c) < 30:
        return {}
    out: dict[str, Any] = {"close": float(c.iloc[-1])}
    for n in (5, 20, 60, 120, 200):
        if len(c) >= n:
            out[f"ma{n}"] = float(c.rolling(n).mean().iloc[-1])
    ret1 = c.pct_change().iloc[-1] * 100
    ret5 = c.pct_change(5).iloc[-1] * 100
    ret20 = c.pct_change(20).iloc[-1] * 100
    out.update({"ret1": float(ret1), "ret5": float(ret5), "ret20": float(ret20)})
    return out


def treasury_yield_url(year: int | None = None) -> str:
    """
    Build the official U.S. Treasury Daily Treasury Par Yield Curve URL.
    """
    if year is None:
        year = datetime.now(UTC).year

    return (
        f"{TREASURY_RATES_URL}"
        f"?field_tdr_date_value={year}"
        "&type=daily_treasury_yield_curve"
    )


def _empty_2y_result(source: str) -> dict[str, Any]:
    return {
        "value": None,
        "date": None,
        "previous_value": None,
        "previous_date": None,
        "change_bp": None,
        "source": source,
    }


def _build_2y_result(
    latest_value: float,
    latest_date: dt.date,
    previous_value: float | None,
    previous_date: dt.date | None,
    source: str,
) -> dict[str, Any]:
    return {
        "value": latest_value,
        "date": latest_date,
        "previous_value": previous_value,
        "previous_date": previous_date,
        "change_bp": (
            (latest_value - previous_value) * 100.0
            if previous_value is not None
            else None
        ),
        "source": source,
    }


def fetch_treasury_2y() -> dict[str, Any]:
    """
    U.S. Treasury official Daily Treasury Par Yield Curve, via the raw XML
    feed. Tries the current year first, then last year, so a query made in
    the first days of January (before the new year's feed has any rows)
    still falls back to the prior year's most recent observation.

    NOTE: there used to be a third "Yahoo Finance ^TWO" tier here. ^TWO is
    not a real Yahoo ticker (Yahoo has no 2-year constant-maturity Treasury
    yield series -- only ^IRX/^FVX/^TNX/^TYX for 13wk/5Y/10Y/30Y), so that
    branch always failed and just added noisy "possibly delisted" log spam.
    It was removed; fetch_2y_with_fallback() below still has a real second
    source (FRED DGS2).
    """
    source = "Treasury XML"
    this_year = datetime.now(UTC).year

    for year in (this_year, this_year - 1):
        url = f"{TREASURY_XML_BASE}?data=daily_treasury_yield_curve&field_tdr_date_value={year}"
        try:
            r = http_get(url, timeout=20)

            root = ElementTree.fromstring(r.content)

            observations: list[tuple[dt.date, float]] = []

            for entry in root.findall(".//{http://www.w3.org/2005/Atom}entry"):
                props = entry.find(
                    ".//{http://schemas.microsoft.com/ado/2007/08/dataservices/metadata}properties"
                )
                if props is None:
                    continue

                date_el = props.find(
                    "{http://schemas.microsoft.com/ado/2007/08/dataservices}NEW_DATE"
                )
                y2_el = props.find(
                    "{http://schemas.microsoft.com/ado/2007/08/dataservices}BC_2YEAR"
                )

                if date_el is None or y2_el is None:
                    continue
                if not date_el.text or not y2_el.text:
                    continue

                observations.append(
                    (pd.to_datetime(date_el.text).date(), float(y2_el.text))
                )

            if not observations:
                continue

            observations.sort(key=lambda pair: pair[0])
            latest_date, latest_value = observations[-1]
            previous_date, previous_value = (
                observations[-2] if len(observations) >= 2 else (None, None)
            )

            print(f"2Y source: {source} ({year})")
            return _build_2y_result(
                latest_value, latest_date, previous_value, previous_date, source
            )

        except Exception as e:
            print(f"Treasury XML failed ({year}):", e)

    return _empty_2y_result(source)


def fetch_fred_2y() -> dict[str, Any]:
    """
    Fallback source: FRED DGS2, the U.S. 2-Year Treasury constant-maturity
    yield. The CSV endpoint is used so no FRED API key is required.
    """
    source = "FRED DGS2"

    try:
        r = requests.get(
            FRED_2Y_URL,
            headers={
                **HEADERS,
                "Accept": "text/csv,text/plain,*/*;q=0.8",
            },
            timeout=25,
        )
        r.raise_for_status()

        df = pd.read_csv(io.StringIO(r.text))
        if "DATE" not in df.columns or "DGS2" not in df.columns:
            raise RuntimeError("FRED DGS2 columns not found.")

        df["DATE"] = pd.to_datetime(df["DATE"], errors="coerce")
        df["DGS2"] = pd.to_numeric(df["DGS2"], errors="coerce")
        df = df.dropna(subset=["DATE", "DGS2"]).sort_values("DATE")

        if df.empty:
            raise RuntimeError("FRED DGS2 returned no valid observations.")

        latest = df.iloc[-1]
        previous = df.iloc[-2] if len(df) >= 2 else None

        latest_value = float(latest["DGS2"])
        latest_date = latest["DATE"].date()
        previous_value = (
            float(previous["DGS2"]) if previous is not None else None
        )
        previous_date = (
            previous["DATE"].date() if previous is not None else None
        )

        return _build_2y_result(
            latest_value,
            latest_date,
            previous_value,
            previous_date,
            source,
        )

    except Exception as exc:
        print(
            f"FRED DGS2 fetch failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return _empty_2y_result(source)


def fetch_2y_with_fallback() -> dict[str, Any]:
    """
    2-Year Treasury source priority:
      1) U.S. Treasury official Daily Treasury Par Yield Curve
      2) FRED DGS2
      3) None if both sources fail
    """

    primary = fetch_treasury_2y()

    if primary and primary.get("value") is not None:
        return primary

    print(
        "Primary 2Y source failed. Falling back to FRED DGS2.",
        file=sys.stderr,
    )

    fallback = fetch_fred_2y()

    if fallback and fallback.get("value") is not None:
        return fallback

    print("Both official 2Y sources failed.", file=sys.stderr)

    return _empty_2y_result(
        "U.S. Treasury Daily Par Yield Curve / FRED DGS2 (both unavailable)"
    )


def fetch_macro() -> dict[str, Any]:
    result: dict[str, Any] = {}

    # Actual 2Y Treasury yield:
    # U.S. Treasury official source first, FRED DGS2 as fallback.
    two_y = fetch_2y_with_fallback() or {}
    result["2Y Treasury"] = two_y.get("value")
    result["2Y Treasury date"] = two_y.get("date")
    result["2Y Treasury previous"] = two_y.get("previous_value")
    result["2Y Treasury previous date"] = two_y.get("previous_date")
    result["2Y Treasury change_bp"] = two_y.get("change_bp")
    result["2Y Treasury source"] = two_y.get("source")

    # Other market variables remain on Yahoo Finance.
    for name, ticker in MACRO_TICKERS.items():
        result[name] = last_close(ticker)

    # 전거래일 정규장 종가 대비 1일 변동률. 섹션 ①에 표시되는 항목만
    # 계산한다(2Y Treasury는 위에서 이미 공식 소스 기준 bp로 계산됨).
    for name in ("10Y Treasury", "VIX", "DXY", "Oil"):
        result[f"{name}_1d"] = safe_ret(MACRO_TICKERS[name], 1)

    return result


def parse_holdings_from_direxion() -> list[Holding]:
    """Parse visible top-ten index holdings from the official Direxion page."""
    try:
        html = http_get(DIREXION_URL).text
        soup = BeautifulSoup(html, "html.parser")
        text = soup.get_text(" ", strip=True)

        names = [
            "Micron Technology", "Advanced Micro Devices", "Nvidia", "Intel",
            "Broadcom Limited", "Applied Material", "Kla Corporation",
            "Marvell Technology", "Lam Research", "Taiwan Semiconductor",
        ]
        # Look for 'Name 8.55%' patterns around the index top-ten section.
        holdings = []
        for name in names:
            pattern = re.compile(re.escape(name) + r".{0,120}?(\d+(?:\.\d+)?)\s*%", re.I)
            m = pattern.search(text)
            if not m:
                continue
            weight = float(m.group(1))
            ticker_map = {
                "Micron Technology": "MU", "Advanced Micro Devices": "AMD",
                "Nvidia": "NVDA", "Intel": "INTC", "Broadcom Limited": "AVGO",
                "Applied Material": "AMAT", "Kla Corporation": "KLAC",
                "Marvell Technology": "MRVL", "Lam Research": "LRCX",
                "Taiwan Semiconductor": "TSM",
            }
            holdings.append(Holding(ticker_map[name], name, weight))
        if len(holdings) >= 5:
            return holdings
    except Exception:
        pass
    return [Holding(t, t, w) for t, w in FALLBACK_HOLDINGS]


def normalize_calendar_date(x: Any) -> dt.date | None:
    if x is None:
        return None
    if isinstance(x, dt.datetime):
        return x.date()
    if isinstance(x, dt.date):
        return x
    s = str(x)
    m = re.search(r"(20\d\d-\d\d-\d\d)", s)
    if m:
        return dt.date.fromisoformat(m.group(1))
    return None


def get_earnings_event(ticker: str, target: dt.date) -> EarningsEvent | None:
    try:
        tk = yf.Ticker(ticker)
        cal = tk.calendar
        if cal is None:
            return None
        if isinstance(cal, pd.Series):
            data = cal.to_dict()
        else:
            data = cal.to_dict()
        earnings_dates = data.get("Earnings Date")
        if earnings_dates is None:
            return None
        vals = list(earnings_dates) if isinstance(earnings_dates, (list, tuple, pd.Index, pd.Series)) else [earnings_dates]
        matched = None
        for v in vals:
            d = normalize_calendar_date(v)
            if d == target:
                matched = v
                break
        if matched is None:
            return None
        eps = data.get("EPS Estimate")
        rev = data.get("Revenue Estimate")
        epsv = float(eps) if eps is not None and str(eps) not in ("nan", "None") else None
        revv = float(rev) if rev is not None and str(rev) not in ("nan", "None") else None
        return EarningsEvent(
            ticker=ticker,
            name=ticker,
            date=target.isoformat(),
            timing="Exact release time not reliably exposed by this feed; verify company IR. Treat as BMO/AMC unknown.",
            eps_est=epsv,
            revenue_est=revv,
            note="Calendar match from Yahoo Finance data; company IR is the preferred confirmation.",
        )
    except Exception:
        return None


def earnings_scan(holdings: list[Holding], today: dt.date, next_trade: dt.date) -> list[EarningsEvent]:
    events = []
    # Check top holdings first; practical emphasis on higher weights.
    for h in sorted(holdings, key=lambda x: x.weight, reverse=True):
        for d in (today, next_trade):
            ev = get_earnings_event(h.ticker, d)
            if ev:
                ev.name = h.name
                events.append(ev)
    return events


def pct(v: Any, digits: int = 2) -> str:
    try:
        return f"{float(v):.{digits}f}%"
    except Exception:
        return "N/A"


def num(v: Any, digits: int = 2) -> str:
    try:
        return f"{float(v):,.{digits}f}"
    except Exception:
        return "N/A"


def signed(v: float | None, digits: int = 2) -> str:
    try:
        return f"{float(v):+.{digits}f}"
    except Exception:
        return "N/A"


def _macro_change_text(key: str, macro: dict[str, Any]) -> str:
    """
    전거래일 정규장 종가 대비 1일 변동. 2Y Treasury는 공식 Treasury/FRED
    파이프라인에서 이미 계산된 bp 변화를 그대로 쓴다(수익률 변동은
    관례적으로 bp로 표기하며, 이 값은 스케일이 검증된 소스에서 온다).
    나머지(10Y/VIX/DXY/Oil)는 1일 변동률(%)을 쓰는데, Yahoo 티커(예:
    ^TNX)의 정확한 표시 스케일을 이 스크립트가 별도로 검증하지 않으므로
    절대값 차이(bp) 대신 스케일에 무관하게 항상 올바른 비율(%)을 쓴다.
    """
    if key == "2Y Treasury":
        return f"{signed(macro.get('2Y Treasury change_bp'), 1)}bp"
    return f"{signed(macro.get(f'{key}_1d'))}%"


def relative_position(close: float | None, ma: float | None) -> float | None:
    if close is None or ma in (None, 0):
        return None
    return (close / ma - 1.0) * 100.0


def safe_ret(ticker: str, days: int = 5) -> float | None:
    df = safe_history(ticker, "3mo")
    if df.empty or "Close" not in df:
        return None
    c = df["Close"].dropna()
    if len(c) <= days:
        return None
    try:
        return float(c.pct_change(days).iloc[-1] * 100.0)
    except Exception:
        return None


def trend_word(value: float | None, positive: str, negative: str, neutral: str = "혼조") -> str:
    if value is None:
        return "확인 불가"
    if value >= 1.0:
        return positive
    if value <= -1.0:
        return negative
    return neutral

def _extract_consensus_previous(line: str) -> tuple[str | None, str | None]:
    """Extract explicit Consensus/Previous values without inventing numbers."""
    consensus = None
    previous = None

    patterns = [
        (r"(?:Consensus|Estimate|Est\.?)\s*[:：]\s*([^|,;]+)", "consensus"),
        (r"(?:Previous|Prior)\s*[:：]\s*([^|,;]+)", "previous"),
        (r"(?:예상|컨센서스)\s*[:：]\s*([^|,;]+)", "consensus"),
        (r"(?:이전|전월|전기)\s*[:：]\s*([^|,;]+)", "previous"),
    ]

    for pattern, kind in patterns:
        m = re.search(pattern, line, flags=re.I)
        if m:
            value = m.group(1).strip()
            if kind == "consensus":
                consensus = value
            else:
                previous = value

    return consensus, previous


def _economic_event_lines(agent_text: str, target_date: dt.date) -> list[dict[str, str | None]]:
    """
    Extract economic-event-looking lines for a specific date from AgentNews.

    The parser is intentionally conservative: if Consensus/Previous is not
    explicitly present in the source, it reports N/A rather than fabricating it.
    """
    if not agent_text:
        return []

    date_tokens = {
        target_date.strftime("%m/%d"),
        target_date.strftime("%m-%d"),
        target_date.isoformat(),
        target_date.strftime("%b %d"),
        target_date.strftime("%B %d"),
    }

    keywords = [
        "CPI", "Core CPI", "PPI", "Core PPI", "PCE", "Core PCE",
        "ISM", "PMI", "Retail Sales", "Initial Claims", "Nonfarm",
        "Payroll", "Unemployment", "JOLTS", "ADP", "GDP",
        "FOMC", "Fed", "consumer price", "producer price",
        "employment", "jobless", "inflation",
        "소비자물가", "생산자물가", "소매판매", "실업률", "고용",
        "신규실업수당", "비농업", "경제지표",
    ]

    raw_lines = [re.sub(r"\s+", " ", x.strip()) for x in agent_text.replace("\r", "\n").splitlines()]
    raw_lines = [x for x in raw_lines if x]

    candidates: list[dict[str, str | None]] = []
    current_date_match = False

    for i, line in enumerate(raw_lines):
        has_date = any(token.lower() in line.lower() for token in date_tokens)

        if has_date:
            current_date_match = True

        if not current_date_match:
            continue

        low = line.lower()
        if not any(k.lower() in low for k in keywords):
            # Keep looking until another explicit date marker appears.
            if re.search(r"\b\d{1,2}/\d{1,2}\b|\b20\d{2}-\d{2}-\d{2}\b", line):
                current_date_match = any(token.lower() in line.lower() for token in date_tokens)
            continue

        consensus, previous = _extract_consensus_previous(line)

        # Search a few following lines for explicit Consensus/Previous fields.
        for nxt in raw_lines[i + 1:i + 5]:
            if re.search(r"(Consensus|Estimate|Previous|Prior|예상|컨센서스|이전|전월|전기)\s*[:：]", nxt, re.I):
                c2, p2 = _extract_consensus_previous(nxt)
                consensus = consensus or c2
                previous = previous or p2

        candidates.append({
            "event": line,
            "consensus": consensus,
            "previous": previous,
        })

        if len(candidates) >= 8:
            break

    # De-duplicate by event text.
    out = []
    seen = set()
    for item in candidates:
        key = item["event"] or ""
        if key in seen:
            continue
        seen.add(key)
        out.append(item)

    return out


def _economic_event_category(event_name: str) -> str:
    """
    Classify an AgentNews event line into one indicator bucket. Shared by
    _economic_interpretation() (scenario text) and _economic_event_label()
    (display name), so the two can never drift out of sync.

    NOTE: unemployment/jobless/claims is checked BEFORE payroll/nonfarm/
    employment on purpose. "employment" is a substring of "unemployment",
    so checking payroll first would silently misclassify jobless-claims
    events as payroll events -- wrong label AND wrong direction of
    interpretation. (This was a latent bug in the original ordering.)
    """
    name = event_name.lower()

    if any(x in name for x in ["unemployment", "jobless", "claims", "실업", "신규실업"]):
        return "unemployment"
    if any(x in name for x in ["payroll", "nonfarm", "employment", "고용", "비농업"]):
        return "payroll"
    if "cpi" in name or "consumer price" in name or "소비자물가" in name:
        return "cpi"
    if "pce" in name:
        return "pce"
    if "ppi" in name or "producer price" in name or "생산자물가" in name:
        return "ppi"
    if any(x in name for x in ["retail sales", "소매판매"]):
        return "retail_sales"
    if any(x in name for x in ["ism", "pmi"]):
        return "ism_pmi"
    if "fomc" in name or "fed" in name or "연준" in name:
        return "fomc"
    if "gdp" in name:
        return "gdp"
    if "jolts" in name:
        return "jolts"
    if "adp" in name:
        return "adp"
    return "generic"


# 지표 카테고리 → 리포트에 노출할 한글 표기.
_ECON_KOREAN_LABELS = {
    "cpi": "소비자물가지수(CPI)",
    "pce": "개인소비지출(PCE) 물가지수",
    "ppi": "생산자물가지수(PPI)",
    "payroll": "비농업 고용지표(Nonfarm Payrolls)",
    "unemployment": "실업 관련 지표(신규실업수당청구·실업률)",
    "retail_sales": "소매판매",
    "ism_pmi": "ISM/PMI 제조업지수",
    "fomc": "FOMC·연준 발언",
    "gdp": "GDP(국내총생산)",
    "jolts": "구인·이직보고서(JOLTS)",
    "adp": "ADP 민간고용",
}


def _economic_event_label(event_name: str) -> str:
    """
    Clean, consistently-Korean display name for a matched event. Falls
    back to a shortened version of the raw AgentNews line only when the
    keyword classifier doesn't recognize the event, so an unrecognized
    indicator still shows something instead of being dropped.
    """
    category = _economic_event_category(event_name)
    if category in _ECON_KOREAN_LABELS:
        return _ECON_KOREAN_LABELS[category]
    return _shorten(event_name, 60) if event_name else "경제지표"


# 카테고리별 시나리오 해석. cpi/pce/ppi는 원래부터 동일한 문구를 썼고,
# fomc/gdp/jolts/adp는 원래도 전용 분기가 없어 generic으로 빠졌던 것과
# 동일하다 -- 문구 자체는 하나도 바뀌지 않았다, 분류만 재사용 가능하게
# 정리한 것.
_ECON_INTERPRETATION_TEXT: dict[str, list[str]] = {
    "cpi": [
        "↓ 예상보다 낮음 → 2Y ↓ → Nasdaq/SOX ↑ → SOXL 강세 가능성",
        "≈ 예상 → 금리 반응 제한 → SOXL 중립",
        "↑ 예상보다 높음 → 2Y ↑ → Nasdaq/SOX ↓ → SOXL 약세 가능성",
    ],
    "payroll": [
        "↓ 예상보다 약함 → 2Y ↓ 가능 → Nasdaq/SOX ↑ 가능 → SOXL 우호적",
        "≈ 예상 → 금리 반응 제한 → SOXL 중립",
        "↑ 예상보다 강함 → 2Y ↑ 가능 → Nasdaq/SOX ↓ 가능 → SOXL 부담",
    ],
    "unemployment": [
        "↑ 예상보다 높음 → 2Y ↓ 가능 → Nasdaq/SOX ↑ 가능 → SOXL 우호적",
        "≈ 예상 → 금리 반응 제한 → SOXL 중립",
        "↓ 예상보다 낮음 → 2Y ↑ 가능 → Nasdaq/SOX ↓ 가능 → SOXL 부담",
    ],
    "retail_sales": [
        "↓ 예상보다 약함 → 2Y ↓ 가능 → SOXL 단기 우호적이나 경기둔화 여부 확인",
        "≈ 예상 → 금리 반응 제한 → SOXL 중립",
        "↑ 예상보다 강함 → 경기에는 긍정적이나 2Y 상승 시 SOXL 부담",
    ],
    "ism_pmi": [
        "↓ 예상보다 약함 → 2Y ↓ 가능하나 경기둔화 우려가 커지면 SOXL 부담",
        "≈ 예상 → 금리 반응 제한 → SOXL 중립",
        "↑ 예상보다 강함 → 경기에는 긍정적이나 2Y 상승 시 SOXL 부담",
    ],
    "generic": [
        "↓ 예상보다 완화적 → 2Y ↓ 가능 → Nasdaq/SOX ↑ 가능 → SOXL 우호적",
        "≈ 예상 → 금리 반응 제한 → SOXL 중립",
        "↑ 예상보다 긴축적 → 2Y ↑ 가능 → Nasdaq/SOX ↓ 가능 → SOXL 부담",
    ],
}
_ECON_INTERPRETATION_TEXT["pce"] = _ECON_INTERPRETATION_TEXT["cpi"]
_ECON_INTERPRETATION_TEXT["ppi"] = _ECON_INTERPRETATION_TEXT["cpi"]
_ECON_INTERPRETATION_TEXT["fomc"] = _ECON_INTERPRETATION_TEXT["generic"]
_ECON_INTERPRETATION_TEXT["gdp"] = _ECON_INTERPRETATION_TEXT["generic"]
_ECON_INTERPRETATION_TEXT["jolts"] = _ECON_INTERPRETATION_TEXT["generic"]
_ECON_INTERPRETATION_TEXT["adp"] = _ECON_INTERPRETATION_TEXT["generic"]


def _economic_interpretation(event_name: str) -> list[str]:
    """Return the requested lower/near/upper scenario interpretation."""
    category = _economic_event_category(event_name)
    return _ECON_INTERPRETATION_TEXT.get(category, _ECON_INTERPRETATION_TEXT["generic"])


# ── AgentNews "desk frame" 요약 (정규식 기반, 무료, LLM 미사용) ─────────────
#
# agentnews.md의 Finance/Macro 00:00 UTC 페이지는 일반적인 "CPI Consensus:
# X / Previous: Y" 형식의 경제지표 캘린더가 아니라, 자체 트레이딩 프레임
# ("falsifier", "the switch", "anchor" 등 고유 용어)을 매 사이클 채점하는
# 서술형 분석 리포트다 (실제 페이지 확인 결과). 이 스크립트는 LLM을 호출
# 하지 않으므로 완전한 번역은 불가능하다. 대신:
#   1) 페이지 맨 끝의 "**Watch** — 라벨 — 요약 · 라벨 — 요약..." 줄
#      (소스가 스스로 압축해 둔 한 줄 TL;DR)을 파싱하고,
#   2) 자주 나오는 영어 전문용어만 최선을 다해 한글로 치환한다.
# 숫자·bp·%·티커·고유명사는 그대로 둔다 (한국 금융 콘텐츠에서도 흔한
# 표기 방식). 처음 보는 표현은 치환되지 않고 영어로 남을 수 있다 --
# 완전한 번역이 아니라 "구조 파싱 + 부분 한글화"임을 감안할 것.
_AGENTNEWS_LABEL_KO = {
    "falsifier": "판정지표(falsifier)",
    "rates": "금리",
    "correction": "정정",
    "korea": "한국",
    "nfp": "고용(NFP)",
    "payrolls": "고용",
    "jobs": "고용",
    "the settle": "종가",
    "settle": "종가",
    "yen": "엔화",
    "oil": "유가",
    "cross-refs": "관련 지표",
    "cpi": "소비자물가(CPI)",
    "fomc": "FOMC",
    "dxy": "달러인덱스(DXY)",
}

# (정규식, 치환) 순서대로 적용 -- 더 구체적인 패턴을 먼저 배치.
_AGENTNEWS_TERM_KO = [
    (r"\bdoes[- ]not[- ]trip\b", "트리거 안 됨"),
    (r"\btrips?\b", "트리거됨"),
    (r"\bantecedents?\b", "선행조건"),
    (r"\bnot fired\b", "미발동"),
    (r"\bfired\b", "발동"),
    (r"\bRESPONDED\b", "반응함"),
    (r"\bINERT\b", "무반응"),
    (r"\bUNTESTABLE\b", "판정불가"),
    (r"\bSCORED\b", "채점됨"),
    (r"\bholds\b", "유지됨"),
    (r"\bheld\b", "유지"),
    (r"\bconfirms?\b", "확인"),
    (r"\bsessions?\b", "세션"),
    (r"\bsettles?(d)?\b", "종가"),
    (r"\bwatch\b", "주시"),
    (r"\bexcursion\b", "이탈폭"),
    (r"\bdivergence\b", "괴리"),
    (r"\bunchanged\b", "변동없음"),
    (r"\bsince\b", "이후"),
    (r"\btoday'?s?\b", "오늘"),
    (r"\bnone\b", "없음"),
    (r"\bmaterial\b", "유의미한"),
    (r"\brelative to\b", "대비"),
]


def _agentnews_translate_fragment(text: str) -> str:
    """Best-effort term substitution -- see module note above."""
    out = text
    for pattern, ko in _AGENTNEWS_TERM_KO:
        out = re.sub(pattern, ko, out, flags=re.IGNORECASE)
    return out


def _agentnews_frame_summary_ko(agent_text: str | None) -> list[str]:
    """
    Parse the trailing "**Watch** — label — takeaway · label — takeaway..."
    line, if present, into short Korean-labeled bullet lines. Returns an
    empty list when no Watch line is found (e.g. fetch failed, or a future
    edition changes format) so callers fall back cleanly instead of
    showing a broken partial parse.
    """
    if not agent_text:
        return []

    watch_match = re.search(r"\*\*Watch\*\*\s*(?:—|-)\s*(.+)", agent_text)
    if not watch_match:
        return []

    segments = [s.strip() for s in watch_match.group(1).split("·") if s.strip()]

    lines: list[str] = []
    for seg in segments:
        seg_match = re.match(r"\*\*(.+?)\*\*\s*(?:—|-)\s*(.+)", seg)
        if not seg_match:
            continue
        label_ko = _AGENTNEWS_LABEL_KO.get(seg_match.group(1).strip().lower(), seg_match.group(1).strip())
        takeaway_ko = _agentnews_translate_fragment(seg_match.group(2).strip().rstrip(". "))
        lines.append(f"· {label_ko}: {takeaway_ko}")

    return lines


def _agentnews_frame_headline_ko(frame_lines: list[str]) -> str | None:
    """Prefer the falsifier line (the core trading signal) for space-tight displays."""
    for line in frame_lines:
        if "판정지표" in line:
            return line
    return frame_lines[0] if frame_lines else None



# ---------------------------------------------------------------------------
# AgentNews 전체 Markdown -> 한국어 분석/요약
# ---------------------------------------------------------------------------
_AGENTNEWS_SUMMARY_SECTION_PATTERNS = [
    re.compile(r"^#{1,4}\s+(.+?)\s*$"),
    re.compile(r"^\*\*(.+?)\*\*\s*$"),
]

_AGENTNEWS_ANALYSIS_RULES = [
    (r"\b(hawkish|higher for longer|tightening|rate hike|rates? higher)\b", "금리 상승/긴축 부담"),
    (r"\b(dovish|rate cut|easing|lower rates?|disinflation)\b", "금리 하락/완화 기대"),
    (r"\b(inflation|cpi|ppi|pce|prices?)\b", "인플레이션"),
    (r"\b(recession|slowdown|weak demand|contraction)\b", "경기 둔화 위험"),
    (r"\b(growth|expansion|resilient|strong demand)\b", "성장/수요 견조"),
    (r"\b(ai|artificial intelligence|data cent(er|re)|gpu|semiconductor|chip)\b", "AI·반도체 수요"),
    (r"\b(capex|capital expenditure|spending)\b", "설비투자/CapEx"),
    (r"\b(yield|treasury|bond|term premium)\b", "채권금리"),
    (r"\b(dollar|dxy|usd)\b", "달러"),
    (r"\b(oil|brent|wti|energy)\b", "유가/에너지"),
    (r"\b(volatility|vix|risk[- ]off|risk[- ]on)\b", "위험선호/변동성"),
]


def _agentnews_clean_markdown_line(line: str) -> str:
    line = re.sub(r"`([^`]*)`", r"\1", line)
    line = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", line)
    line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)
    line = re.sub(r"[*_>#]+", " ", line)
    line = re.sub(r"\s+", " ", line).strip(" -•·—")
    return line.strip()


def _agentnews_sentence_score(text: str) -> int:
    """Rank sentences by information density rather than position alone."""
    low = text.lower()
    score = 0
    for pattern, _ in _AGENTNEWS_ANALYSIS_RULES:
        if re.search(pattern, low, re.I):
            score += 3
    if re.search(r"\d+(?:\.\d+)?\s*%|\d+(?:\.\d+)?\s*bp", text, re.I):
        score += 2
    if re.search(r"\b(why|because|therefore|however|but|vs\.?|versus|trigger|falsifier|signal)\b", low):
        score += 2
    if 45 <= len(text) <= 260:
        score += 1
    return score


def _agentnews_translate_sentence(text: str) -> str:
    """Conservative Koreanization: translate finance terms, preserve numbers/tickers."""
    out = _agentnews_translate_fragment(text)
    replacements = [
        (r"\bTreasury yields?\b", "미 국채금리"),
        (r"\bfront[- ]end\b", "단기금리 구간"),
        (r"\blong[- ]end\b", "장기금리 구간"),
        (r"\bsoft landing\b", "연착륙"),
        (r"\bhard landing\b", "경착륙"),
        (r"\bpricing\b", "시장 가격반영"),
        (r"\bpriced in\b", "선반영"),
        (r"\bexpectations?\b", "기대"),
        (r"\bearnings\b", "실적"),
        (r"\bguidance\b", "가이던스"),
        (r"\bbeat\b", "예상 상회"),
        (r"\bmiss\b", "예상 하회"),
        (r"\bdemand\b", "수요"),
        (r"\bsupply\b", "공급"),
        (r"\bmargins?\b", "마진"),
        (r"\brelative strength\b", "상대강도"),
        (r"\bdownside\b", "하방 위험"),
        (r"\bupside\b", "상방 여지"),
        (r"\brisk[- ]off\b", "위험회피"),
        (r"\brisk[- ]on\b", "위험선호"),
    ]
    for pattern, ko in replacements:
        out = re.sub(pattern, ko, out, flags=re.I)
    return re.sub(r"\s+", " ", out).strip()


def _agentnews_extract_candidate_lines(agent_text: str) -> list[str]:
    """Extract prose/bullets from the Markdown while dropping navigation/chrome."""
    if not agent_text:
        return []
    candidates: list[str] = []
    for raw in agent_text.splitlines():
        line = _agentnews_clean_markdown_line(raw)
        if not line or len(line) < 25:
            continue
        low = line.lower()
        if low in {"finance", "archive", "sources", "references", "table of contents"}:
            continue
        if re.fullmatch(r"[-=]{3,}", line):
            continue
        candidates.append(line)
    # de-duplicate while preserving order
    seen = set()
    out = []
    for x in candidates:
        key = re.sub(r"\s+", " ", x).lower()
        if key not in seen:
            seen.add(key)
            out.append(x)
    return out


def _agentnews_summary_ko(agent_text: str | None, max_points: int = 6) -> dict[str, Any]:
    """
    Produce a deterministic Korean summary/analysis from the *entire* verified
    00:00 UTC Markdown. No external AI/API is required, so GitHub Actions can
    always produce the section. The algorithm ranks information-dense lines,
    groups them by macro theme, and then derives a conditional SOXL implication.
    """
    if not agent_text:
        return {"available": False, "summary": [], "themes": [], "soxl_view": None}

    lines = _agentnews_extract_candidate_lines(agent_text)
    ranked = sorted(
        enumerate(lines),
        key=lambda p: (_agentnews_sentence_score(p[1]), -p[0]),
        reverse=True,
    )
    chosen = []
    seen_norm = set()
    for _, text in ranked:
        norm = re.sub(r"\W+", "", text.lower())
        if not norm or norm in seen_norm:
            continue
        seen_norm.add(norm)
        chosen.append(text)
        if len(chosen) >= max_points:
            break

    theme_hits: dict[str, int] = {}
    for text in lines:
        low = text.lower()
        for pattern, theme in _AGENTNEWS_ANALYSIS_RULES:
            if re.search(pattern, low, re.I):
                theme_hits[theme] = theme_hits.get(theme, 0) + 1

    themes = [k for k, _ in sorted(theme_hits.items(), key=lambda kv: (-kv[1], kv[0]))[:5]]

    rates_up = sum(1 for t in lines if re.search(r"hawkish|higher for longer|tightening|rate hike|yields? (?:rise|higher|up)", t, re.I))
    rates_down = sum(1 for t in lines if re.search(r"dovish|rate cut|easing|lower rates?|yields? (?:fall|lower|down)", t, re.I))
    semis_up = sum(1 for t in lines if re.search(r"ai|data cent(?:er|re)|gpu|semiconductor|chip|strong demand|capex", t, re.I))
    risk_off = sum(1 for t in lines if re.search(r"risk[- ]off|volatility|vix|recession|slowdown|weak demand", t, re.I))

    if rates_up > rates_down and risk_off >= semis_up:
        soxl_view = "하방 부담 우세: 금리/위험회피 신호가 반도체 수요 신호보다 강한지 확인"
    elif rates_down > rates_up and semis_up > risk_off:
        soxl_view = "상방 여지: 완화 기대와 AI·반도체 수요 신호가 함께 유지되는지 확인"
    elif semis_up > risk_off:
        soxl_view = "상방 조건 존재: 반도체 수요 신호는 긍정적이나 금리·밸류에이션 확인 필요"
    elif risk_off > semis_up:
        soxl_view = "하방 경계: 위험회피/경기둔화 신호가 반도체 수요 신호를 압도하는지 확인"
    else:
        soxl_view = "중립: 신호가 혼재되어 후속 금리·SOX 가격 반응 확인 필요"

    return {
        "available": bool(chosen),
        "summary": [_agentnews_translate_sentence(x) for x in chosen],
        "themes": themes,
        "soxl_view": soxl_view,
        "source_chars": len(agent_text),
        "source_lines": len(lines),
    }


def _agentnews_summary_section_ko(agent_text: str | None) -> list[str]:
    result = _agentnews_summary_ko(agent_text)
    if not result.get("available"):
        return ["• AgentNews 전체 Markdown을 분석할 수 있는 내용 없음"]

    lines = ["[AgentNews 전체 원문 분석·한글 요약]"]
    for i, text in enumerate(result["summary"], start=1):
        lines.append(f"{i}. {text}")
    if result.get("themes"):
        lines.append("• 핵심 테마: " + " · ".join(result["themes"]))
    if result.get("soxl_view"):
        lines.append("• SOXL 관점: " + result["soxl_view"])
    lines.append(
        f"• 분석 범위: 검증된 00:00 UTC Markdown {result.get('source_lines', 0)}개 문장/라인, "
        f"{result.get('source_chars', 0):,}자"
    )
    return lines


def build_economic_indicator_section(
    agent_text: str | None,
    today: dt.date,
    next_trade: dt.date,
    macro: dict[str, Any],
) -> list[str]:
    """
    Telegram 경제지표 섹션의 고정 구조:

    AgentNews 프레임 요약(정규식 기반 한글화, 주 콘텐츠)
      → 경제지표 캘린더 항목(있으면 보너스로 표시)
      → 실제 2Y Treasury 데이터
    """
    lines: list[str] = []

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑪ 오늘·다음 거래일 경제지표")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("")
    lines.append("[오늘]")
    lines.append(today.strftime("%m/%d"))

    # The report intentionally calls out the known 2026 Labor Day closure.
    if today == dt.date(2026, 9, 7):
        lines.append("• 미국 노동절 → 미국 주식시장 휴장")
    else:
        lines.append("• 미국 주식시장: 거래일 여부 확인 필요")

    lines.append("")
    lines.append("[다음 거래일]")
    lines.append(next_trade.strftime("%m/%d"))
    lines.append("")

    frame_lines = _agentnews_frame_summary_ko(agent_text)
    if frame_lines:
        lines.append("[AgentNews 프레임 요약 — 정규식 기반, 참고용]")
        lines.extend(frame_lines)
        lines.append("")

    all_events = _economic_event_lines(agent_text or "", next_trade)
    shown_events = all_events[:ECON_EVENTS_DISPLAY_LIMIT]
    extra_count = len(all_events) - len(shown_events)

    if shown_events:
        lines.append("[경제지표 캘린더 항목 감지]")
        for idx, item in enumerate(shown_events, start=1):
            raw_event = item["event"] or ""
            # 원문은 리포트에 넣지 않고 로그로만 남겨서, 실제로 보내는
            # 문구는 깔끔한 한글을 유지하면서도 나중에 GitHub Actions
            # 로그에서 AgentNews 원문과 대조 확인은 가능하게 한다.
            print(
                f"[econ] AgentNews 매칭 원문 "
                f"({_economic_event_category(raw_event)}): {raw_event!r}"
            )

            label = _economic_event_label(raw_event)
            consensus = item["consensus"] or "N/A"
            previous = item["previous"] or "N/A"

            lines.append(f"{idx}. {label}")
            lines.append(f"   예상치 {consensus}  ·  이전치 {previous}")
            for interpretation in _economic_interpretation(raw_event):
                lines.append(f"   {interpretation}")
            if idx < len(shown_events):
                lines.append("")

        if extra_count > 0:
            lines.append("")
            lines.append(f"…AgentNews에서 {extra_count}건 추가 감지(분량상 생략)")
        lines.append("")

    if not frame_lines and not shown_events:
        lines.append("• AgentNews: 확인 가능한 내용 없음")
        lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("실제 2Y 금리 데이터")
    lines.append("━━━━━━━━━━━━━━━━━━━━")

    y2 = macro.get("2Y Treasury")
    y2_date = macro.get("2Y Treasury date")
    y2_prev = macro.get("2Y Treasury previous")
    y2_prev_date = macro.get("2Y Treasury previous date")
    y2_bp = macro.get("2Y Treasury change_bp")
    y2_source = macro.get("2Y Treasury source") or "N/A"

    if y2 is None:
        lines.append("• 2Y Treasury: 데이터 수집 실패")
        lines.append(f"• Source: {y2_source}")
    else:
        date_text = y2_date.isoformat() if isinstance(y2_date, dt.date) else "N/A"
        prev_date_text = (
            y2_prev_date.isoformat()
            if isinstance(y2_prev_date, dt.date)
            else "N/A"
        )
        change_text = f"{y2_bp:+.1f}bp" if isinstance(y2_bp, (int, float)) else "N/A"

        lines.append(f"• 미국 2년물: {y2:.2f}%")
        lines.append(f"• 관측일: {date_text}")
        lines.append(
            f"• 직전 관측치: {y2_prev:.2f}% ({prev_date_text})"
            if isinstance(y2_prev, (int, float))
            else "• 직전 관측치: N/A"
        )
        lines.append(f"• 일간 변화: {change_text}")
        lines.append(f"• Source: {y2_source} — 실제 2년 만기 국채수익률")
        lines.append("• 해석: 2Y 하락은 일반적으로 성장주/SOXL에 우호적, 상승은 부담")

    return lines

def _agentnews_falsifier_tripped(agent_text: str | None) -> bool | None:
    """
    True if AgentNews's frame explicitly says the falsifier TRIPPED today,
    False if it explicitly says it did NOT trip, None if undetermined
    (fetch failed, or the phrase isn't present in the expected form).
    Scoped to a window right after the word "falsifier" so this can't
    accidentally match an unrelated trip/no-trip mention elsewhere on the
    page (e.g. a different factor's own trigger language).
    """
    if not agent_text:
        return None
    window_match = re.search(r"falsifier.{0,200}", agent_text, re.IGNORECASE | re.DOTALL)
    if not window_match:
        return None
    window = window_match.group(0)
    if re.search(r"does[- ]not[- ]trip", window, re.IGNORECASE):
        return False
    if re.search(r"\btrips?\b", window, re.IGNORECASE):
        return True
    return None


def scenario_analysis(soxl, macro, earnings, agent_text=None):
    """
    Adaptive daily scenario engine.

    It does not use fixed trigger sentences.  Instead it:
    1) measures the current market state,
    2) determines the direction and importance of each variable,
    3) builds bull/base/bear scenarios from today's dominant factors,
    4) derives scenario invalidation/transition conditions from the
       current level and distance of each variable.
    """
    def val(name):
        x = macro.get(name)
        return float(x) if isinstance(x, (int, float)) else None

    def fmt_pct(x):
        return "데이터 없음" if x is None else f"{x:+.2f}%"

    def fmt_num(x, digits=2):
        return "데이터 없음" if x is None else f"{x:.{digits}f}"

    close = soxl.get("close")
    r1 = soxl.get("ret_1d")
    r5 = soxl.get("ret_5d")
    r20 = soxl.get("ret_20d")
    ma20 = soxl.get("ma20")
    ma60 = soxl.get("ma60")
    ma200 = soxl.get("ma200")

    def dist(price, ma):
        if price is None or ma in (None, 0):
            return None
        return (price / ma - 1.0) * 100

    d20 = dist(close, ma20)
    d60 = dist(close, ma60)
    d200 = dist(close, ma200)

    vix = val("VIX")
    dxy = val("DXY")
    oil = val("Oil")
    y2 = val("2Y Treasury")
    y10 = val("10Y Treasury")
    nasdaq = val("Nasdaq 100")
    sox = val("SOX")

    # SOX/Nasdaq relative-strength proxy from available daily returns.
    # If the source does not provide returns, keep this factor neutral.
    sox_r1 = macro.get("SOX_1d")
    ndx_r1 = macro.get("Nasdaq 100_1d")
    rs_1d = None
    if isinstance(sox_r1, (int, float)) and isinstance(ndx_r1, (int, float)):
        rs_1d = sox_r1 - ndx_r1

    factors = []
    score = 0.0

    def add_factor(name, direction, importance, detail, evidence):
        factors.append({
            "name": name,
            "direction": direction,   # positive / negative / neutral
            "importance": importance, # 1~5
            "detail": detail,
            "evidence": evidence,
        })

    # --- Trend / price structure ---
    trend_points = 0
    if d20 is not None:
        trend_points += 1 if d20 > 0 else -1
    if d60 is not None:
        trend_points += 1 if d60 > 0 else -1
    if d200 is not None:
        trend_points += 1 if d200 > 0 else -1

    if trend_points >= 2:
        score += 3
        add_factor(
            "SOXL 추세",
            "positive", 5,
            "단기·중기 이동평균 위에서 거래되는 구조",
            f"20일선 {fmt_pct(d20)}, 60일선 {fmt_pct(d60)}, 200일선 {fmt_pct(d200)}"
        )
    elif trend_points <= -2:
        score -= 3
        add_factor(
            "SOXL 추세",
            "negative", 5,
            "주요 이동평균 아래에서 거래되는 구조",
            f"20일선 {fmt_pct(d20)}, 60일선 {fmt_pct(d60)}, 200일선 {fmt_pct(d200)}"
        )
    else:
        add_factor(
            "SOXL 추세",
            "neutral", 4,
            "이동평균 배열이 엇갈려 방향성이 완전히 정리되지 않음",
            f"20일선 {fmt_pct(d20)}, 60일선 {fmt_pct(d60)}, 200일선 {fmt_pct(d200)}"
        )

    # --- Momentum ---
    if r5 is not None:
        if r5 >= 4:
            score += 2
            add_factor("모멘텀", "positive", 4, "최근 5거래일 상승 탄력이 강함", f"5일 {fmt_pct(r5)}")
        elif r5 <= -4:
            score -= 2
            add_factor("모멘텀", "negative", 4, "최근 5거래일 하락 압력이 강함", f"5일 {fmt_pct(r5)}")
        else:
            add_factor("모멘텀", "neutral", 3, "최근 단기 수익률이 급격한 추세를 보이지 않음", f"5일 {fmt_pct(r5)}")

    # --- Volatility / VIX ---
    if vix is not None:
        if vix >= 25:
            score -= 3
            add_factor("VIX", "negative", 5, "변동성 스트레스가 높은 구간", f"VIX {fmt_num(vix)}")
        elif vix >= 20:
            score -= 1.5
            add_factor("VIX", "negative", 4, "위험회피 신호가 평상시보다 높은 구간", f"VIX {fmt_num(vix)}")
        elif vix <= 15:
            score += 1.5
            add_factor("VIX", "positive", 3, "시장 변동성 부담이 낮은 구간", f"VIX {fmt_num(vix)}")
        else:
            add_factor("VIX", "neutral", 2, "변동성은 중립적인 구간", f"VIX {fmt_num(vix)}")

    # --- Dollar ---
    if dxy is not None:
        if dxy >= 105:
            score -= 1.5
            add_factor("달러", "negative", 3, "강한 달러가 위험자산에 부담을 줄 수 있는 구간", f"DXY {fmt_num(dxy)}")
        elif dxy <= 100:
            score += 1
            add_factor("달러", "positive", 2, "달러 강세 부담이 상대적으로 낮은 구간", f"DXY {fmt_num(dxy)}")
        else:
            add_factor("달러", "neutral", 2, "달러 방향성이 뚜렷하지 않은 구간", f"DXY {fmt_num(dxy)}")

    # --- Rates ---
    if y10 is not None:
        if y10 >= 4.8:
            score -= 2
            add_factor("10년물 금리", "negative", 5, "장기금리 수준이 성장주 할인율에 부담", f"10Y {fmt_num(y10)}%")
        elif y10 <= 4.2:
            score += 1
            add_factor("10년물 금리", "positive", 3, "장기금리 부담이 상대적으로 낮음", f"10Y {fmt_num(y10)}%")
        else:
            add_factor("10년물 금리", "neutral", 4, "장기금리가 중간 영역에 있어 방향 확인이 필요", f"10Y {fmt_num(y10)}%")

    if y2 is not None:
        if y10 is not None and y2 > y10:
            score -= 1
            add_factor("금리곡선", "negative", 3, "단기금리가 장기금리보다 높은 역전 상태", f"2Y {fmt_num(y2)}%, 10Y {fmt_num(y10)}%")
        elif y10 is not None:
            add_factor("금리곡선", "neutral", 2, "2Y-10Y 관계는 보조 변수로 관찰", f"2Y {fmt_num(y2)}%, 10Y {fmt_num(y10)}%")

    # --- AgentNews falsifier (Jin's own framework's threshold-breach signal) ---
    # Direction comes from the reliable 2Y bp change already fetched from
    # Treasury/FRED (see fetch_2y_with_fallback) -- NOT from regex-parsing
    # AgentNews prose, which is best-effort only. AgentNews's own trip /
    # does-not-trip judgment instead sets how much WEIGHT this factor
    # carries: a trip means Jin's own framework judged today's move
    # significant enough to matter; a non-trip is confirmatory (anchor
    # holding) rather than a fresh directional push, so it stays low-weight
    # and does not move the score.
    falsifier_tripped = _agentnews_falsifier_tripped(agent_text)
    y2_chg = macro.get("2Y Treasury change_bp")
    y2_chg = float(y2_chg) if isinstance(y2_chg, (int, float)) else None

    if falsifier_tripped is True:
        if y2_chg is not None and y2_chg != 0:
            direction = "positive" if y2_chg < 0 else "negative"
            score += 2.5 if direction == "positive" else -2.5
            add_factor(
                "AgentNews Falsifier",
                direction, 5,
                "2Y 급변으로 falsifier 트리거 — front-end 이탈이 확인된 상태",
                f"2Y {y2_chg:+.1f}bp, 트리거됨"
            )
        else:
            add_factor(
                "AgentNews Falsifier",
                "neutral", 3,
                "falsifier 트리거됐으나 방향 판단에 필요한 2Y 변화폭 데이터 없음",
                "데이터 제한"
            )
    elif falsifier_tripped is False:
        add_factor(
            "AgentNews Falsifier",
            "neutral", 2,
            "falsifier 미트리거 — anchor 유지 상태(확인 신호, 점수에는 미반영)",
            f"2Y {fmt_num(y2_chg) if y2_chg is not None else 'N/A'}bp"
        )
    # falsifier_tripped is None (page unavailable or phrasing not matched) -> skip, no factor.

    # --- SOX / Nasdaq relative strength ---
    if rs_1d is not None:
        if rs_1d >= 1.0:
            score += 2
            add_factor("SOX 상대강도", "positive", 4, "반도체가 Nasdaq 대비 당일 상대적으로 강함", f"SOX-Nasdaq {rs_1d:+.2f}%p")
        elif rs_1d <= -1.0:
            score -= 2
            add_factor("SOX 상대강도", "negative", 4, "반도체가 Nasdaq 대비 당일 상대적으로 약함", f"SOX-Nasdaq {rs_1d:+.2f}%p")
        else:
            add_factor("SOX 상대강도", "neutral", 3, "반도체와 Nasdaq의 당일 상대강도가 크게 벌어지지 않음", f"SOX-Nasdaq {rs_1d:+.2f}%p")
    else:
        add_factor("SOX 상대강도", "neutral", 2, "상대강도 계산에 필요한 동일시점 수익률 데이터가 부족함", "데이터 제한")

    # --- Market direction ---
    if nasdaq is not None:
        # Price level alone is not directional, so use it only as context.
        add_factor("Nasdaq 100", "neutral", 2, "시장 전반 위험선호의 보조 확인 변수", f"지수 {fmt_num(nasdaq)}")

    # --- Oil ---
    if oil is not None:
        if oil >= 90:
            score -= 1
            add_factor("WTI", "negative", 2, "높은 유가가 인플레이션/금리 부담으로 연결될 수 있음", f"WTI {fmt_num(oil)}")
        else:
            add_factor("WTI", "neutral", 1, "유가가 현재 SOXL 방향의 핵심 변수로 보이지 않음", f"WTI {fmt_num(oil)}")

    # Dominant factors: importance first, then absolute directional impact.
    for f in factors:
        f["impact"] = f["importance"] * (1 if f["direction"] == "positive" else -1 if f["direction"] == "negative" else 0)

    dominant_pos = sorted(
        [f for f in factors if f["direction"] == "positive"],
        key=lambda x: (x["importance"], abs(x["impact"])),
        reverse=True
    )[:3]
    dominant_neg = sorted(
        [f for f in factors if f["direction"] == "negative"],
        key=lambda x: (x["importance"], abs(x["impact"])),
        reverse=True
    )[:3]

    if score >= 3:
        regime = "강세 우위"
    elif score <= -3:
        regime = "약세 우위"
    else:
        regime = "중립·혼조"

    # Reference probabilities are descriptive outputs from the rule engine,
    # not forecasts or trading recommendations.
    if score >= 5:
        probs = (55, 30, 15)
    elif score >= 3:
        probs = (45, 35, 20)
    elif score <= -5:
        probs = (15, 30, 55)
    elif score <= -3:
        probs = (20, 35, 45)
    else:
        probs = (30, 45, 25)

    def factor_phrase(items, fallback):
        if not items:
            return fallback
        return " + ".join(f["name"] for f in items)

    bull_support = factor_phrase(dominant_pos, "추세와 위험선호 지표의 동시 개선")
    bear_pressure = factor_phrase(dominant_neg, "추세 훼손과 위험회피 지표 악화")

    # Adaptive transition conditions. These are generated from today's
    # actual distances/levels rather than fixed sentences.
    bull_trigger = []
    bear_trigger = []
    bull_break = []
    bear_break = []

    if d20 is not None:
        bull_trigger.append(f"SOXL의 20일선 괴리율이 현재 {d20:+.2f}%에서 추가 개선")
        bear_trigger.append(f"SOXL이 20일선({fmt_num(ma20)}) 아래로 재진입")
    if d60 is not None:
        if d60 >= 0:
            bull_trigger.append(f"60일선 위 {d60:.2f}% 지지 유지")
            bear_break.append(f"60일선({fmt_num(ma60)}) 하향 이탈")
        else:
            bull_trigger.append(f"60일선({fmt_num(ma60)}) 회복 후 안착")
            bear_trigger.append(f"60일선 아래 약세가 지속")
    if d200 is not None:
        if d200 >= 0:
            bull_break.append(f"200일선({fmt_num(ma200)}) 하향 이탈")
        else:
            bull_trigger.append(f"200일선({fmt_num(ma200)}) 회복 시 중장기 추세 개선 확인")

    if vix is not None:
        if vix >= 20:
            bull_trigger.append(f"VIX {vix:.1f} 부근에서 안정·하락")
            bear_break.append(f"VIX가 현재 {vix:.1f}보다 추가 상승")
        else:
            bull_trigger.append(f"VIX가 현재 {vix:.1f} 부근의 낮은 변동성 유지")
            bear_trigger.append(f"VIX가 20선 위로 재상승")
    if dxy is not None:
        if dxy >= 105:
            bull_trigger.append(f"DXY {dxy:.1f}보다 의미 있게 하락")
        elif dxy <= 100:
            bear_trigger.append(f"DXY가 현재 {dxy:.1f}에서 재상승")
        else:
            bull_trigger.append(f"DXY가 현재 {dxy:.1f}에서 추가 상승하지 않음")

    if y10 is not None:
        if y10 >= 4.8:
            bull_trigger.append(f"10Y {y10:.2f}%의 상승 압력 완화")
            bear_trigger.append(f"10Y가 현재 {y10:.2f}%에서 추가 상승")
        elif y10 <= 4.2:
            bear_trigger.append(f"10Y가 {y10:.2f}%에서 재상승")
        else:
            bull_trigger.append(f"10Y가 현재 {y10:.2f}% 부근에서 안정")
            bear_trigger.append(f"10Y가 현재 {y10:.2f}%보다 상승")

    if rs_1d is not None:
        if rs_1d < 0:
            bull_trigger.append(f"SOX-Nasdaq 상대강도가 현재 {rs_1d:+.2f}%p에서 반전")
            bear_trigger.append(f"SOX가 Nasdaq 대비 약세를 확대")
        else:
            bull_trigger.append(f"SOX의 Nasdaq 대비 상대강도 {rs_1d:+.2f}%p 이상 유지")
            bear_trigger.append(f"SOX 상대강도가 음(-)으로 전환")

    if not bull_trigger:
        bull_trigger.append("추세·변동성·금리 변수 중 2개 이상이 동시에 개선되는지 확인")
    if not bear_trigger:
        bear_trigger.append("추세·변동성·금리 변수 중 2개 이상이 동시에 악화되는지 확인")
    if not bull_break:
        bull_break.append("주요 이동평균 재이탈과 위험회피 지표 동반 악화를 확인")
    if not bear_break:
        bear_break.append("주요 이동평균 회복과 위험회피 지표 완화를 확인")

    # Scenario-specific narratives adapt to dominant factors.
    bull_text = f"{bull_support}가 유지되면서 SOXL 추세가 추가 개선되는 경로."
    base_text = f"{factor_phrase(dominant_pos[:1], '상승 요인')}와 {factor_phrase(dominant_neg[:1], '하락 요인')}가 맞물려 방향성이 쉽게 확정되지 않는 경로."
    bear_text = f"{bear_pressure}가 이어지면서 SOXL의 주요 지지 구간이 훼손되는 경로."

    # Highest-importance variables for today's checklist.
    checklist = sorted(
        factors,
        key=lambda x: (x["importance"], abs(x["impact"])),
        reverse=True
    )[:6]

    return {
        "regime": regime,
        "score": score,
        "probabilities": probs,
        "factors": factors,
        "dominant_positive": dominant_pos,
        "dominant_negative": dominant_neg,
        "checklist": checklist,
        "bull_text": bull_text,
        "base_text": base_text,
        "bear_text": bear_text,
        "bull_trigger": bull_trigger[:4],
        "base_trigger": [
            "현재 가장 중요한 강세·약세 변수의 방향이 서로 엇갈리는지 확인",
            "SOXL이 주요 이동평균 주변에서 어느 쪽으로 이탈하는지 확인",
            "금리·VIX·달러 중 2개 이상이 같은 방향으로 움직이는지 확인",
        ],
        "bear_trigger": bear_trigger[:4],
        "bull_break": bull_break[:3],
        "bear_break": bear_break[:3],
        "bull_support": bull_support,
        "bear_pressure": bear_pressure,
        "earnings": earnings,
    }



def build_report(
    soxl,
    macro,
    earnings,
    agent_url=None,
    agent_text=None,
    today=None,
    next_trade=None,
):
    a = scenario_analysis(soxl, macro, earnings, agent_text)
    now_kst = datetime.now(timezone.utc).astimezone(
        timezone(timedelta(hours=9))
    )

    lines = []
    lines.append("📊 SOXL 일일 적응형 시나리오와 변수 정리")
    lines.append(f"기준시각: {now_kst:%Y-%m-%d %H:%M} KST")
    if agent_url:
        lines.append(
            f"AgentNews: 정확한 {today.isoformat() if today else 'target'} "
            f"00:00 UTC Markdown 검증 완료"
        )
        lines.append(f"AgentNews source: {agent_url}")
    else:
        lines.append(
            f"AgentNews: {today.isoformat() if today else 'target'} "
            "정확한 00:00 UTC update를 확인할 수 없음"
        )
        lines.append(
            "※ 다른 AgentNews update 시간으로 대체하지 않음"
        )
    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("① 오늘 시장 상황")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(
        f"• SOXL: {num(soxl.get('close'))} | 1일 {pct(soxl.get('ret_1d'))} | "
        f"5일 {pct(soxl.get('ret_5d'))} | 20일 {pct(soxl.get('ret_20d'))}"
    )
    lines.append(
        f"• 이동평균 괴리: 20일선 {pct(soxl.get('ma20_dist'))} | "
        f"60일선 {pct(soxl.get('ma60_dist'))} | 200일선 {pct(soxl.get('ma200_dist'))}"
    )
    for key in ["2Y Treasury", "10Y Treasury", "VIX", "DXY", "Oil"]:
        if key in macro:
            lines.append(
                f"• {key}: {num(macro.get(key))} "
                f"(전일比 {_macro_change_text(key, macro)})"
            )

    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("② 오늘의 종합 판단")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"현재 상태: {a['regime']}")
    lines.append(f"적응형 시장점수: {a['score']:+.1f}")
    frame_headline = _agentnews_frame_headline_ko(_agentnews_frame_summary_ko(agent_text))
    if frame_headline:
        lines.append(f"참고(AgentNews 프레임): {frame_headline.lstrip('· ').strip()}")
    lines.extend(_agentnews_summary_section_ko(agent_text))
    lines.append(
        "→ 오늘 데이터에서 영향도가 가장 큰 변수들을 기준으로 "
        "강세·기준·약세 경로를 매일 다시 구성합니다."
    )

    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("③ 주요 변수의 영향 방향 · 중요도")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    for f in sorted(a["factors"], key=lambda x: x["importance"], reverse=True):
        icon = "🟢" if f["direction"] == "positive" else "🔴" if f["direction"] == "negative" else "🟡"
        direction = "상방" if f["direction"] == "positive" else "하방" if f["direction"] == "negative" else "중립"
        lines.append(
            f"{icon} {f['name']} | {direction} | 중요도 {f['importance']}/5"
        )
        lines.append(f"   {f['detail']} ({f['evidence']})")

    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("④ 강세 시나리오")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"참고 가능성: {a['probabilities'][0]}%")
    lines.append(f"• {a['bull_text']}")
    lines.append("• 오늘의 강세 핵심: " + a["bull_support"])
    lines.append("• 강세로 전환하려면:")
    for x in a["bull_trigger"]:
        lines.append(f"  - {x}")
    lines.append("• 강세 시나리오가 깨지는 조건:")
    for x in a["bull_break"]:
        lines.append(f"  - {x}")

    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑤ 기준 시나리오")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"참고 가능성: {a['probabilities'][1]}%")
    lines.append(f"• {a['base_text']}")
    for x in a["base_trigger"]:
        lines.append(f"• 체크: {x}")

    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑥ 약세 시나리오")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"참고 가능성: {a['probabilities'][2]}%")
    lines.append(f"• {a['bear_text']}")
    lines.append("• 오늘의 약세 핵심: " + a["bear_pressure"])
    lines.append("• 약세로 전환하려면:")
    for x in a["bear_trigger"]:
        lines.append(f"  - {x}")
    lines.append("• 약세 시나리오가 깨지는 조건:")
    for x in a["bear_break"]:
        lines.append(f"  - {x}")

    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑦ 오늘 반드시 체크할 변수")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    for i, f in enumerate(a["checklist"], 1):
        icon = "🟢" if f["direction"] == "positive" else "🔴" if f["direction"] == "negative" else "🟡"
        lines.append(f"{i}. {icon} {f['name']} — 중요도 {f['importance']}/5")
        lines.append(f"   {f['evidence']}")

    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑧ 시나리오 전환 트리거")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("🟢 강세 전환")
    for x in a["bull_trigger"]:
        lines.append(f"  • {x}")
    lines.append("🟡 중립 유지")
    for x in a["base_trigger"]:
        lines.append(f"  • {x}")
    lines.append("🔴 약세 전환")
    for x in a["bear_trigger"]:
        lines.append(f"  • {x}")

    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑨ 반도체 실적 이벤트")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    if earnings:
        for e in earnings[:8]:
            lines.append(f"• {e}")
    else:
        lines.append("• 현재 수집된 주요 구성종목 실적 이벤트 없음")

    # ---------------------------------------------------------
    # ⑪ 경제지표
    # ---------------------------------------------------------
    if agent_text is not None and today is not None and next_trade is not None:
        economic_lines = build_economic_indicator_section(
            agent_text,
            today,
            next_trade,
            macro,
        )
        lines.extend(economic_lines)

    return "\n".join(lines)


def send_telegram(text: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("Telegram secrets are missing.")
    url = TELEGRAM_URL.format(token=token)
    # Telegram max message length ~4096; split safely.
    chunks = [text[i:i+3900] for i in range(0, len(text), 3900)]
    for chunk in chunks:
        r = requests.post(url, json={"chat_id": chat_id, "text": chunk}, timeout=25)
        r.raise_for_status()


def refresh_kakao_access_token() -> str:
    client_id = os.getenv("KAKAO_REST_API_KEY", "").strip()
    client_secret = os.getenv("KAKAO_CLIENT_SECRET", "").strip()
    refresh_token = os.getenv("KAKAO_REFRESH_TOKEN", "").strip()
    if not client_id or not refresh_token:
        raise RuntimeError("Kakao secrets are missing: KAKAO_REST_API_KEY and KAKAO_REFRESH_TOKEN.")
    data = {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh_token}
    if client_secret:
        data["client_secret"] = client_secret
    r = requests.post(KAKAO_TOKEN_URL, data=data, timeout=25)
    r.raise_for_status()
    return r.json()["access_token"]


def send_kakao(text: str) -> None:
    access = refresh_kakao_access_token()
    # build_kakao_report() already fits the text inside KAKAO_TEXT_LIMIT, but
    # this hard cap stays as a last-resort safety net so a send can never
    # fail (or get silently truncated by Kakao) from an oversized payload.
    compact = text[:KAKAO_TEXT_LIMIT]
    template = {
        "object_type": "text",
        "text": compact,
        "link": {
            "web_url": "https://agentnews.md/finance",
            "mobile_web_url": "https://agentnews.md/finance",
        },
    }
    r = requests.post(
        KAKAO_SEND_URL,
        headers={"Authorization": f"Bearer {access}"},
        data={"template_object": json.dumps(template, ensure_ascii=False)},
        timeout=25,
    )
    r.raise_for_status()


def _shorten(text: str, max_len: int) -> str:
    """Hard-cap a single line so one long fact can't blow the whole budget."""
    text = text.strip()
    if len(text) <= max_len:
        return text
    return text[: max(max_len - 1, 0)].rstrip() + "…"


def _fit_section_lines(header: str, items: list[str], budget: int) -> str:
    """
    Fit as many WHOLE item lines as possible under `budget` characters
    (header included). Items are never cut mid-line; anything left over
    is dropped and replaced with a short "…외 N건" marker so the omission
    is visible instead of silently disappearing.
    """
    lines = [header]
    used = len(header)
    dropped = 0

    for item in items:
        cost = len(item) + 1  # +1 for the newline placed before it
        if used + cost <= budget:
            lines.append(item)
            used += cost
        else:
            dropped += 1

    if dropped:
        marker = f"…외 {dropped}건"
        if used + len(marker) + 1 <= budget:
            lines.append(marker)

    return "\n".join(lines)


def _distribute_budget(lengths: list[int], total_budget: int) -> list[int]:
    """
    Water-filling allocation across sections: a section already shorter
    than an equal share keeps its full natural length, and whatever is
    left over is split evenly among the remaining (longer) sections. This
    is what stops one verbose section (e.g. triggers) from crowding every
    other section out of a fixed-size message.
    """
    n = len(lengths)
    allocation = [0] * n
    remaining_idx = list(range(n))
    remaining_budget = total_budget

    while remaining_idx:
        share = remaining_budget // len(remaining_idx)
        settled = [i for i in remaining_idx if lengths[i] <= share]
        if not settled:
            for i in remaining_idx:
                allocation[i] = share
            break
        for i in settled:
            allocation[i] = lengths[i]
            remaining_budget -= lengths[i]
            remaining_idx.remove(i)

    return allocation


def build_kakao_report(
    soxl: dict[str, Any],
    macro: dict[str, Any],
    earnings: list[EarningsEvent],
    analysis: dict[str, Any],
    agent_text: str | None,
    today: dt.date,
    next_trade: dt.date,
    limit: int = KAKAO_TEXT_LIMIT,
) -> str:
    """
    카카오톡 '나에게 보내기'는 text 필드 글자수 한도가 {limit}자다.

    ① 오늘 시장 상황은 요약하지 않고 그대로(SOXL 수익률 + 이동평균 괴리 +
    2Y/10Y/VIX/DXY/Oil, 각각 전일比 변동 포함) 최우선으로 포함한다. 남는
    공간은 트리거/실적/경제지표 세 항목에 공평하게 배분해서, 어느 한
    항목도 나머지를 완전히 밀어내지 않고 셋 다 메시지에 남도록 한다.
    (시장 항목이 예외적으로 너무 길어져 세 항목이 최소 공간조차 못 받는
    극단적인 경우에만, 시장 항목도 줄 단위로 자른다.) 마지막에는 무슨
    일이 있어도 {limit}자를 넘지 않도록 한 번 더 강제로 자른다.
    """
    a = analysis

    market_items = [
        _shorten(
            f"SOXL {num(soxl.get('close'))} | 1일 {pct(soxl.get('ret_1d'))} · "
            f"5일 {pct(soxl.get('ret_5d'))} · 20일 {pct(soxl.get('ret_20d'))}",
            90,
        ),
        _shorten(
            f"이평괴리 20일선 {pct(soxl.get('ma20_dist'))} · "
            f"60일선 {pct(soxl.get('ma60_dist'))} · 200일선 {pct(soxl.get('ma200_dist'))}",
            90,
        ),
    ]
    macro_labels = {"2Y Treasury": "2Y", "10Y Treasury": "10Y", "VIX": "VIX", "DXY": "DXY", "Oil": "Oil"}
    for key in ["2Y Treasury", "10Y Treasury", "VIX", "DXY", "Oil"]:
        if key not in macro:
            continue
        market_items.append(
            _shorten(
                f"{macro_labels[key]} {num(macro.get(key))}"
                f"({_macro_change_text(key, macro)})",
                40,
            )
        )

    trigger_items = []
    if a.get("bull_trigger"):
        trigger_items.append(_shorten(f"🟢 강세전환: {a['bull_trigger'][0]}", 80))
    if a.get("bear_trigger"):
        trigger_items.append(_shorten(f"🔴 약세전환: {a['bear_trigger'][0]}", 80))
    if not trigger_items:
        trigger_items.append("뚜렷한 트리거 없음")

    earnings_items = []
    for e in earnings[:4]:
        try:
            date_label = dt.date.fromisoformat(e.date).strftime("%m/%d")
        except ValueError:
            date_label = e.date
        eps = f" EPS {e.eps_est:.2f}" if e.eps_est is not None else ""
        earnings_items.append(_shorten(f"{e.ticker} {date_label}{eps}", 60))
    if not earnings_items:
        earnings_items.append("예정된 실적 이벤트 없음")

    econ_items = []
    if today == dt.date(2026, 9, 7):
        econ_items.append("오늘(휴장): 미국 노동절")
    frame_headline = _agentnews_frame_headline_ko(_agentnews_frame_summary_ko(agent_text))
    if frame_headline:
        econ_items.append(_shorten(frame_headline, 80))
    next_events = _economic_event_lines(agent_text or "", next_trade)[:2]
    if next_events:
        econ_items.append(f"다음거래일({next_trade.strftime('%m/%d')}):")
        for item in next_events:
            event = _economic_event_label(item.get("event") or "")
            consensus = item.get("consensus") or "N/A"
            econ_items.append(_shorten(f"· {event} (예상 {consensus})", 70))
    if not econ_items:
        econ_items.append("예정된 주요 지표 없음")

    # ① 시장 상황은 요약 대상에서 제외 — 항상 완전한 형태로 먼저 확정한다.
    market_header = "[시장]"
    market_block_full = "\n".join([market_header, *market_items])

    other_sections = [
        ("[트리거]", trigger_items),
        ("[실적]", earnings_items),
        ("[경제지표]", econ_items),
    ]
    other_blocks_full = ["\n".join([header, *items]) for header, items in other_sections]
    sep_len = len(other_blocks_full)  # market-others 1개 + others 사이 2개 = 3개 개행

    # 극단적인 경우를 위한 안전장치: 시장 항목이 너무 길어 나머지 세
    # 항목이 최소 공간조차 못 받게 되면, 그때만 시장 항목도 줄 단위로
    # 자른다. 평소(전형적인 시세 데이터)에는 이 분기를 타지 않는다.
    min_other_reserve = 80
    market_budget_cap = max(limit - min_other_reserve - sep_len, len(market_header))
    if len(market_block_full) > market_budget_cap:
        market_block = _fit_section_lines(market_header, market_items, market_budget_cap)
    else:
        market_block = market_block_full

    budget_for_others = max(limit - len(market_block) - sep_len, 0)
    lengths = [len(b) for b in other_blocks_full]

    if sum(lengths) <= budget_for_others:
        fitted_others = other_blocks_full
    else:
        allocation = _distribute_budget(lengths, budget_for_others)
        fitted_others = [
            _fit_section_lines(header, items, alloc)
            for (header, items), alloc in zip(other_sections, allocation)
        ]

    return "\n".join([market_block, *fitted_others])[:limit]



def build_json_report(
    soxl: dict[str, Any],
    macro: dict[str, Any],
    earnings: list[EarningsEvent],
    agent_url: str | None = None,
    agent_text: str | None = None,
    today: dt.date | None = None,
    next_trade: dt.date | None = None,
) -> dict[str, str]:
    """Build the requested machine-parseable Telegram/Kakao JSON payload.

    The report is generated only from the verified AgentNews Markdown and the
    market/technical data already collected by this script.  No URLs,
    disclaimers, or source sections are included in either user-facing field.
    """
    analysis = scenario_analysis(soxl, macro, earnings, agent_text)

    def pct0(v):
        return "N/A" if v is None else f"{float(v):+.1f}%"

    def num1(v):
        return "N/A" if v is None else f"{float(v):.1f}"

    def prob_text():
        p = analysis["probabilities"]
        return f"강세 {p[0]}% / 기준 {p[1]}% / 약세 {p[2]}%"

    frame = _agentnews_frame_headline_ko(_agentnews_frame_summary_ko(agent_text))
    summary = _agentnews_summary_ko(agent_text)
    themes = " · ".join(summary.get("themes", [])[:4]) if summary.get("themes") else "시장·금리·반도체 신호 혼재"

    # [1] Macro/semiconductor view: prioritize AgentNews's actual content and
    # then connect it to the collected rates/market state.
    macro_bits = []
    if frame:
        macro_bits.append(frame.lstrip("· ").strip())
    if themes:
        macro_bits.append(f"핵심 테마: {themes}")
    y2 = macro.get("2Y Treasury")
    y10 = macro.get("10Y Treasury")
    vix = macro.get("VIX")
    dxy = macro.get("DXY")
    sox_rs = macro.get("SOX_1d")
    ndx_rs = macro.get("Nasdaq 100_1d")
    if y2 is not None or y10 is not None:
        macro_bits.append(
            f"금리: 2Y {num1(y2)}%, 10Y {num1(y10)}% → 성장주/SOXL 할인율 부담을 확인"
        )
    if vix is not None or dxy is not None:
        macro_bits.append(f"위험환경: VIX {num1(vix)}, DXY {num1(dxy)}")
    if sox_rs is not None and ndx_rs is not None:
        macro_bits.append(f"반도체 상대강도: SOX {sox_rs:+.1f}% vs Nasdaq {ndx_rs:+.1f}%")

    bull = (
        f"{analysis['bull_text']} "
        f"트리거: {'; '.join(analysis['bull_trigger'][:3])}. "
        f"무효화: {'; '.join(analysis['bull_break'][:2])}."
    )
    base = (
        f"{analysis['base_text']} "
        f"체크: {'; '.join(analysis['base_trigger'][:3])}."
    )
    bear = (
        f"{analysis['bear_text']} "
        f"트리거: {'; '.join(analysis['bear_trigger'][:3])}. "
        f"무효화: {'; '.join(analysis['bear_break'][:2])}."
    )

    # Exactly 5 checklist variables, with concrete upcoming events first.
    checklist = []
    for f in analysis.get("checklist", []):
        if len(checklist) >= 5:
            break
        checklist.append(f"{f['name']}: {f['evidence']}")
    for e in earnings:
        if len(checklist) >= 5:
            break
        try:
            d = dt.date.fromisoformat(e.date).strftime("%m/%d")
        except Exception:
            d = e.date
        item = f"{d} {e.ticker} 실적"
        if e.eps_est is not None:
            item += f" EPS 예상 {e.eps_est:.2f}"
        if item not in checklist:
            checklist.append(item)
    checklist = checklist[:5]
    if not checklist:
        checklist = ["2Y·10Y 금리", "VIX", "SOX 상대강도", "SOXL 이동평균", "주요 반도체 실적"]

    # Keep Telegram readable and focused on the requested four sections.
    t = []
    t.append("📊 SOXL 주간 적응형 시나리오")
    t.append("━━━━━━━━━━━━━━━━━━━━")
    t.append("[1] 거시 & 반도체 시황 요약")
    t.extend(f"• {x}" for x in macro_bits[:5])
    t.append("")
    t.append("[2] 핵심 지표 현황")
    t.append(
        f"• SOXL {num1(soxl.get('close'))} | 1일 {pct0(soxl.get('ret_1d'))} | "
        f"5일 {pct0(soxl.get('ret_5d'))} | 20일 {pct0(soxl.get('ret_20d'))}"
    )
    t.append(
        f"• 이평 괴리 20일 {pct0(soxl.get('ma20_dist'))} | "
        f"60일 {pct0(soxl.get('ma60_dist'))} | 200일 {pct0(soxl.get('ma200_dist'))}"
    )
    t.append(
        f"• 2Y {num1(y2)}%({_macro_change_text('2Y Treasury', macro)}) | "
        f"10Y {num1(y10)}%({_macro_change_text('10Y Treasury', macro)}) | "
        f"VIX {num1(vix)}({_macro_change_text('VIX', macro)}) | DXY {num1(dxy)}({_macro_change_text('DXY', macro)})"
    )
    t.append(f"• 시나리오 상태: {analysis['regime']} | {prob_text()}")
    t.append("")
    t.append("[3] SOXL 3대 시나리오")
    t.append(f"🟢 강세 {analysis['probabilities'][0]}% — {bull}")
    t.append(f"🟡 기준 {analysis['probabilities'][1]}% — {base}")
    t.append(f"🔴 약세 {analysis['probabilities'][2]}% — {bear}")
    t.append("")
    t.append("[4] 금주 핵심 체크 변수")
    for i, x in enumerate(checklist, 1):
        t.append(f"{i}. {x}")

    # Kakao: construct from the requested fields only, then hard-cap at 380.
    k = []
    k.append(f"📊 SOXL 주간 | {prob_text()}")
    k.append(f"SOXL {num1(soxl.get('close'))} | 1일 {pct0(soxl.get('ret_1d'))} | 5일 {pct0(soxl.get('ret_5d'))}")
    k.append(f"금리 2Y {num1(y2)}% / 10Y {num1(y10)}% · VIX {num1(vix)}")
    k.append(f"🟢 {analysis['probabilities'][0]}%: {'; '.join(analysis['bull_trigger'][:1])}")
    k.append(f"🟡 {analysis['probabilities'][1]}%: 금리·SOX 방향 엇갈림 여부")
    k.append(f"🔴 {analysis['probabilities'][2]}%: {'; '.join(analysis['bear_trigger'][:1])}")
    top_checks = checklist[:2]
    k.append("체크: " + " / ".join(top_checks))
    kakaotalk = "\n".join(k)
    if len(kakaotalk) > KAKAO_TEXT_LIMIT:
        # Preserve complete lines where possible; if still too long, shorten
        # only the two long scenario trigger lines.
        k2 = [k[0], k[1], k[2], _shorten(k[3], 70), _shorten(k[4], 65), _shorten(k[5], 70), _shorten(k[6], 95)]
        kakaotalk = "\n".join(k2)
    kakaotalk = kakaotalk[:KAKAO_TEXT_LIMIT]

    return {"telegram": "\n".join(t), "kakaotalk": kakaotalk}


def already_sent_today_via_github_actions(now_utc: dt.datetime) -> bool:
    """
    True if an earlier scheduled run of this same GitHub Actions workflow
    already completed successfully today (UTC calendar date). Manual
    workflow_dispatch runs bypass this guard and always publish.

    The workflow schedules two triggers (00:30 and 01:45 UTC) because
    GitHub's own docs note that scheduled runs "can be delayed... [or]
    workflow runs being dropped" under load. Two triggers only helps if
    running both doesn't send the Telegram/Kakao report twice, hence this
    check via GitHub's own Actions REST API using the auto-provided
    GITHUB_TOKEN -- no extra secret needed.

    Always returns False outside GitHub Actions (e.g. a local run) or if
    the check itself fails for any reason, so this can only ever cause an
    extra send, never a wrongly-skipped one.
    """
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    workflow_name = os.environ.get("GITHUB_WORKFLOW")
    current_run_id = os.environ.get("GITHUB_RUN_ID")
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip().lower()

    # Manual "Run workflow" executions are explicit user requests.
    # They must ALWAYS publish, even if today's scheduled run already
    # published successfully, so bypass the scheduled duplicate guard.
    if event_name == "workflow_dispatch":
        print("Manual workflow_dispatch run detected; bypassing duplicate-send guard.")
        return False

    if not (token and repo and workflow_name and current_run_id):
        return False

    try:
        r = requests.get(
            f"https://api.github.com/repos/{repo}/actions/runs",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            params={"status": "success", "per_page": 20},
            timeout=15,
        )
        r.raise_for_status()
        runs = r.json().get("workflow_runs", [])
    except Exception as e:
        print(f"Duplicate-run check failed ({e}); proceeding as normal.")
        return False

    today_utc = now_utc.date()
    for run in runs:
        if str(run.get("id")) == str(current_run_id):
            continue
        if run.get("name") != workflow_name:
            continue
        started = run.get("run_started_at") or run.get("created_at")
        if not started:
            continue
        try:
            run_date = datetime.fromisoformat(started.replace("Z", "+00:00")).date()
        except ValueError:
            continue
        if run_date == today_utc:
            print(f"Earlier successful run found today (run id {run.get('id')}).")
            return True

    return False


def main() -> int:
    now_utc = utc_now()
    today, next_trade = target_dates(now_utc)

    print(f"Target report date (KST): {today.isoformat()}")
    print(f"Next US trading day: {next_trade.isoformat()}")

    if already_sent_today_via_github_actions(now_utc):
        print("Today's report was already sent by an earlier run. Skipping.")
        return 0


    agentnews_deadline = now_utc.replace(
        hour=AGENTNEWS_RETRY_DEADLINE_UTC[0],
        minute=AGENTNEWS_RETRY_DEADLINE_UTC[1],
        second=0,
        microsecond=0,
    )
    # See AGENTNEWS_WEEKEND_RETRY_DEADLINE_UTC above for why weekends get a
    # much shorter retry window instead of the full weekday hour.
    if today.weekday() >= 5:  # Saturday=5, Sunday=6
        agentnews_deadline = now_utc.replace(
            hour=AGENTNEWS_WEEKEND_RETRY_DEADLINE_UTC[0],
            minute=AGENTNEWS_WEEKEND_RETRY_DEADLINE_UTC[1],
            second=0,
            microsecond=0,
        )
    # If the job is somehow already past the deadline clock time when it
    # starts (e.g. a manual workflow_dispatch run later in the day), don't
    # retry toward today's already-past deadline -- just try once.
    if agentnews_deadline <= now_utc:
        agentnews_deadline = now_utc

    agent_url, agent_text = fetch_agentnews_00z_with_retry(today, agentnews_deadline)
    if agent_url and agent_text:
        _agentnews_summary = _agentnews_summary_ko(agent_text)
        print(
            "AgentNews Korean analysis ready: "
            f"{_agentnews_summary.get('source_lines', 0)} lines / "
            f"{_agentnews_summary.get('source_chars', 0):,} chars / "
            f"themes={_agentnews_summary.get('themes', [])}"
        )
    soxl = technical_snapshot()
    macro = fetch_macro()

    if not soxl:
        raise RuntimeError("SOXL technical data could not be loaded.")

    soxl["ma20_dist"] = relative_position(soxl.get("close"), soxl.get("ma20"))
    soxl["ma60_dist"] = relative_position(soxl.get("close"), soxl.get("ma60"))
    soxl["ma200_dist"] = relative_position(soxl.get("close"), soxl.get("ma200"))
    soxl["ret_1d"] = soxl.get("ret1")
    soxl["ret_5d"] = soxl.get("ret5")
    soxl["ret_20d"] = soxl.get("ret20")

    macro["SOX_1d"] = safe_ret(MACRO_TICKERS["SOX"], 1)
    macro["Nasdaq 100_1d"] = safe_ret(MACRO_TICKERS["Nasdaq"], 1)
    macro["Nasdaq 100"] = macro.get("Nasdaq")

    holdings = parse_holdings_from_direxion()
    earnings = earnings_scan(holdings, today, next_trade)

    payload = build_json_report(
        soxl,
        macro,
        earnings,
        agent_url=agent_url,
        agent_text=agent_text,
        today=today,
        next_trade=next_trade,
    )
    # Persist exactly one JSON object so downstream jobs can json.loads() it.
    payload_json = json.dumps(payload, ensure_ascii=False, indent=2)
    Path("latest_soxl_report.json").write_text(payload_json, encoding="utf-8")
    # Keep the legacy text artifact too, but make it Telegram-only.
    Path("latest_soxl_report.txt").write_text(payload["telegram"], encoding="utf-8")
    print("JSON report saved: latest_soxl_report.json")

    errors = []

    try:
        print("Sending Telegram...")
        send_telegram(payload["telegram"])
        print("Telegram send completed.")
    except Exception as e:
        errors.append(f"Telegram: {type(e).__name__}: {e}")

    try:
        print(f"Kakao report length: {len(payload['kakaotalk'])}/{KAKAO_TEXT_LIMIT} characters")
        print("Sending KakaoTalk...")
        send_kakao(payload["kakaotalk"])
        print("KakaoTalk send completed.")
    except Exception as e:
        errors.append(f"Kakao: {type(e).__name__}: {e}")

    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1

    print("All notifications sent successfully.")
    print(payload_json)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
