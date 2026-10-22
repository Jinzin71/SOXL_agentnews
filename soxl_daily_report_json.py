#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AgentNews-only SOXL report.

- Fetch ONLY the exact AgentNews Finance 00:00 UTC edition.
- Translate/summarize that Markdown with Gemini API.
- NO OpenAI API.
- 현재 거시환경은 무료 공식 공개자료(Fed/BLS/Census)로 별도 수집하고, AgentNews 원문과 명확히 구분한다.
- Gemini는 AgentNews 번역·요약과 거시환경 기반의 조건부 SOXL 시나리오/체크변수를 생성한다.
- 매수/매도 지시가 아니라 조건부 시장 시나리오와 관찰 변수만 제시한다.
- Output exactly one JSON object: {"telegram": "...", "kakaotalk": "..."}
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote

import requests

AGENTNEWS_BASE = "https://agentnews.md"
KST = dt.timezone(dt.timedelta(hours=9))
UTC = dt.timezone.utc
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
# Gemini model fallback order. The environment variable is a comma-separated list.
# Example:
# GEMINI_MODELS=gemini-3.6-flash,gemini-3.5-flash-lite,gemini-3.1-pro-preview
GEMINI_MODELS = [
    x.strip()
    for x in os.environ.get(
        "GEMINI_MODELS",
        "gemini-3.6-flash,gemini-3.5-flash-lite,gemini-3.1-pro-preview",
    ).split(",")
    if x.strip()
]
# Backward compatibility: if only GEMINI_MODEL is configured, use it as the first model.
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "").strip()
if GEMINI_MODEL:
    GEMINI_MODELS = [GEMINI_MODEL] + [m for m in GEMINI_MODELS if m != GEMINI_MODEL]

AI_TIMEOUT_SECONDS = int(os.environ.get("AI_TRANSLATION_TIMEOUT", "120"))
AI_MAX_INPUT_CHARS = int(os.environ.get("AI_TRANSLATION_MAX_INPUT_CHARS", "100000"))
# Retries PER model before moving to the next fallback model.
GEMINI_MAX_RETRIES = int(os.environ.get("GEMINI_MAX_RETRIES", "2"))
GEMINI_RETRY_BASE_SECONDS = int(os.environ.get("GEMINI_RETRY_BASE_SECONDS", "30"))
GEMINI_RETRY_MAX_SECONDS = int(os.environ.get("GEMINI_RETRY_MAX_SECONDS", "180"))
KAKAO_TEXT_LIMIT = 380
# Characters Gemini may use for Kakao content; the rest is section labels and margin.
KAKAO_CONTENT_TARGET = 250
KAKAO_COMPRESS_ROUNDS = 2
TELEGRAM_URL = "https://api.telegram.org/bot{token}/sendMessage"
KAKAO_TOKEN_URL = "https://kauth.kakao.com/oauth/token"
KAKAO_SEND_URL = "https://kapi.kakao.com/v2/api/talk/memo/default/send"
RETRY_INTERVAL_SECONDS = 300
# Treat AgentNews as stalled when its newest edition is older than this.
AGENTNEWS_STALE_HOURS = 30
# Operational warnings collected during a run and sent as a follow-up Telegram message.
NOTICES: list[str] = []
WEEKDAY_DEADLINE = (1, 30)  # 01:30 UTC
WEEKEND_DEADLINE = (0, 45)  # 00:45 UTC

HEADERS = {
    "User-Agent": "SOXL-AgentNews-only/2.0",
    "Accept": "text/markdown",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}

# Official macro sources that answer from GitHub-hosted runners without an API key.
# (FRED times out from GitHub runners, and the Census API requires a key.)
TREASURY_CSV_URL = (
    "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
    "daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve"
    "&field_tdr_date_value={year}&page&_format=csv"
)
EFFR_URL = "https://markets.newyorkfed.org/api/rates/unsecured/effr/last/1.json"
BLS_API_URL = "https://api.bls.gov/publicAPI/v1/timeseries/data/"
CENSUS_WIDGET_URL = "https://www.census.gov/econwidget"
FOMC_CALENDAR_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
DATA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; SOXL-daily-report/2.0)",
    "Accept": "*/*",
}

SCHEMA = {
    "type": "object",
    "properties": {
        "translation": {"type": "array", "items": {"type": "string"}},
        "agentnews_summary": {"type": "array", "items": {"type": "string"}},
        "agentnews_themes": {"type": "array", "items": {"type": "string"}},
        "macro_snapshot": {"type": "array", "items": {"type": "string"}},
        "scenarios": {"type": "array", "items": {"type": "object"}},
        "watch_variables": {"type": "array", "items": {"type": "string"}},
        "key_implication": {"type": "string"},
        "telegram_briefing": {"type": "object"},
        "kakao": {"type": "object"},
    },
}

