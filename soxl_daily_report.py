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
import json
import math
import os
import re
import sys
from pathlib import Path
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import pandas as pd
import requests
import yfinance as yf
from bs4 import BeautifulSoup
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")
UTC = dt.timezone.utc

AGENTNEWS_BASE = "https://agentnews.md"
DIREXION_URL = "https://www.direxion.com/product/daily-semiconductor-bull-bear-3x-etfs"
TELEGRAM_URL = "https://api.telegram.org/bot{token}/sendMessage"
KAKAO_TOKEN_URL = "https://kauth.kakao.com/oauth/token"
KAKAO_SEND_URL = "https://kapi.kakao.com/v2/api/talk/memo/default/send"

SOXL = "SOXL"
MACRO_TICKERS = {
    "2Y Treasury": "^IRX",       # 13-week proxy when direct 2Y is unavailable
    "10Y Treasury": "^TNX",
    "DXY": "DX-Y.NYB",
    "Oil": "CL=F",
    "Nasdaq": "^IXIC",
    "SOX": "^SOX",
    "VIX": "^VIX",
}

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
    """Today and next US trading day. Uses NYSE weekday/holiday approximation."""
    ny = now_utc.astimezone(ET).date()
    # US holiday calendar needed only for common fixed/known holidays.
    # Sep 7 2026 is Labor Day; generic weekday logic is augmented below.
    holidays = {
        dt.date(2026, 1, 1), dt.date(2026, 1, 19), dt.date(2026, 2, 16),
        dt.date(2026, 4, 3), dt.date(2026, 5, 25), dt.date(2026, 6, 19),
        dt.date(2026, 7, 3), dt.date(2026, 9, 7), dt.date(2026, 11, 26),
        dt.date(2026, 12, 25),
    }
    d = ny + dt.timedelta(days=1)
    while d.weekday() >= 5 or d in holidays:
        d += dt.timedelta(days=1)
    return ny, d


def fetch_agentnews_00z(target: dt.date) -> tuple[str | None, str]:
    """Try the exact 00:00 UTC update. Never substitute another update time."""
    url = f"{AGENTNEWS_BASE}/finance/updates/{target.isoformat()}-00/"
    try:
        r = http_get(url, headers={**HEADERS, "Accept": "text/markdown,text/html"})
        text = BeautifulSoup(r.text, "html.parser").get_text("\n", strip=True)
        return url, text
    except Exception:
        return None, (
            f"EXACT 00:00 UTC AgentNews update unavailable for {target.isoformat()}. "
            "No other AgentNews update time was substituted."
        )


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


def fetch_macro() -> dict[str, float | None]:
    result = {}
    for name, ticker in MACRO_TICKERS.items():
        result[name] = last_close(ticker)
    # Direct 2Y via Yahoo often isn't available. Use ^IRX as a transparent proxy.
    result["2Y note"] = "Yahoo ^IRX is a short-rate proxy; verify direct 2Y before trading decisions."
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


def scenario_text(tech: dict[str, Any], macro: dict[str, Any], earnings: list[EarningsEvent]) -> tuple[str, str, str]:
    c = tech.get("close")
    ma20 = tech.get("ma20")
    ma60 = tech.get("ma60")
    ma200 = tech.get("ma200")
    sox = macro.get("SOX")
    nasdaq = macro.get("Nasdaq")
    vix = macro.get("VIX")
    oil = macro.get("Oil")
    dxy = macro.get("DXY")

    score = 0
    reasons = []
    if c and ma20:
        if c > ma20: score += 1; reasons.append("SOXL > 20MA")
        else: score -= 1; reasons.append("SOXL < 20MA")
    if c and ma60:
        if c > ma60: score += 1; reasons.append("SOXL > 60MA")
        else: score -= 1; reasons.append("SOXL < 60MA")
    if vix is not None:
        if vix < 20: score += 1; reasons.append("VIX relatively calm")
        elif vix > 28: score -= 2; reasons.append("VIX elevated")
    if oil is not None and oil > 90: score -= 1; reasons.append("oil > $90 risk")
    if dxy is not None and dxy > 102: score -= 1; reasons.append("DXY > 102 headwind")
    if sox is not None and nasdaq is not None:
        # Only use same-scale direction qualitatively; no invented spread.
        reasons.append("SOX/Nasdaq levels captured for relative-strength review")

    if score >= 2:
        bull, base, bear = "45%", "35%", "20%"
    elif score <= -2:
        bull, base, bear = "20%", "35%", "45%"
    else:
        bull, base, bear = "30%", "45%", "25%"

    bull_trigger = "SOXL holds above 20/60MA, SOX leads Nasdaq, yields/DXY ease, and high-weight chip earnings beat + guide higher."
    bear_trigger = "SOXL loses 20/60MA, SOX underperforms Nasdaq, yields/DXY rise sharply, VIX/oil jump, or a high-weight holding guides materially below expectations."
    base_trigger = "Mixed tape: SOXL holds trend but rates/earnings provide no clean confirmation."

    return (
        f"BULL {bull}: {bull_trigger}",
        f"BASE {base}%: {base_trigger}",
        f"BEAR {bear}%: {bear_trigger}",
    )


