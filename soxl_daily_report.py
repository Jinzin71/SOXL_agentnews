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
from datetime import datetime, timezone, timedelta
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

def build_economic_indicator_section(
    agent_text: str | None,
    today: dt.date,
    next_trade: dt.date,
) -> list[str]:
    """
    AgentNews 00:00 UTC update에서 당일/다음 거래일 경제지표 관련 내용을 추출하고,
    주요 지표별 결과 구간에 따른 SOXL 영향 해석을 추가한다.

    주의:
    - AgentNews에 명시된 예상치/이전치가 있는 경우 이를 표시한다.
    - 정확한 consensus가 없는 경우 임의로 숫자를 만들지 않는다.
    """

    lines = []

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑪ 당일·다음 거래일 경제지표 시나리오")
    lines.append("━━━━━━━━━━━━━━━━━━━━")

    if not agent_text:
        lines.append("• 경제지표 원문을 가져오지 못했습니다.")
        return lines

    text = agent_text.replace("\r", "\n")

    # 경제지표 관련 키워드
    keywords = [
        "CPI",
        "Core CPI",
        "PPI",
        "Core PPI",
        "PCE",
        "Core PCE",
        "ISM",
        "PMI",
        "Retail Sales",
        "소매판매",
        "비농업",
        "고용",
        "실업률",
        "신규실업수당",
        "Initial Claims",
        "Nonfarm",
        "Payroll",
        "Unemployment",
        "JOLTS",
        "ADP",
        "GDP",
        "Fed",
        "FOMC",
        "금리",
        "물가",
        "인플레이션",
        "소비자물가",
        "생산자물가",
    ]

    relevant_lines = []

    for raw in text.splitlines():
        line = raw.strip()

        if not line:
            continue

        low = line.lower()

        if any(k.lower() in low for k in keywords):
            relevant_lines.append(line)

    # 중복 제거
    unique_lines = []
    seen = set()

    for line in relevant_lines:
        key = re.sub(r"\s+", " ", line)

        if key not in seen:
            seen.add(key)
            unique_lines.append(line)

    # 너무 긴 원문을 그대로 보내지 않도록 제한
    unique_lines = unique_lines[:20]

    if not unique_lines:
        lines.append("• AgentNews에서 주요 경제지표 관련 내용을 찾지 못했습니다.")
        return lines

    lines.append("📅 오늘 / 다음 거래일 발표 여부")
    lines.append(f"• 오늘: {today.isoformat()}")
    lines.append(f"• 다음 미국 거래일: {next_trade.isoformat()}")
    lines.append("")

    for line in unique_lines:
        lines.append(f"• {line}")

    lines.append("")
    lines.append("📌 지표별 SOXL 해석 기준")

    # ---------------------------------------------------------
    # CPI
    # ---------------------------------------------------------
    lines.append("")
    lines.append("▶ CPI / Core CPI")
    lines.append("• 물가 예상보다 낮음 → 금리 하락 기대 ↑ → Nasdaq·반도체 우호적 → SOXL 상방")
    lines.append("• 예상 부근 → 기존 금리 경로 유지 → SOXL 영향 제한적")
    lines.append("• 예상보다 높음 → 금리 상승 압력 ↑ → 성장주 할인율 상승 → SOXL 하방")
    lines.append("• 특히 Core CPI의 MoM이 예상보다 높으면 단순 Headline CPI보다 경계")

    # ---------------------------------------------------------
    # PPI
    # ---------------------------------------------------------
    lines.append("")
    lines.append("▶ PPI / Core PPI")
    lines.append("• 예상보다 낮음 → 생산단계 물가 압력 완화 → 금리 부담 ↓ → SOXL 우호적")
    lines.append("• 예상 부근 → 영향 중립")
    lines.append("• 예상보다 높음 → CPI/PCE 경로에 대한 우려 ↑ → 금리 상승 → SOXL 부담")

    # ---------------------------------------------------------
    # PCE
    # ---------------------------------------------------------
    lines.append("")
    lines.append("▶ PCE / Core PCE")
    lines.append("• 예상보다 낮음 → Fed 물가 목표 접근 기대 ↑ → SOXL 우호적")
    lines.append("• 예상 부근 → 금리·Nasdaq 반응이 핵심")
    lines.append("• 예상보다 높음 → Fed 인하 기대 후퇴 → 금리 상승 → SOXL 부담")

    # ---------------------------------------------------------
    # 고용
    # ---------------------------------------------------------
    lines.append("")
    lines.append("▶ 고용 / Nonfarm Payrolls / 실업률")
    lines.append("• 고용 둔화 + 실업률 상승이 완만하게 나타남 → 금리 하락 기대 → SOXL 우호적")
    lines.append("• 고용 과열 + 임금/실업률 강세 → Fed 매파적 경계 → SOXL 부담")
    lines.append("• 고용 급격한 악화 → 처음에는 금리 하락으로 호재일 수 있으나 경기침체 우려가 커지면 SOXL 악재")

    # ---------------------------------------------------------
    # Retail Sales
    # ---------------------------------------------------------
    lines.append("")
    lines.append("▶ Retail Sales")
    lines.append("• 예상보다 강함 → 경기에는 긍정적이나 금리 상승 압력이 커질 수 있음")
    lines.append("• 예상보다 약함 → 금리에는 우호적일 수 있으나 경기둔화 우려가 커지면 반도체에는 부정적")
    lines.append("• 따라서 Retail Sales는 '강할수록 무조건 SOXL 호재'가 아님")

    # ---------------------------------------------------------
    # ISM / PMI
    # ---------------------------------------------------------
    lines.append("")
    lines.append("▶ ISM / PMI")
    lines.append("• 제조업 회복 + 물가 하락 → 반도체에 가장 이상적인 조합")
    lines.append("• 제조업 회복 + 가격지수 상승 → 경기에는 좋지만 금리 부담")
    lines.append("• 제조업 급락 → 경기침체 우려로 SOXL 부담")

    # ---------------------------------------------------------
    # 핵심 판단 방법
    # ---------------------------------------------------------
    lines.append("")
    lines.append("🎯 SOXL 핵심 판정 순서")
    lines.append("1. 경제지표가 예상보다 좋은가/나쁜가")
    lines.append("2. 그 결과 2Y·10Y 금리가 어느 방향으로 움직이는가")
    lines.append("3. Nasdaq/SOX가 금리 변화를 어떻게 해석하는가")
    lines.append("4. SOXL이 주요 이동평균 위/아래에서 어떻게 반응하는가")
    lines.append("")
    lines.append("→ 경제지표 자체보다 '지표 → 금리 → Nasdaq/SOX → SOXL'의 연결고리를 우선합니다.")

    return lines