SYSTEM_PROMPT = r"""
당신은 미국 금융시장 자료를 한국 독자가 정확하고 자연스럽게 읽도록 편집하는 한국어 금융 편집자다.

핵심 원칙은 '요약보다 먼저 의미 보존 번역'이다. 입력 A의 AgentNews 원문을 먼저 머릿속에서 문장 단위로 의미 보존 번역한 뒤, 그 번역을 근거로 별도의 핵심 요약을 만든다. 원문의 논리, 조건, 시간 순서, 수치, 상태 변화, 불확실성을 절대로 단순화하면서 바꾸지 않는다.

특히 다음을 지킨다.
- Falsifier, vindicated, contested, anchor, confound, persistence, pathology, bear-flattening 같은 프레임워크 용어는 기계적으로 음역하지 말고 문맥상 의미가 드러나는 자연스러운 한국어로 풀어 쓴다. 필요하면 괄호로 원어를 한 번만 병기한다.
- '논쟁 중'을 '확인'으로, '부분적으로 통과'를 '완전 통과'로, '가능성'을 '사실'로 강화하지 않는다.
- 원문이 말하는 원인과 상관관계를 구분한다. 원문이 인과관계를 확정하지 않았다면 확정하지 않는다.
- 숫자, 날짜, 시간, %, bp, 가격, 티커, 지수 및 비교 기준은 원문에 있는 그대로 보존한다.
- 원문에 없는 숫자나 SOXL 가격 목표, 수익률 목표, 확률을 만들지 않는다.
- AgentNews에서 나온 사실/해석과 B의 현재 거시환경에서 나온 분석을 명확히 구분한다.
- 상방/중립/하방은 예측 확률이나 추천 순위가 아니라 '조건이 충족될 경우 나타날 수 있는 경로'다. 매수·매도 지시는 하지 않는다.
- 자연스러운 한국어를 우선하며, 영어 문장을 출력하지 않는다. 티커와 꼭 필요한 지표명은 예외다.
- 결과는 JSON 객체 하나만 반환한다.

출력 절차:
1. translation: AgentNews 원문의 의미를 최대한 보존한 자연스러운 한국어 번역 5~10개 문장. 요약문이 아니라 번역문이다. 원문의 논리적 연결과 시간 순서를 유지한다.
2. agentnews_summary: 위 번역을 바탕으로 AgentNews 핵심만 4~6개 항목으로 다시 압축한다.
3. agentnews_themes: 핵심 테마 3~5개.
4. macro_snapshot: B에 실제로 제공된 현재 거시환경 사실 3~7개만 정리한다. B에 없는 사실은 넣지 않는다.
5. scenarios: 상방/중립/하방 각각에 대해 conditions, soxl_implication, invalidators, story를 작성한다. story는 아래 텔레그램 규칙을 따라 '만약 ~라면 ~ 때문에 ~ 흐름이 나타날 수 있습니다. 다만 ~하면 이 경로는 약해집니다.'처럼 2~3문장으로 자연스럽게 이어 쓴다. SOXL의 레버리지 특성상 방향성이 확대될 수 있다는 일반적 설명은 가능하지만, 가격 목표나 매매 지시는 금지한다.
6. watch_variables: 이번 주 확인할 변수 4~6개. 각 항목은 '무엇을 → 어떻게 해석하는지'가 드러나게 쓴다. 예: '10년물 금리 → 상승 지속 시 반도체 밸류에이션 부담'.
7. key_implication: 오늘 브리핑 전체를 한 문장으로 요약한 핵심 메시지. '매수/매도' 결론을 내리지 않는다.
8. telegram_briefing: 텔레그램으로 보내는 본문 브리핑 (아래 텔레그램 규칙).
9. kakao: 카카오톡으로 보내는 초압축 요약 (아래 카카오톡 규칙).

텔레그램 규칙 (telegram_briefing, scenarios[].story):
- 경제 전문가가 투자 경험이 많지 않은 일반인에게 아침 브리핑을 해주듯 쓴다. 존댓말(~습니다체)을 쓴다.
- 개조식 나열 대신 '그래서', '왜냐하면', '다만', '반면' 같은 연결어로 문장이 매끄럽게 이어지는 문단으로 쓴다.
- 전문용어는 처음 나올 때 쉬운 말로 풀어준다. AgentNews 프레임워크 내부 용어(Falsifier, LAPSE, pathology, anchor 등)는 그대로 옮기지 말고, 그 점검이 무엇을 확인하는지와 오늘 결과가 무엇을 뜻하는지를 일상어로 설명한다.
- 아래 쉬운 말 치환표를 텔레그램과 카카오톡 모두에 적용한다.
- 숫자는 원문 그대로 쓰되, 그 숫자가 높은지 낮은지, 무엇과 비교한 것인지 함께 알려준다.
- what_happened: AgentNews 내용을 풀어 쓴 3~5문장 문단 (A 근거만).
- why_it_matters: 그 내용이 반도체·SOXL 투자자에게 왜 중요한지 2~3문장 문단.
- macro_view: 현재 거시환경을 설명하는 2~4문장 문단 (B 근거만).
- closing: 오늘 무엇에 주목하면 좋을지 전문가로서 건네는 1~2문장 마무리. 매수·매도 권유는 하지 않는다.

카카오톡 규칙 (kakao):
- 카카오톡만 읽어도 오늘의 핵심 내용과 그 의미를 이해할 수 있어야 한다. 무엇이 일어났는지와 그래서 무엇을 뜻하는지를 반드시 함께 쓴다.
- 문장 대신 개조식(명사형 종결)으로 쓰고, 원인·결과·전망은 '→', 방향은 '↑', '↓', 여러 항목은 '·'로 연결한다.
- 수치(%, bp, 지수, 날짜)는 A·B에 있는 그대로 최대한 살린다. 없는 숫자는 만들지 않는다.
- 프레임워크 내부 용어는 아래 치환표대로 쉬운 말로 바꾼다. 예: '반증 테스트 LAPSE' → '급변 점검 조건 미충족 → 판단 보류'.
- 줄 앞에 '·', '-', '•' 같은 글머리표를 붙이지 않는다 (코드가 붙인다).
- 각 줄은 40자 이내의 완결된 표현이어야 한다. 줄 중간에서 끊기거나 '…'로 끝나면 안 된다.
- 모든 값의 글자 수 합계는 250자 이내로 한다 (카카오톡 전송 제한).
- news: AgentNews 핵심 2~3줄. 예: '나스닥 변동폭 0.85% → 기준 1.5% 미달 → 급변 신호 없음'.
- macro: 현재 거시환경 1~2줄 (B 근거만).
- up / base / down: 각 시나리오를 '조건 → SOXL 영향' 한 줄로. 예: '인플레↓·금리 안정 → 반도체 강세'.
- watch: 이번 주 체크할 변수 2~4개를 '·'로 연결한 한 줄.

쉬운 말 치환표 (텔레그램·카카오톡 공통, 왼쪽 표현을 그대로 쓰지 않는다):
- 반증(Falsifier) 테스트 / 반증 조건 → '시장 급변 여부를 확인하는 점검' (카카오톡: '급변 점검')
- LAPSE / 테스트 불가 / 유예 → '조건이 안 돼 판단 보류'
- 병리(pathology) 횟수 → '이상 신호 횟수'
- 베어 스티프닝 → '장기 금리가 단기 금리보다 더 크게 오르는 현상' (카카오톡: '장기금리↑ 더 큼')
- 불 플래트닝 / 베어 플래트닝 / 불 스티프닝 → 어느 만기 금리가 어느 방향으로 더 움직였는지 풀어 쓴다
- vindicated / contested → '맞아떨어짐' / '아직 논쟁 중'

정확한 JSON 키:
{
  "translation": ["..."],
  "agentnews_summary": ["..."],
  "agentnews_themes": ["..."],
  "macro_snapshot": ["..."],
  "scenarios": [
    {"name":"상방 시나리오","conditions":"...","soxl_implication":"...","invalidators":"...","story":"..."},
    {"name":"중립 시나리오","conditions":"...","soxl_implication":"...","invalidators":"...","story":"..."},
    {"name":"하방 시나리오","conditions":"...","soxl_implication":"...","invalidators":"...","story":"..."}
  ],
  "watch_variables": ["..."],
  "key_implication": "...",
  "telegram_briefing": {"what_happened":"...","why_it_matters":"...","macro_view":"...","closing":"..."},
  "kakao": {"news":["..."],"macro":["..."],"up":"...","base":"...","down":"...","watch":"..."}
}
""".strip()