def build_report(now_utc: dt.datetime) -> str:
    today, next_trade = target_dates(now_utc)
    agent_url, agent_text = fetch_agentnews_00z(today)
    tech = technical_snapshot()
    macro = fetch_macro()
    holdings = parse_holdings_from_direxion()
    earnings = earnings_scan(holdings, today, next_trade)
    bull, base, bear = scenario_text(tech, macro, earnings)

    lines = []
    lines.append("SOXL 일일 거시 시나리오")
    lines.append(f"생성시각: {now_utc.astimezone(KST):%Y-%m-%d %H:%M KST}")
    lines.append("")
    lines.append("오늘 반드시 체크할 변수")
    lines.append(f"- SOXL: {tech.get('close','N/A')} | 1D {tech.get('ret1','N/A'):.2f}% | 5D {tech.get('ret5','N/A'):.2f}%")
    for k in ("ma20","ma60","ma200"):
        if k in tech:
            lines.append(f"- {k.upper()}: {tech[k]:.2f}")
    for k, v in macro.items():
        if k != "2Y note":
            lines.append(f"- {k}: {v if v is not None else 'N/A'}")
    lines.append(f"- {macro.get('2Y note','')}")
    lines.append("")
    lines.append("AgentNews 00:00 UTC")
    if agent_url:
        lines.append(f"- exact page: {agent_url}")
        # Keep the report compact; include only a representative first 2,500 chars.
        lines.append(agent_text[:2500])
    else:
        lines.append(agent_text)
    lines.append("")
    lines.append("SOXL 구성종목 실적발표")
    if not earnings:
        lines.append(f"- 오늘({today}) 또는 다음 미국 거래일({next_trade})에 확인된 상위 구성종목 실적발표 없음.")
    else:
        for e in earnings:
            eps = f"{e.eps_est:.2f}" if e.eps_est is not None else "N/A"
            rev = f"{e.revenue_est:,.0f}" if e.revenue_est is not None else "N/A"
            lines.append(f"- {e.ticker} ({e.name}) | {e.date} | {e.timing} | EPS est {eps} | Revenue est {rev}")
            lines.append("  → 해석: beat 자체보다 EPS/매출 surprise + 가이던스 상향/하향 + 반도체/AI 수요 코멘트를 함께 비교.")
    lines.append("")
    lines.append("시나리오 전환 트리거")
    lines.append(f"- {bull}")
    lines.append(f"- {base}")
    lines.append(f"- {bear}")
    lines.append("")
    lines.append("현재 기준 시나리오 확률은 규칙 기반의 정보용 추정치이며 투자판단 신호가 아닙니다.")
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
    compact = text[:1850]  # Leave room for template/title and Kakao constraints.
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


def main() -> int:
    report = build_report(utc_now())
    Path("latest_soxl_report.txt").write_text(report, encoding="utf-8")

    errors = []
    try:
        send_telegram(report)
    except Exception as e:
        errors.append(f"Telegram: {e}")

    try:
        send_kakao(report)
    except Exception as e:
        errors.append(f"Kakao: {e}")

    if errors:
        print("\n".join(errors), file=sys.stderr)
        # Fail the workflow so GitHub shows a red run for diagnostics.
        return 1

    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