def scenario_analysis(soxl, macro, earnings):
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
    oil = val("WTI")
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
    a = scenario_analysis(soxl, macro, earnings)
    now_kst = datetime.now(timezone.utc).astimezone(
        timezone(timedelta(hours=9))
    )

    lines = []
    lines.append("📊 SOXL 일일 적응형 시나리오와 변수 정리")
    lines.append(f"기준시각: {now_kst:%Y-%m-%d %H:%M} KST")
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
    for key in ["2Y Treasury", "10Y Treasury", "VIX", "DXY", "WTI"]:
        if key in macro:
            lines.append(f"• {key}: {num(macro.get(key))}")

    lines.append("")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("② 오늘의 종합 판단")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"현재 상태: {a['regime']}")
    lines.append(f"적응형 시장점수: {a['score']:+.1f}")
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
        )
        lines.extend(economic_lines)

    return "\n".join(lines)

    return "\n".join(lines)


def send_telegram(text: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if not token or not chat_id:
        raise RuntimeError(
            "Telegram secrets are missing: "
            "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID."
        )

    url = TELEGRAM_URL.format(token=token)

    # Telegram max message length is about 4096 characters.
    chunks = [text[i:i + 3900] for i in range(0, len(text), 3900)]

    for index, chunk in enumerate(chunks, 1):
        r = requests.post(
            url,
            json={
                "chat_id": chat_id,
                "text": chunk,
            },
            timeout=25,
        )

        print(f"Telegram HTTP {r.status_code}: {r.text[:1000]}")
        r.raise_for_status()

        try:
            result = r.json()
        except ValueError as e:
            raise RuntimeError(
                f"Telegram returned non-JSON response: {r.text[:1000]}"
            ) from e

        if not result.get("ok"):
            raise RuntimeError(f"Telegram API error: {result}")

        print(
            f"Telegram chunk {index}/{len(chunks)} accepted "
            f"(message_id={result.get('result', {}).get('message_id')})."
        )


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

    compact = text[:1850]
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
        headers={
            "Authorization": f"Bearer {access}",
        },
        data={
            "template_object": json.dumps(
                template,
                ensure_ascii=False,
            ),
        },
        timeout=25,
    )

    print(f"Kakao HTTP {r.status_code}: {r.text[:1000]}")
    r.raise_for_status()

    try:
        result = r.json()
    except ValueError as e:
        raise RuntimeError(
            f"Kakao returned non-JSON response: {r.text[:1000]}"
        ) from e

    print(f"Kakao API result: {result}")

    # Kakao memo send API returns {"result_code": 0} on success.
    if result.get("result_code") != 0:
        raise RuntimeError(f"Kakao API error: {result}")

    print("Kakao API accepted the message (result_code=0).")