def utc_now() -> dt.datetime:
    return dt.datetime.now(UTC)


def target_date() -> dt.date:
    return utc_now().astimezone(KST).date()


def date_tokens(d: dt.date) -> set[str]:
    return {
        d.isoformat(), d.strftime("%Y/%m/%d"), d.strftime("%m/%d"),
        d.strftime("%m-%d"), d.strftime("%b %d"), d.strftime("%B %d"),
    }


def validate_exact_00z(markdown: str, target: dt.date, content_type: str = "") -> tuple[bool, str]:
    if not markdown or not markdown.strip():
        return False, "empty response"
    body = markdown.strip()
    lower = body.lower()
    if not any(x.lower() in lower for x in date_tokens(target)):
        return False, f"requested date {target.isoformat()} not found"
    midnight = (
        r"\b00:00\s*utc\b", r"\b00:00\s*gmt\b", r"\b00:00z\b",
        r"\b00:00\s*z\b", r"\bmidnight\s*utc\b",
    )
    if not any(re.search(p, lower, re.I) for p in midnight):
        return False, "00:00 UTC marker not found"
    refs = re.findall(r"/finance/updates/(20\d{2}-\d{2}-\d{2})-(\d{2})/", body, re.I)
    for ref_date, ref_hour in refs:
        if ref_date != target.isoformat() or ref_hour != "00":
            return False, f"different update reference found: {ref_date}-{ref_hour}"
    if "text/html" in (content_type or "").lower() and re.search(r"<html\b|<!doctype\s+html", lower):
        return False, "HTML returned instead of Markdown"
    return True, "verified exact date + 00:00 UTC"


def fetch_url(url: str, target: dt.date) -> tuple[str | None, str | None, str]:
    try:
        r = requests.get(url, headers=HEADERS, timeout=30, allow_redirects=True)
        ctype = r.headers.get("Content-Type", "")
        r.raise_for_status()
        ok, reason = validate_exact_00z(r.text, target, ctype)
        if not ok:
            return None, None, reason
        return str(r.url), r.text, reason
    except Exception as exc:
        return None, None, f"{type(exc).__name__}: {exc}"


def fetch_agentnews_00z(target: dt.date) -> tuple[str | None, str]:
    exact = f"{AGENTNEWS_BASE}/finance/updates/{target.isoformat()}-00/"
    url, text, reason = fetch_url(exact, target)
    if url and text:
        return url, text

    # finance.md is accepted only if its BODY independently proves exact 00:00 UTC.
    feed = f"{AGENTNEWS_BASE}/finance.md"
    url2, text2, reason2 = fetch_url(feed, target)
    if url2 and text2:
        return url2, text2

    return None, (
        f"EXACT 00:00 UTC AgentNews update unavailable for {target.isoformat()}. "
        f"No other update time was substituted. Exact URL: {reason}; finance.md: {reason2}."
    )


def retry_deadline(now: dt.datetime) -> dt.datetime:
    h, m = WEEKEND_DEADLINE if now.astimezone(KST).weekday() >= 5 else WEEKDAY_DEADLINE
    deadline = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return max(deadline, now)


def latest_agentnews_update() -> dt.datetime | None:
    """Newest edition listed in the AgentNews finance archive (None if unknown)."""
    try:
        r = requests.get(f"{AGENTNEWS_BASE}/finance/archive.md", headers=HEADERS, timeout=30)
        r.raise_for_status()
    except Exception:
        return None
    stamps = re.findall(r"/finance/updates/(20\d{2}-\d{2}-\d{2})-(\d{2})", r.text)
    if not stamps:
        return None
    d, h = max(stamps)
    return dt.datetime.fromisoformat(f"{d}T{h}:00:00+00:00")


def fetch_with_retry(target: dt.date) -> tuple[str | None, str]:
    deadline = retry_deadline(utc_now())
    attempt = 1
    while True:
        url, text = fetch_agentnews_00z(target)
        if url:
            print(f"AgentNews exact 00:00 UTC verified: {url}", file=sys.stderr)
            return url, text
        if attempt == 1:
            # A normal morning still has yesterday's 18:00 UTC edition. If the
            # archive is older than that, AgentNews has stopped publishing and
            # waiting until the deadline only burns Actions minutes.
            latest = latest_agentnews_update()
            if latest and utc_now() - latest > dt.timedelta(hours=AGENTNEWS_STALE_HOURS):
                text = (
                    f"AgentNews 업데이트가 {latest:%Y-%m-%d %H:%M} UTC 이후 멈춰 있어 "
                    f"{target.isoformat()} 00:00 UTC 원문이 없습니다. 기다리지 않고 종료합니다."
                )
                print(text, file=sys.stderr)
                return None, text
        if utc_now() >= deadline:
            print(text, file=sys.stderr)
            return None, text
        wait_s = min(RETRY_INTERVAL_SECONDS, int((deadline - utc_now()).total_seconds()))
        print(f"AgentNews not ready (attempt {attempt}); retry in {wait_s}s", file=sys.stderr)
        time.sleep(max(wait_s, 1))
        attempt += 1


def fetch_text(url: str, timeout: int = 8, headers: dict | None = None) -> tuple[str, str]:
    try:
        r = requests.get(url, headers=headers or HEADERS, timeout=timeout)
        r.raise_for_status()
        if "charset" not in r.headers.get("content-type", "").lower():
            r.encoding = "utf-8"  # requests would otherwise assume ISO-8859-1
        return r.text, r.headers.get("content-type", "")
    except Exception as exc:
        return "", f"{type(exc).__name__}: {exc}"


def pct_change(new: float, old: float) -> float:
    return (new / old - 1) * 100


