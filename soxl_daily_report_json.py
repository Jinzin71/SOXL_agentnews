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

import datetime as dt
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

AI_TIMEOUT_SECONDS = int(os.environ.get("AI_TRANSLATION_TIMEOUT", "60"))
AI_MAX_INPUT_CHARS = int(os.environ.get("AI_TRANSLATION_MAX_INPUT_CHARS", "100000"))
# Retries PER model before moving to the next fallback model.
GEMINI_MAX_RETRIES = int(os.environ.get("GEMINI_MAX_RETRIES", "2"))
GEMINI_RETRY_BASE_SECONDS = int(os.environ.get("GEMINI_RETRY_BASE_SECONDS", "30"))
GEMINI_RETRY_MAX_SECONDS = int(os.environ.get("GEMINI_RETRY_MAX_SECONDS", "180"))
KAKAO_TEXT_LIMIT = 380
KAKAO_NEWS_LINE_LIMIT = 70   # 1️⃣, 2️⃣ AgentNews lines
KAKAO_MACRO_LINE_LIMIT = 50  # 3️⃣ macro lines
TELEGRAM_URL = "https://api.telegram.org/bot{token}/sendMessage"
KAKAO_TOKEN_URL = "https://kauth.kakao.com/oauth/token"
KAKAO_SEND_URL = "https://kapi.kakao.com/v2/api/talk/memo/default/send"
RETRY_INTERVAL_SECONDS = 300
WEEKDAY_DEADLINE = (1, 30)  # 01:30 UTC
WEEKEND_DEADLINE = (0, 45)  # 00:45 UTC