def build_kakao_report(report: str) -> str:
    """
    전체 리포트에서 ①, ⑧, ⑨, ⑪ 항목만 추출한다.
    """
    section_numbers = {"①", "⑧", "⑨", "⑪"}

    lines = report.splitlines()
    selected = []
    current_section = None

    for line in lines:
        m = re.match(r"^([①②③④⑤⑥⑦⑧⑨⑩⑪])\s", line)

        if m:
            current_section = m.group(1)

        if current_section in section_numbers:
            selected.append(line)

    return "\n".join(selected).strip()


def main() -> int:
    now_utc = utc_now()
    today, next_trade = target_dates(now_utc)

    print(f"Target date: {today.isoformat()}")
    print(f"Next US trading day: {next_trade.isoformat()}")

    # Fetch every input used by the adaptive report engine.
    agent_url, agent_text = fetch_agentnews_00z(today)
    soxl = technical_snapshot()
    macro = fetch_macro()

    if not soxl:
        raise RuntimeError("SOXL technical data could not be loaded.")

    # Convert SOXL technical snapshot into the names used by the report engine.
    soxl["ma20_dist"] = relative_position(
        soxl.get("close"),
        soxl.get("ma20")
    )
    soxl["ma60_dist"] = relative_position(
        soxl.get("close"),
        soxl.get("ma60")
    )
    soxl["ma200_dist"] = relative_position(
        soxl.get("close"),
        soxl.get("ma200")
    )

    soxl["ret_1d"] = soxl.get("ret1")
    soxl["ret_5d"] = soxl.get("ret5")
    soxl["ret_20d"] = soxl.get("ret20")

    # Daily relative-strength inputs for SOX versus Nasdaq.
    macro["SOX_1d"] = safe_ret(MACRO_TICKERS["SOX"], 1)
    macro["Nasdaq 100_1d"] = safe_ret(MACRO_TICKERS["Nasdaq"], 1)
    macro["Nasdaq 100"] = macro.get("Nasdaq")

    holdings = parse_holdings_from_direxion()
    earnings = earnings_scan(
        holdings,
        today,
        next_trade
    )

    # Build final report.
    report = build_report(
        soxl,
        macro,
        earnings,
        agent_url=agent_url,
        agent_text=agent_text,
        today=today,
        next_trade=next_trade,
    )

    # Save report.
    Path("latest_soxl_report.txt").write_text(
        report,
        encoding="utf-8"
    )
    print("Report saved: latest_soxl_report.txt")

    errors = []

    # Telegram
    try:
        print("Sending Telegram...")
        send_telegram(report)
        print("Telegram send completed.")
    except Exception as e:
        errors.append(f"Telegram: {type(e).__name__}: {e}")

    # KakaoTalk
    try:
        print("Building Kakao report...")
        kakao_report = build_kakao_report(report)

        if not kakao_report:
            raise RuntimeError("Kakao report is empty.")

        print(f"Kakao report length: {len(kakao_report)} characters")
        print("Sending KakaoTalk...")
        send_kakao(kakao_report)
        print("KakaoTalk send completed.")
    except Exception as e:
        errors.append(f"Kakao: {type(e).__name__}: {e}")

    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1

    print("All notifications sent successfully.")
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