def bls_monthly(series_ids: list[str], today: dt.date) -> dict[str, dict[tuple[int, int], float]]:
    """Monthly BLS observations keyed by (year, month) for each series."""
    r = requests.post(
        BLS_API_URL,
        # Two years back so January can still compare last December with the year before.
        json={"seriesid": series_ids, "startyear": str(today.year - 2), "endyear": str(today.year)},
        headers=DATA_HEADERS,
        timeout=30,
    )
    r.raise_for_status()
    data = r.json()
    if data.get("status") != "REQUEST_SUCCEEDED":
        raise RuntimeError(f"BLS API: {data.get('status')} {data.get('message')}")
    out: dict[str, dict[tuple[int, int], float]] = {}
    for series in data["Results"]["series"]:
        values = {}
        for o in series["data"]:
            # M13 is the annual average; "-" marks a missing value.
            if not re.fullmatch(r"M(0[1-9]|1[0-2])", o["period"]):
                continue
            try:
                values[(int(o["year"]), int(o["period"][1:]))] = float(o["value"])
            except ValueError:
                continue
        out[series["seriesID"]] = values
    return out


def monthly_changes(data: dict, sa_id: str, nsa_id: str) -> tuple[tuple[int, int], float, float]:
    """Latest month, month-over-month % (seasonally adjusted), year-over-year % (not adjusted)."""
    sa = data[sa_id]
    latest = max(sa)
    prev = (latest[0], latest[1] - 1) if latest[1] > 1 else (latest[0] - 1, 12)
    nsa = data[nsa_id]
    year_ago = (latest[0] - 1, latest[1])
    return latest, pct_change(sa[latest], sa[prev]), pct_change(nsa[latest], nsa[year_ago])


def price_facts(today: dt.date) -> tuple[list[str], list[str]]:
    """CPI (headline, core) and PPI final demand from the BLS API."""
    ids = ["CUSR0000SA0", "CUUR0000SA0", "CUSR0000SA0L1E", "CUUR0000SA0L1E", "WPSFD4", "WPUFD4"]
    try:
        data = bls_monthly(ids, today)
    except Exception as exc:
        return [], [f"BLS: {type(exc).__name__}: {exc}"]

    facts: list[str] = []
    errors: list[str] = []
    try:
        (y, m), m_all, y_all = monthly_changes(data, "CUSR0000SA0", "CUUR0000SA0")
        _, m_core, y_core = monthly_changes(data, "CUSR0000SA0L1E", "CUUR0000SA0L1E")
        facts.append(
            f"{y}년 {m}월 CPI: 전월 대비 {m_all:+.1f}%, 전년 대비 {y_all:+.1f}% / "
            f"근원 CPI: 전월 대비 {m_core:+.1f}%, 전년 대비 {y_core:+.1f}%"
        )
    except Exception as exc:
        errors.append(f"CPI: {type(exc).__name__}: {exc}")
    try:
        (y, m), m_ppi, y_ppi = monthly_changes(data, "WPSFD4", "WPUFD4")
        facts.append(f"{y}년 {m}월 PPI 최종수요: 전월 대비 {m_ppi:+.1f}%, 전년 대비 {y_ppi:+.1f}%")
    except Exception as exc:
        errors.append(f"PPI: {type(exc).__name__}: {exc}")
    return facts, errors


def treasury_yields(year: int) -> list[dict[str, str]]:
    """Daily Treasury par yield curve rows for one year, newest first."""
    url = TREASURY_CSV_URL.format(year=year)
    r = requests.get(url, headers=DATA_HEADERS, timeout=20)
    r.raise_for_status()
    return list(csv.DictReader(io.StringIO(r.text)))


def rate_facts(today: dt.date) -> tuple[list[str], list[str]]:
    """Treasury yields, 2s10s spread and the fed funds target range."""
    facts: list[str] = []
    errors: list[str] = []

    try:
        rows: list[dict[str, str]] = []
        for year in (today.year, today.year - 1):
            try:
                rows += treasury_yields(year)
            except Exception:
                if year != today.year:
                    raise  # early January: this year's file may not exist yet
            if len(rows) >= 2:
                break
        latest, prev = rows[0], rows[1]
        day = dt.datetime.strptime(latest["Date"], "%m/%d/%Y").date().isoformat()
        for col, name in [("2 Yr", "미국 2년물"), ("10 Yr", "미국 10년물"), ("30 Yr", "미국 30년물")]:
            v, p = float(latest[col]), float(prev[col])
            facts.append(f"{name} 국채금리 {v:.2f}% ({day} 기준, 전 거래일 대비 {round((v - p) * 100):+d}bp)")
        spread = round((float(latest["10 Yr"]) - float(latest["2 Yr"])) * 100)
        facts.append(f"장단기 금리차(10년물-2년물) {spread:+d}bp")
    except Exception as exc:
        errors.append(f"Treasury yields: {type(exc).__name__}: {exc}")

    try:
        r = requests.get(EFFR_URL, headers=DATA_HEADERS, timeout=20)
        r.raise_for_status()
        effr = r.json()["refRates"][0]
        facts.append(
            f"연방기금금리 목표범위 {effr['targetRateFrom']:.2f}~{effr['targetRateTo']:.2f}%, "
            f"실효금리 {effr['percentRate']:.2f}% ({effr['effectiveDate']} 기준)"
        )
    except Exception as exc:
        errors.append(f"EFFR: {type(exc).__name__}: {exc}")

    return facts, errors


def retail_facts(today: dt.date) -> tuple[list[str], list[str]]:
    """Latest advance retail sales from the Census economic indicators widget."""
    econ, err = fetch_text(CENSUS_WIDGET_URL, timeout=20, headers=DATA_HEADERS)
    if not econ:
        return [], [f"Census: {err}"]
    block = re.search(r"Advance Monthly Retail Sales</span>.*?</article>", econ, re.S)
    if not block:
        return [], ["Census: retail sales block not found"]
    block = block.group(0)
    report = re.search(r'class="date">\s*([^<]+?) Report', block)
    level = re.search(r"\$([0-9,.]+) ?B", block)
    # The percentage is unsigned; the icon's CSS class carries the direction.
    direction = re.search(r'class="(increase|decrease)\b', block)
    pct = re.search(r">\s*([0-9.]+)%\s*<", block)
    if not (report and level and pct):
        return [], ["Census: retail sales figures not found"]
    sign = {"increase": "+", "decrease": "-"}.get(direction.group(1) if direction else "", "")
    return [
        f"미국 소매판매 속보치({report.group(1)}): ${level.group(1)}B, 전월 대비 {sign}{pct.group(1)}%"
    ], []