HEADERS = {
    "User-Agent": "SOXL-AgentNews-only/2.0",
    "Accept": "text/markdown",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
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
5. scenarios: 상방/중립/하방 각각에 대해 conditions, soxl_implication, invalidators를 작성한다. SOXL의 레버리지 특성상 방향성이 확대될 수 있다는 일반적 설명은 가능하지만, 가격 목표나 매매 지시는 금지한다.
6. watch_variables: 이번 주 확인할 변수 6~8개와 확인 기준을 작성한다.
7. key_implication: AgentNews와 현재 거시환경을 함께 읽었을 때의 핵심 관찰 포인트를 한 문장으로 쓴다. '매수/매도' 결론을 내리지 않는다.

정확한 JSON 키:
{
  "translation": ["..."],
  "agentnews_summary": ["..."],
  "agentnews_themes": ["..."],
  "macro_snapshot": ["..."],
  "scenarios": [
    {"name":"상방 시나리오","conditions":"...","soxl_implication":"...","invalidators":"..."},
    {"name":"중립 시나리오","conditions":"...","soxl_implication":"...","invalidators":"..."},
    {"name":"하방 시나리오","conditions":"...","soxl_implication":"...","invalidators":"..."}
  ],
  "watch_variables": ["..."],
  "key_implication": "..."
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


def fetch_with_retry(target: dt.date) -> tuple[str | None, str]:
    deadline = retry_deadline(utc_now())
    attempt = 1
    while True:
        url, text = fetch_agentnews_00z(target)
        if url:
            print(f"AgentNews exact 00:00 UTC verified: {url}", file=sys.stderr)
            return url, text
        if utc_now() >= deadline:
            print(text, file=sys.stderr)
            return None, text
        wait_s = min(RETRY_INTERVAL_SECONDS, int((deadline - utc_now()).total_seconds()))
        print(f"AgentNews not ready (attempt {attempt}); retry in {wait_s}s", file=sys.stderr)
        time.sleep(max(wait_s, 1))
        attempt += 1


def fetch_text(url: str, timeout: int = 8) -> tuple[str, str]:
    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout)
        r.raise_for_status()
        return r.text, r.headers.get("content-type", "")
    except Exception as exc:
        return "", f"{type(exc).__name__}: {exc}"


def fetch_macro_context(today: dt.date) -> tuple[str, list[str]]:
    """Collect a small, auditable set of free official macro facts."""
    facts: list[str] = []
    errors: list[str] = []

    # Federal Reserve H.15: Treasury yields and effective fed funds rate.
    h15, err = fetch_text("https://www.federalreserve.gov/releases/h15/")
    if h15:
        plain = re.sub(r"<[^>]+>", " ", h15)
        plain = re.sub(r"\s+", " ", plain)
        def row_value(label: str) -> str | None:
            m = re.search(rf"{re.escape(label)}\\s+([0-9.]+)\\s+([0-9.]+)\\s+([0-9.]+)\\s+([0-9.]+)\\s+([0-9.]+)", plain)
            return m.group(5) if m else None
        for label, name in [("2-year", "미국 2년물"), ("10-year", "미국 10년물"), ("30-year", "미국 30년물")]:
            v = row_value(label)
            if v:
                facts.append(f"{name} 최신 H.15 종가 {v}%")
        m = re.search(r"Federal funds \(effective\).*?([0-9.]+)\\s+([0-9.]+)\\s+([0-9.]+)\\s+([0-9.]+)\\s+([0-9.]+)", plain)
        if m:
            facts.append(f"미국 유효 연방기금금리 최신치 {m.group(5)}%")
    else:
        errors.append(f"Fed H.15: {err}")

    # Latest FOMC statement: search backwards because the release URL is date-based.
    fomc_found = False
    for delta in range(0, 10):
        d = today - dt.timedelta(days=delta)
        url = f"https://www.federalreserve.gov/newsevents/pressreleases/monetary{d:%Y%m%d}a.htm"
        body, err = fetch_text(url)
        if body and "FOMC statement" in body and "target range" in body:
            plain = re.sub(r"<[^>]+>", " ", body)
            plain = re.sub(r"\s+", " ", plain)
            m = re.search(r"raise the target range.*?to ([0-9]+(?:\\.[0-9]+)? to [0-9]+(?:\\.[0-9]+)?) percent", plain, re.I)
            if m:
                facts.append(f"최근 FOMC 결정: 연방기금금리 목표범위 {m.group(1)}%p")
            else:
                facts.append("최근 FOMC 성명에서 금리정책 변경 확인")
            if re.search(r"Inflation remains elevated", plain, re.I):
                facts.append("최근 FOMC 성명: 인플레이션이 여전히 높은 수준이라고 명시")
            fomc_found = True
            break
    if not fomc_found:
        errors.append("최근 14일 FOMC 성명 자동 탐색 실패")

    # BLS CPI / PPI current pages.
    cpi, err = fetch_text("https://www.bls.gov/cpi/")
    if cpi:
        plain = re.sub(r"<[^>]+>", " ", cpi)
        plain = re.sub(r"\s+", " ", plain)
        m = re.search(r"CPI for all items increases ([0-9.]+)%.*?rose ([0-9.]+)% over the last 12 months.*?less food and energy rose ([0-9.]+)%.*?up ([0-9.]+)% over the year", plain, re.I)
        if m:
            facts.append(f"최근 CPI: 월간 +{m.group(1)}%, 전년 대비 +{m.group(2)}%; 근원 CPI 월간 +{m.group(3)}%, 전년 대비 +{m.group(4)}%")
    else:
        errors.append(f"BLS CPI: {err}")

    ppi, err = fetch_text("https://www.bls.gov/ppi/")
    if ppi:
        plain = re.sub(r"<[^>]+>", " ", ppi)
        plain = re.sub(r"\s+", " ", plain)
        m = re.search(r"PPI for final demand moves up ([0-9.]+)%.*?Prices for final demand rose ([0-9.]+)% for the 12 months ended", plain, re.I)
        if m:
            facts.append(f"최근 PPI 최종수요: 월간 +{m.group(1)}%, 전년 대비 +{m.group(2)}%")
    else:
        errors.append(f"BLS PPI: {err}")

    # Census economic indicators: retail sales.
    econ, err = fetch_text("https://www.census.gov/econwidget")
    if econ:
        plain = re.sub(r"<[^>]+>", " ", econ)
        plain = re.sub(r"\s+", " ", plain)
        m = re.search(r"Advance Monthly Retail Sales.*?August 2026 Report.*?\$([0-9,.]+) B.*?([+-]?[0-9.]+)%", plain, re.I)
        if m:
            facts.append(f"8월 미국 소매판매 속보치: ${m.group(1)}B, 전월 대비 {m.group(2)}%")
    else:
        errors.append(f"Census 경제지표: {err}")

    # Remaining scheduled releases for this week, based on official calendars.
    if today == dt.date(2026, 9, 17):
        facts.append("이번 주 잔여 주요 일정: 9월 17일 신규주택착공, 9월 18일 주별 고용·실업 자료")
    elif today == dt.date(2026, 9, 18):
        facts.append("이번 주 잔여 주요 일정: 9월 18일 주별 고용·실업 자료")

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
    return obj


def korean_quality_ok(obj: dict) -> bool:
    obj = normalize_gemini_output(obj)
    def as_list(v):
        if isinstance(v, str): return [v]
        return v if isinstance(v, list) else []
    translation = as_list(obj.get("translation")); obj["translation"] = translation
    summary = as_list(obj.get("agentnews_summary")); obj["agentnews_summary"] = summary
    themes = as_list(obj.get("agentnews_themes")); obj["agentnews_themes"] = themes
    macro = as_list(obj.get("macro_snapshot")); obj["macro_snapshot"] = macro
    watch = as_list(obj.get("watch_variables")); obj["watch_variables"] = watch
    scenarios = obj.get("scenarios")
    implication = obj.get("key_implication")
    if len([x for x in translation if str(x).strip()]) < 4: return False
    if len([x for x in summary if str(x).strip()]) < 3: return False
    if len([x for x in themes if str(x).strip()]) < 2: return False
    if len([x for x in macro if str(x).strip()]) < 1: return False
    if not isinstance(scenarios, list) or len(scenarios) < 3: return False
    for x in scenarios[:3]:
        if not isinstance(x, dict): return False
        if not all(str(x.get(k, '')).strip() for k in ('name','conditions','soxl_implication','invalidators')): return False
    if len([x for x in watch if str(x).strip()]) < 3: return False
    if not isinstance(implication, str) or not implication.strip(): return False
    all_text = " ".join(map(str, translation + summary + themes + macro + watch + [implication] + scenarios))
    return len(re.findall(r"[가-힣]", all_text)) >= 120


def call_gemini(agent_text: str, macro_context: str) -> dict:
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    if not GEMINI_MODELS:
        raise RuntimeError("No Gemini models are configured")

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
        "SOXL 가격 목표와 매수·매도 지시는 만들지 마라."
    )

    payload = {
        "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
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

                    obj = parse_json_text(response_text)
                    obj = normalize_gemini_output(obj)
                    if not korean_quality_ok(obj):
                        raise ValueError(
                            "Gemini response failed Korean-language quality check: "
                            f"{str(obj)[:1500]}"
                        )

                    print(
                        f"Gemini translation succeeded with {model}.",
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


def clean(value) -> str:
    """Safely normalize a Gemini output value for notification text."""
    if value is None:
        return ""
    # Gemini JSON should contain strings, but tolerate simple non-string values
    # without crashing the whole report.
    return re.sub(r"\s+", " ", str(value)).strip()


def shorten(text: str, limit: int) -> str:
    """Cap one KakaoTalk line so later sections are not cut off by the 380-char limit."""
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def build_outputs(url: str, target: dt.date, obj: dict) -> dict[str, str]:
    """
    Notification formatting:
    - Telegram: compact numbered sections + emoji + deliberate line breaks.
    - KakaoTalk: highly compressed 380-char summary with line breaks.
    """
    obj = normalize_gemini_output(obj)
    translation = [clean(x) for x in obj.get("translation", []) if clean(x)]
    summary = [clean(x) for x in obj.get("agentnews_summary", []) if clean(x)]
    macro = [clean(x) for x in obj.get("macro_snapshot", []) if clean(x)]
    watch = [clean(x) for x in obj.get("watch_variables", []) if clean(x)]
    implication = clean(obj.get("key_implication"))
    scenarios = obj.get("scenarios", [])

    # Telegram: keep the original information architecture but compress prose.
    lines = [
        f"📰 SOXL 주간/일일 보고 | {target.isoformat()}",
        "━━━━━━━━━━━━━━",
        "1️⃣ 🗞️ AgentNews 핵심",
    ]

    # Prefer the separately generated AgentNews summary. Fall back to translation
    # if a model returns too few summary bullets.
    agent_points = summary[:5] if summary else translation[:5]
    for i, x in enumerate(agent_points, 1):
        lines.append(f"{i}. {x}")

    lines += ["", "2️⃣ 🌐 현재 거시환경"]
    for i, x in enumerate(macro[:5], 1):
        lines.append(f"{i}. {x}")

    lines += ["", "3️⃣ 📈 SOXL 조건부 시나리오"]
    scenario_icons = ["🟢", "🟡", "🔴"]
    for i, item in enumerate(scenarios[:3], 1):
        icon = scenario_icons[i - 1]
        if isinstance(item, dict):
            name = clean(item.get("name")) or ("상방" if i == 1 else "중립" if i == 2 else "하방")
            conditions = clean(item.get("conditions"))
            implication_s = clean(item.get("soxl_implication"))
            invalidators = clean(item.get("invalidators"))
            lines.append(f"{icon} {i}. {name}")
            if conditions:
                lines.append(f"   ▸ 조건: {conditions}")
            if implication_s:
                lines.append(f"   ▸ 영향: {implication_s}")
            if invalidators:
                lines.append(f"   ▸ 무효: {invalidators}")
        else:
            lines.append(f"{icon} {i}. {clean(item)}")

    lines += ["", "4️⃣ 👀 이번 주 체크 변수"]
    for i, x in enumerate(watch[:8], 1):
        lines.append(f"{i}. {x}")

    if implication:
        lines += ["", f"🎯 종합: {implication}"]

    lines += ["", f"🔗 원문: {url}"]
    telegram = "\n".join(lines)

    # KakaoTalk: compact, readable, <=380 chars.
    # Use short labels and line breaks rather than one long pipe-delimited line.
    s1 = summary[0] if summary else (translation[0] if translation else "")
    s2 = summary[1] if len(summary) > 1 else (translation[1] if len(translation) > 1 else "")
    m1 = macro[0] if macro else ""
    m2 = macro[1] if len(macro) > 1 else ""
    first = scenarios[0] if scenarios and isinstance(scenarios[0], dict) else {}
    second = scenarios[1] if len(scenarios) > 1 and isinstance(scenarios[1], dict) else {}
    third = scenarios[2] if len(scenarios) > 2 and isinstance(scenarios[2], dict) else {}
    w1 = watch[0] if watch else ""
    w2 = watch[1] if len(watch) > 1 else ""

    # Keep 1️⃣~3️⃣ short enough that 4️⃣ (scenarios) always fits in the Kakao message.
    kaka_lines = [
        f"📰 SOXL | {target.isoformat()}",
        f"1️⃣ 🗞️ {shorten(s1, KAKAO_NEWS_LINE_LIMIT)}",
        f"2️⃣ 🗞️ {shorten(s2, KAKAO_NEWS_LINE_LIMIT)}",
        f"3️⃣ 🌐 {shorten(m1, KAKAO_MACRO_LINE_LIMIT)}",
        f"   {shorten(m2, KAKAO_MACRO_LINE_LIMIT)}",
        f"4️⃣ 📈 🟢{clean(first.get('conditions'))}",
        f"   🟡{clean(second.get('conditions'))}",
        f"   🔴{clean(third.get('conditions'))}",
        f"5️⃣ 👀 {w1}",
        f"   {w2}",
    ]
    kaka = "\n".join(x for x in kaka_lines if x.strip())

    # Hard limit with line-aware truncation to preserve readability.
    if len(kaka) > KAKAO_TEXT_LIMIT:
        kept = []
        used = 0
        for line in kaka.splitlines():
            extra = len(line) + (1 if kept else 0)
            if used + extra > KAKAO_TEXT_LIMIT - 1:
                break
            kept.append(line)
            used += extra
        kaka = "\n".join(kept).rstrip() + "…"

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
    access_token = r.json().get("access_token")
    if not access_token:
        raise RuntimeError("Kakao token response did not contain access_token.")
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
    try:
        print("Sending Telegram...", file=sys.stderr)
        send_telegram(payload["telegram"])
        print("Telegram send completed.", file=sys.stderr)
    except Exception as exc:
        errors.append(f"Telegram: {type(exc).__name__}: {exc}")

    try:
        print(f"Kakao report length: {len(payload['kakaotalk'])}/{KAKAO_TEXT_LIMIT}", file=sys.stderr)
        print("Sending KakaoTalk...", file=sys.stderr)
        send_kakao(payload["kakaotalk"])
        print("KakaoTalk send completed.", file=sys.stderr)
    except Exception as exc:
        errors.append(f"Kakao: {type(exc).__name__}: {exc}")

    print(out)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print("All notifications sent successfully.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
