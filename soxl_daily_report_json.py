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
        "summary": {"type": "array", "items": {"type": "string"}},
        "themes": {"type": "array", "items": {"type": "string"}},
        "key_implication": {"type": "string"},
    },
    "required": ["summary", "themes", "key_implication"],
}

SYSTEM_PROMPT = """
당신은 미국 금융시장 전문 한국어 편집자다.

입력은 두 종류다.
A) 검증된 AgentNews Finance 00:00 UTC 원문
B) 실행 시점에 무료 공식 공개자료에서 수집한 현재 거시환경 사실

반드시 A와 B를 구분해서 사용한다. A의 번역·요약과 B의 현재 거시환경 분석을
섞어 원문에 없던 사실을 원문 내용처럼 표현하지 않는다.

목표:
1) AgentNews 원문을 자연스러운 한국어로 번역한다.
2) 번역 내용을 다시 3~5개 핵심 포인트로 압축한다.
3) B의 현재 거시환경을 반영해 SOXL에 영향을 줄 수 있는 조건부 시나리오를
   상방/중립/하방 3개로 정리한다. 어느 시나리오가 '더 좋다/나쁘다'고 평가하거나
   매수·매도를 지시하지 말고, 각 시나리오가 성립하기 위한 관찰 조건과
   무효화 조건을 제시한다.
4) 이번 주에 확인할 변수를 6~8개로 정리한다.

반드시 지킬 것:
- 숫자, 날짜, 시간, %, bp, 금리, 지수, 티커는 제공된 자료와 일치하게 보존한다.
- 공식자료에 없는 숫자를 추정하지 않는다.
- SOXL 가격 자체를 제공된 자료에 없으면 만들지 않는다.
- AgentNews에 없는 시장 해석은 '현재 거시환경 자료에 근거한 분석'으로 취급한다.
- 불확실성, 인과관계의 한계, 반증 조건을 명시한다.
- '상방/중립/하방'은 예측 확률이나 추천 순위가 아니라 조건부 시나리오다.
- 영어 문장을 남기지 않는다. 티커·고유명사·필요한 지표명은 예외다.
- 결과는 JSON 하나만 반환한다.

정확한 JSON 키:
{
  "translation": ["AgentNews 번역 문장 5~8개"],
  "agentnews_summary": ["AgentNews 핵심 요약 3~5개"],
  "macro_snapshot": ["현재 거시환경 핵심 4~7개"],
  "scenarios": [
    {"name":"상방 시나리오","conditions":"조건","soxl_implication":"조건 충족 시 SOXL에 나타날 수 있는 방향성","invalidators":"무효화 조건"},
    {"name":"중립 시나리오","conditions":"조건","soxl_implication":"조건 충족 시 SOXL에 나타날 수 있는 방향성","invalidators":"무효화 조건"},
    {"name":"하방 시나리오","conditions":"조건","soxl_implication":"조건 충족 시 SOXL에 나타날 수 있는 방향성","invalidators":"무효화 조건"}
  ],
  "watch_variables": ["변수 + 확인 기준 6~8개"],
  "key_implication": "전체를 관통하는 한 문장"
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
    """Normalize Gemini output while tolerating minor field-name variations."""
    if not isinstance(obj, dict):
        raise ValueError("Gemini result is not an object")
    aliases = {
        "translation": ("summary",),
        "agentnews_summary": ("themes",),
        "key_implication": ("soxl_analysis", "soxl_statement", "implication"),
    }
    for canonical, names in aliases.items():
        if canonical not in obj:
            for name in names:
                if name in obj and obj[name]:
                    obj[canonical] = obj[name]
                    break
    if "translation" not in obj and "summary" in obj:
        obj["translation"] = obj["summary"]
    if "agentnews_summary" not in obj and "themes" in obj:
        obj["agentnews_summary"] = obj["themes"]
    obj.setdefault("macro_snapshot", [])
    obj.setdefault("scenarios", [])
    obj.setdefault("watch_variables", [])
    return obj


def korean_quality_ok(obj: dict) -> bool:
    obj = normalize_gemini_output(obj)
    translation = obj.get("translation")
    summary = obj.get("agentnews_summary")
    macro = obj.get("macro_snapshot")
    scenarios = obj.get("scenarios")
    watch = obj.get("watch_variables")
    implication = obj.get("key_implication")

    if isinstance(translation, str):
        translation = [translation]
        obj["translation"] = translation
    if isinstance(summary, str):
        summary = [summary]
        obj["agentnews_summary"] = summary
    if isinstance(macro, str):
        macro = [macro]
        obj["macro_snapshot"] = macro
    if isinstance(watch, str):
        watch = [watch]
        obj["watch_variables"] = watch

    if not isinstance(translation, list) or len([x for x in translation if str(x).strip()]) < 3:
        return False
    if not isinstance(summary, list) or len([x for x in summary if str(x).strip()]) < 2:
        return False
    if not isinstance(macro, list) or len([x for x in macro if str(x).strip()]) < 1:
        return False
    if not isinstance(scenarios, list) or len(scenarios) < 3:
        return False
    if not isinstance(watch, list) or len([x for x in watch if str(x).strip()]) < 3:
        return False
    if not isinstance(implication, str) or not implication.strip():
        return False
    scenario_text = " ".join(json.dumps(x, ensure_ascii=False) for x in scenarios)
    all_text = " ".join(str(x) for x in translation + summary + macro + watch + [implication]) + " " + scenario_text
    hangul = len(re.findall(r"[가-힣]", all_text))
    return hangul >= 80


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
        "다음 두 자료를 이용해 번역·요약·조건부 시나리오를 작성하라. "
        "AgentNews 원문은 번역/요약의 근거이고, 거시환경 자료는 현재 환경 분석의 근거다. "
        "반드시 JSON 객체 하나만 출력하라.\n\n"
        "=== A. AGENTNEWS 원문 ===\n" + source + "\n\n"
        "=== B. 현재 거시환경 공식자료 ===\n" + macro_context + "\n\n"
        "상방/중립/하방은 예측이나 추천이 아니라 조건부 시나리오다. "
        "SOXL 가격 목표나 매수·매도 지시는 만들지 마라. "
        "반드시 지정된 JSON 키를 사용하라."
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

    kaka_lines = [
        f"📰 SOXL | {target.isoformat()}",
        f"1️⃣ 🗞️ {s1}",
        f"2️⃣ 🗞️ {s2}",
        f"3️⃣ 🌐 {m1}",
        f"   {m2}",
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