def fomc_facts(today: dt.date) -> tuple[list[str], list[str]]:
    """Decision and inflation sentences quoted from the latest FOMC statement."""
    calendar, err = fetch_text(FOMC_CALENDAR_URL, timeout=20, headers=DATA_HEADERS)
    if not calendar:
        return [], [f"FOMC calendar: {err}"]
    dates = sorted(
        d for d in set(re.findall(r"/newsevents/pressreleases/monetary(\d{8})a\.htm", calendar))
        if d <= today.strftime("%Y%m%d")
    )
    if not dates:
        return [], ["FOMC calendar: no statement link found"]

    latest = dates[-1]
    url = f"https://www.federalreserve.gov/newsevents/pressreleases/monetary{latest}a.htm"
    body, err = fetch_text(url, timeout=20, headers=DATA_HEADERS)
    if not body:
        return [], [f"FOMC statement {latest}: {err}"]

    plain = re.sub(r"<!--.*?-->", " ", body, flags=re.S)
    plain = re.sub(r"<[^>]+>", " ", plain)
    plain = re.sub(r"\s+", " ", plain)
    day = f"{latest[:4]}-{latest[4:6]}-{latest[6:]}"
    facts = []
    decision = re.search(
        r"(?:In support of its goals, )?the Committee decided to (?:raise|lower|maintain)"
        r"[^.]*?target range for the federal funds rate[^.]*\.",
        plain,
        re.I,
    )
    inflation = re.search(r"\bInflation (?:has |remains |remained |moved |eased |declined |picked )[^.]*\.", plain)
    if decision:
        # State the direction in Korean so the model cannot misread raise/lower.
        sentence = decision.group(0)
        action = re.search(r"decided to (raise|lower|maintain)", sentence, re.I).group(1).lower()
        size = re.search(r"by (\d+)/(\d+) percentage point", sentence)
        step = f" {int(size.group(1)) / int(size.group(2)):.2f}%p" if size else ""
        verb = {"raise": f"기준금리{step} 인상", "lower": f"기준금리{step} 인하", "maintain": "기준금리 동결"}[action]
        facts.append(f"최근 FOMC 결정({day}): {verb} (원문: \"{sentence}\")")
    if inflation:
        facts.append(f"최근 FOMC 성명({day}) 물가 평가 원문: \"{inflation.group(0)}\"")
    if not facts:
        return [], [f"FOMC statement {latest}: decision/inflation sentences not found"]
    return facts, []


def fetch_macro_context(today: dt.date) -> tuple[str, list[str]]:
    """Collect a small, auditable set of free official macro facts."""
    facts: list[str] = []
    errors: list[str] = []
    for collect in (rate_facts, fomc_facts, price_facts, retail_facts):
        try:
            f, e = collect(today)
        except Exception as exc:
            f, e = [], [f"{collect.__name__}: {type(exc).__name__}: {exc}"]
        facts += f
        errors += e

    if not facts:
        facts.append("공식 거시자료 자동 수집 결과가 없어 AgentNews 원문만으로 시나리오를 구성해야 함")
    return "\n".join(f"- {x}" for x in facts), errors


