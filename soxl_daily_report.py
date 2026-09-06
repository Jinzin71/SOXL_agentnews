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


def direction_word(value: float | None, up: str = "상승", down: str = "하락", flat: str = "보합") -> str:
    if value is None:
        return "확인 불가"
    if value > 0.15:
        return up
    if value < -0.15:
        return down
    return flat


def scenario_analysis(tech: dict[str, Any], macro: dict[str, Any], earnings: list[EarningsEvent]) -> dict[str, Any]:
    """Build a Korean, report-style interpretation from the fetched data.

    This intentionally does not translate or reproduce the English AgentNews article.
    The article is used as a source pointer only; the message itself is Korean.
    """
    c = tech.get("close")
    ma20 = tech.get("ma20")
    ma60 = tech.get("ma60")
    ma200 = tech.get("ma200")
    ret1 = tech.get("ret1")
    ret5 = tech.get("ret5")
    ret20 = tech.get("ret20")
    vix = macro.get("VIX")
    oil = macro.get("Oil")
    dxy = macro.get("DXY")
    sox = macro.get("SOX")
    nasdaq = macro.get("Nasdaq")
    t10 = macro.get("10Y Treasury")
    t2 = macro.get("2Y Treasury")

    score = 0
    bull_reasons: list[str] = []
    bear_reasons: list[str] = []
    watch: list[str] = []

    if c is not None and ma20 is not None:
        if c > ma20:
            score += 1; bull_reasons.append("SOXL이 20일선 위에서 유지되는지")
        else:
            score -= 1; bear_reasons.append("SOXL의 20일선 회복 여부")
    if c is not None and ma60 is not None:
        if c > ma60:
            score += 1; bull_reasons.append("SOXL이 60일선 위 추세를 유지하는지")
        else:
            score -= 1; bear_reasons.append("SOXL의 60일선 이탈 지속 여부")
    if c is not None and ma200 is not None:
        if c > ma200:
            score += 1; bull_reasons.append("장기 추세인 200일선 위 유지")
        else:
            score -= 1; bear_reasons.append("200일선 아래 정착 가능성")
    if vix is not None:
        if vix < 20:
            score += 1; bull_reasons.append("VIX가 비교적 안정적인 수준")
        elif vix > 28:
            score -= 2; bear_reasons.append("VIX 상승에 따른 위험회피 확대")
        else:
            watch.append("VIX가 20~28 구간에서 방향을 잡는지")
    if oil is not None:
        if oil > 90:
            score -= 1; bear_reasons.append("유가 상승이 인플레이션·금리 부담으로 연결되는지")
        else:
            watch.append("유가가 급등하지 않고 안정되는지")
    if dxy is not None:
        if dxy > 102:
            score -= 1; bear_reasons.append("달러 강세가 위험자산에 부담을 주는지")
        else:
            watch.append("달러 강세가 완화되는지")

    if sox is not None and nasdaq is not None:
        watch.append("SOX가 Nasdaq보다 강한 흐름을 보이는지")

    if ret1 is not None:
        if ret1 > 3:
            bull_reasons.append("최근 하루 상승 탄력이 강하게 나타났는지")
        elif ret1 < -3:
            bear_reasons.append("최근 하루 변동성이 확대됐는지")

    if score >= 3:
        regime = "강세 우위"
        probs = (50, 35, 15)
    elif score <= -3:
        regime = "약세 우위"
        probs = (15, 35, 50)
    else:
        regime = "중립·혼조"
        probs = (30, 45, 25)

    if not watch:
        watch = ["SOXL 추세와 금리·반도체 상대강도의 동시 확인"]

    earnings_lines = []
    for e in earnings:
        eps = num(e.eps_est) if e.eps_est is not None else "N/A"
        rev = num(e.revenue_est, 0) if e.revenue_est is not None else "N/A"
        earnings_lines.append(f"{e.ticker}({e.name}) {e.date} / EPS 예상 {eps} / 매출 예상 {rev}")

    return {
        "regime": regime,
        "bull": probs[0], "base": probs[1], "bear": probs[2],
        "bull_reasons": bull_reasons or ["SOXL이 주요 이동평균 위에서 추세를 유지하는지"],
        "bear_reasons": bear_reasons or ["금리·달러·변동성이 동시에 악화되는지"],
        "watch": watch,
        "earnings": earnings_lines,
        "rate_comment": f"2Y {num(t2)} / 10Y {num(t10)}",
        "market_comment": f"SOX {num(sox)} / Nasdaq {num(nasdaq)}",
        "oil_comment": f"유가 {num(oil)} / DXY {num(dxy)} / VIX {num(vix)}",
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
    lines.append(f"• 1일: {pct(tech.get('ret1'))} | 5일: {pct(tech.get('ret5'))} | 20일: {pct(tech.get('ret20'))}")
    lines.append(f"• 20일선: {num(tech.get('ma20'))} | 60일선: {num(tech.get('ma60'))} | 200일선: {num(tech.get('ma200'))}")
    lines.append(f"• 금리: {a['rate_comment']}")
    lines.append(f"• 시장: {a['market_comment']}")
    lines.append(f"• 위험지표: {a['oil_comment']}")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("② 현재 판단")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"현재 상태: **{a['regime']}**")
    lines.append("단순히 SOXL 하루 등락만 보는 것이 아니라, 추세·금리·달러·변동성·반도체 상대강도를 함께 봅니다.")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("③ 강세 시나리오")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"가능성(규칙 기반 참고치): {a['bull']}%")
    for x in a["bull_reasons"]:
        lines.append(f"• {x}")
    lines.append("→ 핵심: SOXL 자체의 추세 회복과 반도체 상대강도가 동시에 확인되는지가 중요합니다.")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("④ 중립 시나리오")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"가능성(규칙 기반 참고치): {a['base']}%")
    lines.append("• SOXL은 방향을 유지하지만 금리·달러·반도체 강도가 서로 엇갈리는 상황")
    lines.append("• 이 경우 하루 등락보다 20일선/60일선과 금리 방향의 동시 확인이 중요")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑤ 약세 시나리오")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append(f"가능성(규칙 기반 참고치): {a['bear']}%")
    for x in a["bear_reasons"]:
        lines.append(f"• {x}")
    lines.append("→ 핵심: 금리 상승 + 달러 강세 + VIX 상승 + SOX 약세가 동시에 나타나는지가 중요합니다.")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑥ 오늘 반드시 체크할 변수")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    for i, x in enumerate(a["watch"], 1):
        lines.append(f"{i}. {x}")
    lines.append("• SOXL이 20일선과 60일선 중 어느 쪽을 지지/회복하는지")
    lines.append("• 금리가 상승할 때 SOXL이 얼마나 버티는지")
    lines.append("• SOX가 Nasdaq보다 강한지 약한지")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑦ 반도체 실적 이벤트")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    if a["earnings"]:
        for x in a["earnings"]:
            lines.append(f"• {x}")
        lines.append("• 실적 발표 자체보다 EPS/매출 서프라이즈와 가이던스, AI·반도체 수요 코멘트를 함께 확인")
    else:
        lines.append(f"• {today} 또는 다음 미국 거래일 {next_trade}에 확인된 상위 구성종목 실적 이벤트 없음")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑧ 시나리오 전환 트리거")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("🟢 강세 전환: SOXL 20/60일선 회복·유지 + SOX 상대강도 개선 + 금리/달러 부담 완화")
    lines.append("🟡 중립 유지: SOXL 추세는 유지되지만 금리·달러·SOX 방향이 엇갈림")
    lines.append("🔴 약세 전환: SOXL 20/60일선 이탈 + SOX 약세 + 금리/달러/VIX 동시 악화")
    lines.append("")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("⑨ 데이터 출처 / 주의사항")
    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("• 시장가격/기술지표: Yahoo Finance 데이터")
    lines.append("• 구성종목: Direxion SOXL 페이지 우선 확인")
    lines.append("• 뉴스: AgentNews의 해당 날짜 00:00 UTC 페이지 존재 여부만 확인하며, 영어 원문은 메시지에 그대로 넣지 않음")
    if agent_url:
        lines.append(f"• 뉴스 원문 확인: {agent_url}")
    lines.append("• 위 확률은 규칙 기반 정보용 추정치이며 투자판단 신호가 아닙니다.")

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
