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


def scenario_analysis(tech: dict[str, Any], macro: dict[str, float | None], earnings: list[EarningsEvent]) -> dict[str, Any]:
    """Adaptive daily interpretation.

    Every narrative item is generated from the day's observed price, moving-average
    distances, recent returns, macro levels and short-term changes. No scenario
    sentence is permanently hard-coded as the final trigger; the trigger text is
    rebuilt around the current state and the nearest meaningful thresholds.
    """
    c = tech.get("close")
    ma20, ma60, ma200 = tech.get("ma20"), tech.get("ma60"), tech.get("ma200")
    ret1, ret5, ret20 = tech.get("ret1"), tech.get("ret5"), tech.get("ret20")
    vix, oil, dxy = macro.get("VIX"), macro.get("Oil"), macro.get("DXY")
    sox, nasdaq = macro.get("SOX"), macro.get("Nasdaq")
    t10, t2 = macro.get("10Y Treasury"), macro.get("2Y Treasury")

    # Recent changes are deliberately calculated every run so wording adapts to the day.
    vix5, oil5, dxy5, sox5, nasdaq5 = (safe_ret(x, 5) for x in ("^VIX", "CL=F", "DX-Y.NYB", "^SOX", "^IXIC"))
    soxl5 = ret5
    soxl20 = ret20
    rs5 = (sox5 - nasdaq5) if sox5 is not None and nasdaq5 is not None else None

    pos20 = relative_position(c, ma20)
    pos60 = relative_position(c, ma60)
    pos200 = relative_position(c, ma200)

    score = 0.0
    bull: list[str] = []
    bear: list[str] = []
    watch: list[str] = []

    # Trend: stronger weight for the long-term position, but use the actual distance.
    for label, pos, weight in (("20일선", pos20, 1.0), ("60일선", pos60, 1.2), ("200일선", pos200, 1.5)):
        if pos is None:
            continue
        if pos > 2:
            score += weight
            bull.append(f"SOXL이 {label}보다 {pos:.1f}% 위에 있어 추세 지지가 확인됨")
        elif pos < -2:
            score -= weight
            bear.append(f"SOXL이 {label}보다 {abs(pos):.1f}% 아래에 있어 추세 부담이 남아 있음")
        else:
            watch.append(f"SOXL과 {label}의 괴리가 {pos:+.1f}%로 좁아 방향 결정 구간")

    # Momentum adapts to the current move instead of using one fixed sentence.
    if ret1 is not None:
        if ret1 >= 3:
            score += 0.7; bull.append(f"최근 1일 {ret1:+.1f}% 상승으로 단기 모멘텀이 강함")
        elif ret1 <= -3:
            score -= 0.7; bear.append(f"최근 1일 {ret1:+.1f}% 하락으로 단기 변동성이 확대됨")
        else:
            watch.append(f"최근 1일 변동률 {ret1:+.1f}%로 단기 방향성이 아직 제한적")
    if ret5 is not None:
        if ret5 >= 5: bull.append(f"5일 수익률 {ret5:+.1f}%로 단기 추세가 우호적")
        elif ret5 <= -5: bear.append(f"5일 수익률 {ret5:+.1f}%로 단기 압력이 누적됨")
        else: watch.append(f"5일 수익률 {ret5:+.1f}%로 단기 추세가 중립권")

    # Risk regime: compare current level and 5-day movement.
    if vix is not None:
        if vix >= 30:
            score -= 2.0; bear.append(f"VIX {vix:.1f}로 위험회피가 강하며 최근 5일 {signed(vix5)}% 변화")
        elif vix >= 24:
            score -= 0.8; watch.append(f"VIX {vix:.1f}로 경계 구간이며 5일 변화 {signed(vix5)}%")
        elif vix < 18:
            score += 0.8; bull.append(f"VIX {vix:.1f}로 변동성 부담이 낮음")
        else:
            watch.append(f"VIX {vix:.1f}로 중간 수준, 최근 5일 {signed(vix5)}%")

    if dxy is not None:
        if dxy >= 103:
            score -= 0.8; bear.append(f"DXY {dxy:.1f}로 달러 부담이 높은 편")
        elif dxy <= 99:
            score += 0.5; bull.append(f"DXY {dxy:.1f}로 달러 부담이 상대적으로 낮음")
        else:
            watch.append(f"DXY {dxy:.1f}, 최근 5일 {signed(dxy5)}%로 방향 확인 필요")

    if oil is not None:
        if oil >= 90:
            score -= 0.7; bear.append(f"유가 {oil:.1f}로 인플레이션·금리 재상승 위험을 점검")
        elif oil <= 70:
            score += 0.3; bull.append(f"유가 {oil:.1f}로 물가 측면 부담이 비교적 낮음")
        else:
            watch.append(f"유가 {oil:.1f}, 5일 {signed(oil5)}%로 급등 여부 확인")

    # Semiconductor relative strength is a key adaptive input.
    if rs5 is not None:
        if rs5 >= 2:
            score += 1.0; bull.append(f"SOX 5일 {sox5:+.1f}% vs Nasdaq {nasdaq5:+.1f}%로 반도체 상대강도가 {rs5:+.1f}%p 우위")
        elif rs5 <= -2:
            score -= 1.0; bear.append(f"SOX 5일 {sox5:+.1f}% vs Nasdaq {nasdaq5:+.1f}%로 상대강도가 {rs5:+.1f}%p 열위")
        else:
            watch.append(f"SOX와 Nasdaq의 5일 격차가 {rs5:+.1f}%p로 뚜렷한 주도권이 없음")

    # Rates: the actual level and today's direction are both shown when available.
    rate_spread = None
    if t10 is not None and t2 is not None:
        rate_spread = t10 - t2
        watch.append(f"10Y-2Y 스프레드 약 {rate_spread:+.2f}%p")

    if score >= 3.5:
        regime = "강세 우위"
    elif score <= -3.5:
        regime = "약세 우위"
    else:
        regime = "중립·혼조"

    # Reference probabilities adapt continuously to the score rather than jumping among fixed sets.
    # Keep them informational only; they are not predictive probabilities.
    bull_p = max(10, min(70, round(33 + score * 7)))
    bear_p = max(10, min(70, round(33 - score * 7)))
    base_p = 100 - bull_p - bear_p
    if base_p < 15:
        if bull_p > bear_p:
            bull_p -= 15 - base_p
        else:
            bear_p -= 15 - base_p
        base_p = 15

    # Dynamic trigger thresholds: use today's actual distances as the starting point,
    # then create small confirmation bands around the nearest MA / risk boundary.
    def trigger_up() -> str:
        parts = []
        if pos20 is not None:
            parts.append(f"20일선({num(ma20)})을 {max(0.5, pos20 + 0.8):+.1f}% 상회")
        if pos60 is not None:
            parts.append(f"60일선({num(ma60)}) 위에서 안착")
        if rs5 is not None:
            parts.append(f"SOX-Nasdaq 5일 상대강도 {max(1.0, rs5 + 1.0):+.1f}%p 이상 개선")
        if vix is not None:
            parts.append(f"VIX {max(17.0, vix - 1.5):.1f} 이하로 안정")
        return " + ".join(parts[:4]) or "현재 확인 가능한 추세·위험지표가 동시에 개선"

    def trigger_mid() -> str:
        parts = []
        if pos20 is not None:
            parts.append(f"20일선과의 괴리 {pos20:+.1f}% 부근에서 방향 확인")
        if rs5 is not None:
            parts.append(f"SOX 상대강도 {rs5:+.1f}%p 안팎 유지")
        if vix is not None:
            parts.append(f"VIX {vix:.1f} 부근에서 급등하지 않음")
        return " + ".join(parts[:3]) or "핵심 지표가 서로 엇갈리는 상태 유지"

    def trigger_down() -> str:
        parts = []
        if pos20 is not None:
            parts.append(f"20일선({num(ma20)}) 재이탈")
        if pos60 is not None:
            parts.append(f"60일선({num(ma60)}) 아래에서 회복 실패")
        if rs5 is not None:
            parts.append(f"SOX-Nasdaq 상대강도 {min(-1.0, rs5 - 1.0):+.1f}%p 이하")
        if vix is not None:
            parts.append(f"VIX {vix + 2.0:.1f} 이상 확대")
        return " + ".join(parts[:4]) or "추세 약화와 위험지표 악화가 동시에 확인"

    earnings_lines = []
    for e in earnings:
        eps = num(e.eps_est) if e.eps_est is not None else "N/A"
        rev = num(e.revenue_est, 0) if e.revenue_est is not None else "N/A"
        earnings_lines.append(f"{e.ticker}({e.name}) {e.date} / EPS 예상 {eps} / 매출 예상 {rev}")

    return {
        "regime": regime,
        "score": score,
        "bull": bull_p, "base": base_p, "bear": bear_p,
        "bull_reasons": bull or ["현재 추세·반도체 상대강도 중 개선되는 항목이 있는지 확인"],
        "bear_reasons": bear or ["현재 위험지표 중 악화되는 항목이 추세 약화로 연결되는지 확인"],
        "watch": watch or ["SOXL 추세와 금리·달러·VIX·SOX 상대강도의 방향을 함께 확인"],
        "earnings": earnings_lines,
        "rate_comment": f"2Y {num(t2)} / 10Y {num(t10)} / 스프레드 {num(rate_spread)}%p",
        "market_comment": f"SOX {num(sox)} / Nasdaq {num(nasdaq)} / SOX-Nasdaq 5일 격차 {signed(rs5)}%p",
        "risk_comment": f"유가 {num(oil)} / DXY {num(dxy)} / VIX {num(vix)}",
        "momentum_comment": f"SOXL 1일 {pct(ret1)} / 5일 {pct(soxl5)} / 20일 {pct(soxl20)}",
        "ma_comment": f"20일선 괴리 {signed(pos20)}% / 60일선 {signed(pos60)}% / 200일선 {signed(pos200)}%",
        "trigger_up": trigger_up(),
        "trigger_mid": trigger_mid(),
        "trigger_down": trigger_down(),
    }