def parse_json_text(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        # Some model responses wrap otherwise-valid JSON in prose.
        m = re.search(r"\{.*\}", text, flags=re.S)
        if not m:
            raise
        obj = json.loads(m.group(0))
    if not isinstance(obj, dict):
        raise ValueError("Gemini result is not an object")
    return obj


def normalize_gemini_output(obj: dict) -> dict:
    """Normalize the two-stage Gemini structure without changing its meaning."""
    if not isinstance(obj, dict):
        raise ValueError("Gemini result is not an object")
    aliases = {
        "translation": ("translated_text", "translation_text", "summary"),
        "agentnews_summary": ("summary", "themes"),
        "agentnews_themes": ("themes",),
        "key_implication": ("soxl_analysis", "soxl_statement", "implication"),
    }
    for canonical, names in aliases.items():
        if canonical not in obj or not obj.get(canonical):
            for name in names:
                if obj.get(name):
                    obj[canonical] = obj[name]
                    break
    obj.setdefault("translation", [])
    obj.setdefault("agentnews_summary", [])
    obj.setdefault("agentnews_themes", [])
    obj.setdefault("macro_snapshot", [])
    obj.setdefault("scenarios", [])
    obj.setdefault("watch_variables", [])
    if not isinstance(obj.get("telegram_briefing"), dict):
        obj["telegram_briefing"] = {}
    if not isinstance(obj.get("kakao"), dict):
        obj["kakao"] = {}
    return obj


def as_list(v) -> list:
    if isinstance(v, str):
        return [v]
    return v if isinstance(v, list) else []


def kakao_ok(kakao: dict) -> bool:
    """The Kakao block must carry every section so the message is readable on its own."""
    if not isinstance(kakao, dict):
        return False
    kakao["news"] = as_list(kakao.get("news"))
    kakao["macro"] = as_list(kakao.get("macro"))
    if not [x for x in kakao["news"] if str(x).strip()]:
        return False
    if not [x for x in kakao["macro"] if str(x).strip()]:
        return False
    return all(str(kakao.get(k, "")).strip() for k in ("up", "base", "down", "watch"))


def korean_quality_ok(obj: dict) -> bool:
    obj = normalize_gemini_output(obj)
    translation = as_list(obj.get("translation")); obj["translation"] = translation
    summary = as_list(obj.get("agentnews_summary")); obj["agentnews_summary"] = summary
    themes = as_list(obj.get("agentnews_themes")); obj["agentnews_themes"] = themes
    macro = as_list(obj.get("macro_snapshot")); obj["macro_snapshot"] = macro
    watch = as_list(obj.get("watch_variables")); obj["watch_variables"] = watch
    scenarios = obj.get("scenarios")
    implication = obj.get("key_implication")
    briefing = obj.get("telegram_briefing")
    if len([x for x in translation if str(x).strip()]) < 4: return False
    if len([x for x in summary if str(x).strip()]) < 3: return False
    if len([x for x in themes if str(x).strip()]) < 2: return False
    if len([x for x in macro if str(x).strip()]) < 1: return False
    if not isinstance(scenarios, list) or len(scenarios) < 3: return False
    for x in scenarios[:3]:
        if not isinstance(x, dict): return False
        if not all(str(x.get(k, '')).strip() for k in ('name','conditions','soxl_implication','invalidators','story')): return False
    if len([x for x in watch if str(x).strip()]) < 3: return False
    if not isinstance(implication, str) or not implication.strip(): return False
    if not all(str(briefing.get(k, '')).strip() for k in ('what_happened','why_it_matters','macro_view')): return False
    if not kakao_ok(obj.get("kakao")): return False
    all_text = " ".join(map(str, translation + summary + themes + macro + watch + [implication] + scenarios + [briefing]))
    return len(re.findall(r"[가-힣]", all_text)) >= 120


def gemini_json(system_prompt: str, prompt: str, validate, purpose: str) -> dict:
    """
    Call the configured Gemini models in fallback order and return the first
    JSON object that passes validate(). validate() returns the (possibly
    normalized) object or raises when the response is unusable.
    """
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    if not GEMINI_MODELS:
        raise RuntimeError("No Gemini models are configured")

    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"parts": [{"text": prompt}]}],
        # JSON mode만 사용합니다. responseSchema는 호환성 문제를 피하기 위해
        # 사용하지 않고, 아래의 로컬 JSON/한국어 품질 검증을 적용합니다.
        "generationConfig": {
            "responseMimeType": "application/json",
        },
    }

    retryable_statuses = {429, 500, 502, 503, 504}
    model_errors = []

    # 모델별로 최대 GEMINI_MAX_RETRIES회 시도한 뒤 다음 모델로 fallback.
    for model_index, configured_model in enumerate(GEMINI_MODELS, start=1):
        # Friendly alias -> actual Gemini API endpoint ID.
        model = (
            "gemini-3.1-pro-preview"
            if configured_model == "gemini-3.1-pro"
            else configured_model
        )
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{quote(model, safe='')}:generateContent"
        )
        max_attempts = max(GEMINI_MAX_RETRIES, 1)
        last_error = None

        print(
            f"Gemini model {model_index}/{len(GEMINI_MODELS)}: {model}",
            file=sys.stderr,
        )

        for attempt in range(1, max_attempts + 1):
            try:
                r = requests.post(
                    url,
                    params={"key": GEMINI_API_KEY},
                    headers={"Content-Type": "application/json"},
                    json=payload,
                    timeout=AI_TIMEOUT_SECONDS,
                )
            except requests.RequestException as exc:
                last_error = exc
                if attempt >= max_attempts:
                    model_errors.append(f"{model}: network error: {exc}")
                    break

                wait_s = min(
                    GEMINI_RETRY_MAX_SECONDS,
                    GEMINI_RETRY_BASE_SECONDS * (2 ** (attempt - 1)),
                )
                print(
                    f"Gemini {model} request error "
                    f"(attempt {attempt}/{max_attempts}); retry in {wait_s}s: {exc}",
                    file=sys.stderr,
                )
                time.sleep(wait_s)
                continue

            if r.ok:
                try:
                    data = r.json()
                except ValueError as exc:
                    last_error = exc
                    model_errors.append(f"{model}: invalid JSON HTTP response: {exc}")
                    break

                try:
                    candidates = data.get("candidates") or []
                    if not candidates:
                        feedback = data.get("promptFeedback") or {}
                        raise RuntimeError(
                            f"Gemini returned no candidates; promptFeedback={feedback}"
                        )

                    candidate = candidates[0]
                    finish_reason = candidate.get("finishReason")
                    parts = (candidate.get("content") or {}).get("parts") or []
                    response_text = "\n".join(
                        str(part.get("text", ""))
                        for part in parts
                        if isinstance(part, dict) and part.get("text")
                    ).strip()

                    if not response_text:
                        raise RuntimeError(
                            "Gemini returned no text; "
                            f"finishReason={finish_reason}; "
                            f"candidate={str(candidate)[:1000]}"
                        )

                    obj = validate(parse_json_text(response_text))
                    print(
                        f"Gemini {purpose} succeeded with {model}.",
                        file=sys.stderr,
                    )
                    return obj

                except Exception as exc:
                    # A syntactically valid API response can still be unusable.
                    # Try the next model rather than sending a bad report.
                    model_errors.append(f"{model}: response validation: {exc}")
                    print(
                        f"Gemini {model} response unusable: "
                        f"{type(exc).__name__}: {exc}; trying fallback model.",
                        file=sys.stderr,
                    )
                    break

            detail = r.text[:1200].replace("\n", " ")
            status = r.status_code
            last_error = f"HTTP {status}: {detail}"

            if status not in retryable_statuses:
                # 400/401/403/404 etc. are not transient; move immediately to
                # the next configured model instead of wasting retry time.
                model_errors.append(f"{model}: HTTP {status}: {detail}")
                print(
                    f"Gemini {model} HTTP {status}; trying fallback model.",
                    file=sys.stderr,
                )
                break

            if attempt >= max_attempts:
                model_errors.append(f"{model}: HTTP {status}: {detail}")
                print(
                    f"Gemini {model} HTTP {status} after "
                    f"{attempt}/{max_attempts} attempts; trying fallback model.",
                    file=sys.stderr,
                )
                break

            retry_after = r.headers.get("Retry-After", "")
            try:
                wait_s = max(1, int(float(retry_after))) if retry_after else 0
            except ValueError:
                wait_s = 0

            if not wait_s:
                wait_s = min(
                    GEMINI_RETRY_MAX_SECONDS,
                    GEMINI_RETRY_BASE_SECONDS * (2 ** (attempt - 1)),
                )

            print(
                f"Gemini {model} HTTP {status} "
                f"(attempt {attempt}/{max_attempts}); "
                f"retry in {wait_s}s: {detail}",
                file=sys.stderr,
            )
            time.sleep(wait_s)

        # Do not continue retrying a model after it has failed validation or
        # exhausted its transient-error retries.

    raise RuntimeError(
        "All configured Gemini models failed. "
        + " | ".join(model_errors)
    )


def call_gemini(agent_text: str, macro_context: str) -> dict:
    source = agent_text[:AI_MAX_INPUT_CHARS]
    if len(agent_text) > AI_MAX_INPUT_CHARS:
        source += (
            "\n\n[원문이 입력 길이 제한으로 잘렸음. "
            "잘린 부분의 내용을 추측하지 말 것.]"
        )

    prompt = (
        "아래 A를 먼저 의미 보존 번역하고, 그 번역을 근거로 A의 핵심 요약을 작성한 다음, "
        "B를 별도 근거로 사용해 현재 거시환경과 조건부 SOXL 시나리오를 작성하라. "
        "A와 B의 정보 출처를 섞지 마라. 특히 A의 문장을 더 강하게 만들지 말고, "
        "원문의 조건·반증·불확실성·상태 변화를 그대로 유지하라. "
        "반드시 JSON 객체 하나만 출력하고 지정된 키를 모두 사용하라.\n\n"
        "=== A. AGENTNEWS 원문 (번역의 1차 근거) ===\n" + source + "\n\n"
        "=== B. 현재 거시환경 공식자료 (별도 분석 근거) ===\n" + macro_context + "\n\n"
        "translation은 요약이 아니라 자연스러운 한국어 번역이어야 한다. "
        "agentnews_summary는 translation 이후에 만드는 별도 요약이다. "
        "상방/중립/하방은 조건부 경로이며 예측 확률이나 매매 추천이 아니다. "
        "SOXL 가격 목표와 매수·매도 지시는 만들지 마라. "
        "telegram_briefing과 scenarios[].story는 경제 전문가가 일반인에게 설명하듯 "
        "매끄럽게 이어지는 존댓말 문단으로 쓰고, "
        "kakao는 숫자와 화살표(→, ↑, ↓)를 활용한 개조식으로 전체 250자 이내에 맞춰라."
    )

    def validate(obj: dict) -> dict:
        obj = normalize_gemini_output(obj)
        if not korean_quality_ok(obj):
            raise ValueError(
                "Gemini response failed Korean-language quality check: "
                f"{str(obj)[:1500]}"
            )
        return obj

    return gemini_json(SYSTEM_PROMPT, prompt, validate, "translation")


KAKAO_COMPRESS_PROMPT = r"""
당신은 카카오톡 알림 문구를 줄이는 한국어 금융 편집자다.
입력 JSON의 키와 구조(news, macro, up, base, down, watch)를 그대로 유지하면서 글자 수만 줄인다.
- 수치와 화살표(→, ↑, ↓)는 최대한 살리고, 수식어·중복 표현부터 줄인다.
- 의미를 바꾸거나 새로운 사실·숫자를 추가하지 않는다.
- 각 줄은 완결된 개조식 표현으로 끝내고 '…'로 끝내지 않는다.
- JSON 객체 하나만 출력한다.
""".strip()


def compress_kakao(kakao: dict, current_len: int) -> dict:
    """Ask Gemini to shorten the Kakao block instead of cutting sentences mid-way."""
    target = max(150, KAKAO_CONTENT_TARGET - max(0, current_len - KAKAO_TEXT_LIMIT))
    prompt = (
        f"아래 카카오톡 요약을 메시지로 조립하면 {current_len}자로, 전송 제한 "
        f"{KAKAO_TEXT_LIMIT}자를 넘는다. 모든 값의 글자 수 합계를 {target}자 이내로 줄여라.\n\n"
        + json.dumps(kakao, ensure_ascii=False)
    )

    def validate(obj: dict) -> dict:
        if not kakao_ok(obj):
            raise ValueError(f"compressed Kakao block is incomplete: {str(obj)[:500]}")
        return obj

    return gemini_json(KAKAO_COMPRESS_PROMPT, prompt, validate, "Kakao compression")


def clean(value) -> str:
    """Safely normalize a Gemini output value for notification text."""
    if value is None:
        return ""
    # Gemini JSON should contain strings, but tolerate simple non-string values
    # without crashing the whole report.
    return re.sub(r"\s+", " ", str(value)).strip()


def build_telegram(url: str, target: dt.date, obj: dict) -> str:
    """Narrative briefing written by Gemini, framed by fixed section headers."""
    briefing = obj.get("telegram_briefing") or {}
    watch = [clean(x) for x in obj.get("watch_variables", []) if clean(x)]
    headline = clean(obj.get("key_implication"))

    lines = [f"📰 SOXL 데일리 브리핑 | {target.isoformat()}", "━━━━━━━━━━━━━━"]
    if headline:
        lines += [f"💡 {headline}"]

    sections = [
        ("🗞️ 무슨 일이 있었나", "what_happened"),
        ("🤔 왜 중요한가", "why_it_matters"),
        ("🌐 지금의 경제 환경", "macro_view"),
    ]
    for title, key in sections:
        text = clean(briefing.get(key))
        if text:
            lines += ["", title, text]

    lines += ["", "📈 SOXL, 앞으로의 갈림길"]
    scenario_labels = [("🟢", "상방"), ("🟡", "중립"), ("🔴", "하방")]
    for (icon, label), item in zip(scenario_labels, obj.get("scenarios", [])[:3]):
        if isinstance(item, dict):
            lines.append(f"{icon} {label} — {clean(item.get('story'))}")

    if watch:
        lines += ["", "👀 이번 주 체크포인트"]
        lines += [f"• {x}" for x in watch[:6]]

    closing = clean(briefing.get("closing"))
    if closing:
        lines += ["", f"🎯 {closing}"]

    lines += ["", f"🔗 원문: {url}"]
    return "\n".join(lines)


def kakao_line(value) -> str:
    """Gemini sometimes adds its own bullet; the layout below adds one already."""
    return re.sub(r"^(?:[·•*]\s*|-\s+)+", "", clean(value))  # keep "-0.3%" intact


def build_kakao(target: dt.date, kakao: dict) -> str:
    """Compact Kakao summary; Gemini writes the lines, the layout is fixed here."""
    news = [kakao_line(x) for x in as_list(kakao.get("news")) if kakao_line(x)]
    macro = [kakao_line(x) for x in as_list(kakao.get("macro")) if kakao_line(x)]
    lines = [f"📰 SOXL | {target.isoformat()}", "1️⃣ 🗞️ 뉴스"]
    lines += [f"· {x}" for x in news]
    lines += ["2️⃣ 🌐 거시"]
    lines += [f"· {x}" for x in macro]
    lines += [
        "3️⃣ 📈 시나리오",
        f"🟢 {kakao_line(kakao.get('up'))}",
        f"🟡 {kakao_line(kakao.get('base'))}",
        f"🔴 {kakao_line(kakao.get('down'))}",
        f"4️⃣ 👀 체크: {kakao_line(kakao.get('watch'))}",
    ]
    return "\n".join(lines)


def truncate_lines(text: str, limit: int) -> str:
    """Last-resort hard limit that drops whole trailing lines instead of cutting mid-line."""
    if len(text) <= limit:
        return text
    kept = []
    used = 0
    for line in text.splitlines():
        extra = len(line) + (1 if kept else 0)
        if used + extra > limit - 1:
            break
        kept.append(line)
        used += extra
    return "\n".join(kept).rstrip() + "…"