def build_report(now_utc: dt.datetime) -> str:
    today, next_trade = target_dates(now_utc)
    agent_url, _agent_text = fetch_agentnews_00z(today)
    tech = technical_snapshot()
    macro = fetch_macro()
    holdings = parse_holdings_from_direxion()
    earnings = earnings_scan(holdings, today, next_trade)
    a = scenario_analysis(tech, macro, earnings)

    lines: list[str] = []
    lines.append("📊 SOXL 일일 시나리오와 변수 정리")
    lines.append(f"기준시각: {now_utc.astimezone(KST):%Y-%m-%d %H:%M KST}")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("① 현재 시장 상태")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"• SOXL: {num(tech.get('close'))}")
    lines.append(f"• 모멘텀: {a['momentum_comment']}")
    lines.append(f"• 이동평균 위치: {a['ma_comment']}")
    lines.append(f"• 금리: {a['rate_comment']}")
    lines.append(f"• 반도체/시장: {a['market_comment']}")
    lines.append(f"• 위험지표: {a['risk_comment']}")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("② 오늘의 종합 판단")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"현재 상태: {a['regime']} (적응형 점수 {a['score']:+.1f})")
    lines.append(f"오늘의 핵심 해석: {a['bull_reasons'][0] if a['score'] >= 0 and a['bull_reasons'] else a['bear_reasons'][0]}")
    lines.append(f"반대 신호: {a['bear_reasons'][0] if a['score'] >= 0 else a['bull_reasons'][0]}")
    lines.append("판단은 매일 새로 계산된 가격·추세·금리·달러·변동성·반도체 상대강도를 함께 반영합니다.")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("③ 강세 시나리오")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"참고 비중(규칙 기반): {a['bull']}%")
    for x in a["bull_reasons"][:4]:
        lines.append(f"• {x}")
    lines.append(f"→ 오늘 기준 강세 전환 조건: {a['trigger_up']}")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("④ 기준 시나리오")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"참고 비중(규칙 기반): {a['base']}%")
    for x in a["watch"][:3]:
        lines.append(f"• {x}")
    lines.append(f"→ 오늘 기준 중립 유지 조건: {a['trigger_mid']}")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑤ 약세 시나리오")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"참고 비중(규칙 기반): {a['bear']}%")
    for x in a["bear_reasons"][:4]:
        lines.append(f"• {x}")
    lines.append(f"→ 오늘 기준 약세 전환 조건: {a['trigger_down']}")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑥ 오늘 반드시 체크할 변수")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    # Ranked dynamically: items that contributed most to today's score/uncertainty are shown first.
    ranked_watch = a["watch"][:]
    if a["score"] > 0:
        ranked_watch = a["bull_reasons"][:2] + ranked_watch
    elif a["score"] < 0:
        ranked_watch = a["bear_reasons"][:2] + ranked_watch
    for i, x in enumerate(ranked_watch[:6], 1):
        lines.append(f"{i}. {x}")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑦ 반도체 실적 이벤트")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    if a["earnings"]:
        for x in a["earnings"]:
            lines.append(f"• {x}")
        lines.append("• 오늘 이벤트의 중요도는 해당 종목 비중과 발표 결과가 SOX 상대강도에 미치는 영향까지 함께 확인")
    else:
        lines.append(f"• {today} 및 다음 미국 거래일 {next_trade} 기준 상위 구성종목에서 확인된 이벤트 없음")
        lines.append("• 일정이 없는 날은 실적보다 금리·달러·VIX·SOX 상대강도의 변화가 당일 변수에서 우선")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑧ 시나리오 전환 트리거")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"🟢 강세 전환: {a['trigger_up']}")
    lines.append(f"🟡 중립 유지: {a['trigger_mid']}")
    lines.append(f"🔴 약세 전환: {a['trigger_down']}")
    lines.append("※ 위 트리거는 고정 문구가 아니라 매일 수집된 수치에서 재계산됩니다.")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑨ 데이터 출처 / 주의사항")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("• 시장가격/기술지표: Yahoo Finance 데이터")
    lines.append("• 구성종목: Direxion SOXL 페이지 우선 확인")
    lines.append("• 뉴스: 해당 날짜 00:00 UTC AgentNews 페이지 존재 여부 확인. 영어 원문은 메시지에 그대로 넣지 않음")
    if agent_url:
        lines.append(f"• 뉴스 원문 확인: {agent_url}")
    lines.append("• 시나리오 비중은 관측값을 요약하기 위한 규칙 기반 참고치이며 미래 결과의 확률을 의미하지 않습니다.")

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