def fit_kakao(target: dt.date, kakao: dict) -> dict:
    """Have Gemini shorten the Kakao block while it is over the send limit."""
    for _ in range(KAKAO_COMPRESS_ROUNDS):
        length = len(build_kakao(target, kakao))
        if length <= KAKAO_TEXT_LIMIT:
            break
        print(f"Kakao draft is {length}/{KAKAO_TEXT_LIMIT} chars; asking Gemini to shorten.", file=sys.stderr)
        try:
            kakao = compress_kakao(kakao, length)
        except Exception as exc:
            print(f"Kakao compression failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            break
    return kakao


def build_outputs(url: str, target: dt.date, obj: dict) -> dict[str, str]:
    """
    Notification formatting:
    - Telegram: expert-to-layperson narrative briefing.
    - KakaoTalk: numbers + arrows summary within the 380-char limit.
    """
    obj = normalize_gemini_output(obj)
    telegram = build_telegram(url, target, obj)
    kaka = truncate_lines(build_kakao(target, obj.get("kakao") or {}), KAKAO_TEXT_LIMIT)
    return {"telegram": telegram, "kakaotalk": kaka}


def send_telegram(text: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        raise RuntimeError("Telegram secrets are missing: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.")
    url = TELEGRAM_URL.format(token=token)
    # Telegram 메시지 제한을 고려해 안전하게 분할 전송합니다.
    chunks = [text[i:i+3900] for i in range(0, len(text), 3900)] or [""]
    for chunk in chunks:
        r = requests.post(
            url,
            json={"chat_id": chat_id, "text": chunk},
            timeout=25,
        )
        r.raise_for_status()


def refresh_kakao_access_token() -> str:
    client_id = os.getenv("KAKAO_REST_API_KEY", "").strip()
    client_secret = os.getenv("KAKAO_CLIENT_SECRET", "").strip()
    refresh_token = os.getenv("KAKAO_REFRESH_TOKEN", "").strip()
    if not client_id or not refresh_token:
        raise RuntimeError(
            "Kakao secrets are missing: KAKAO_REST_API_KEY and KAKAO_REFRESH_TOKEN."
        )
    data = {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "refresh_token": refresh_token,
    }
    if client_secret:
        data["client_secret"] = client_secret
    r = requests.post(KAKAO_TOKEN_URL, data=data, timeout=25)
    r.raise_for_status()
    body = r.json()
    access_token = body.get("access_token")
    if not access_token:
        raise RuntimeError("Kakao token response did not contain access_token.")
    if body.get("refresh_token"):
        # Kakao only issues a new refresh token when the current one has less than
        # a month left. The stored secret cannot be updated from here, so warn.
        NOTICES.append(
            "카카오 refresh token 만료가 1개월 이내로 다가왔습니다. "
            "PC에서 kakao_sender.py auth로 재인증한 뒤 GitHub Secret "
            "KAKAO_REFRESH_TOKEN을 새 값으로 바꿔 주세요."
        )
    return access_token


def send_kakao(text: str) -> None:
    access = refresh_kakao_access_token()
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


def main() -> int:
    today = target_date()
    url, agent_text = fetch_with_retry(today)
    if not url:
        payload = {
            "telegram": f"📰 AgentNews 00:00 UTC\n{agent_text}",
            "kakaotalk": "AgentNews 00:00 UTC 원문을 확인할 수 없어 번역을 생략했습니다.",
        }
    else:
        # Save only the AgentNews source for debugging/audit.
        cache = Path("agentnews_cache")
        cache.mkdir(exist_ok=True)
        (cache / f"agentnews_{today.isoformat()}_00.md").write_text(agent_text, encoding="utf-8")
        try:
            print(
                "Gemini translation fallback order: "
                + " -> ".join(GEMINI_MODELS)
                + " (JSON mode)",
                file=sys.stderr,
            )
            macro_context, macro_errors = fetch_macro_context(today)
            print("Current macro context collected:", file=sys.stderr)
            print(macro_context, file=sys.stderr)
            if macro_errors:
                print("Macro source warnings: " + " | ".join(macro_errors), file=sys.stderr)
            result = call_gemini(agent_text, macro_context)
            result["kakao"] = fit_kakao(today, result["kakao"])
            payload = build_outputs(url, today, result)
            print("Gemini Korean translation completed.", file=sys.stderr)
        except Exception as exc:
            print(f"Gemini translation failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            payload = {
                "telegram": f"📰 AgentNews 00:00 UTC | {today.isoformat()}\nGemini 한국어 번역에 실패했습니다. 원문 외의 데이터를 사용하지 않았습니다.\n원문: {url}",
                "kakaotalk": "Gemini 번역 실패: AgentNews 외 데이터는 사용하지 않았습니다.",
            }

    out = json.dumps(payload, ensure_ascii=False, indent=2)
    Path("latest_soxl_report.json").write_text(out, encoding="utf-8")
    Path("latest_soxl_report.txt").write_text(payload["telegram"], encoding="utf-8")
    print("JSON report saved: latest_soxl_report.json")

    errors = []
    delivered = []
    try:
        print("Sending Telegram...", file=sys.stderr)
        send_telegram(payload["telegram"])
        delivered.append("Telegram")
        print("Telegram send completed.", file=sys.stderr)
    except Exception as exc:
        errors.append(f"Telegram: {type(exc).__name__}: {exc}")

    try:
        print(f"Kakao report length: {len(payload['kakaotalk'])}/{KAKAO_TEXT_LIMIT}", file=sys.stderr)
        print("Sending KakaoTalk...", file=sys.stderr)
        send_kakao(payload["kakaotalk"])
        delivered.append("Kakao")
        print("KakaoTalk send completed.", file=sys.stderr)
    except Exception as exc:
        errors.append(f"Kakao: {type(exc).__name__}: {exc}")

    print(out)
    for e in errors:
        print(f"::warning::{e}")
    notices = NOTICES + [f"발송 실패 — {e}" for e in errors]
    if notices and "Telegram" in delivered:
        try:
            send_telegram("⚠️ SOXL 자동 발송 점검\n" + "\n".join(f"• {x}" for x in notices))
        except Exception as exc:
            print(f"Telegram notice failed: {type(exc).__name__}: {exc}", file=sys.stderr)

    if not delivered:
        # Nothing reached the user: fail so the next automatic run retries.
        print("\n".join(errors), file=sys.stderr)
        return 1
    # At least one channel delivered: count today's report as sent so the backup
    # schedules do not resend it (a failed channel is reported via the notice).
    print(f"Delivered via: {', '.join(delivered)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
