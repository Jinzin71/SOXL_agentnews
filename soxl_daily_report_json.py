#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AgentNews-only SOXL report.

- Fetch ONLY the exact AgentNews Finance 00:00 UTC edition.
- Translate/summarize that Markdown with Gemini API.
- NO OpenAI API.
- NO Yahoo Finance, Treasury/FRED, Direxion, earnings, technical indicators,
  macro data, external market data, or locally generated market scenarios.
- If Gemini fails, return a clear failure message rather than substituting
  unrelated data.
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

입력은 AgentNews Finance의 검증된 00:00 UTC Markdown 원문 하나뿐이다.
반드시 입력 원문에 있는 내용만 사용한다. 외부 지식, 다른 뉴스, 현재 시장 데이터,
추측, 임의의 수치, 새로운 전망을 절대로 추가하지 않는다.

목표는 영어 원문을 '자연스러운 한국어'로 번역하면서 핵심 논리를 압축하는 것이다.
단순 영어 단어 치환이 아니라 문장 전체의 의미와 금융 문맥을 한국어로 표현한다.

반드시 지킬 것:
1. 핵심 내용을 5~8개 한국어 문장으로 정리한다.
2. 핵심 테마를 2~5개 한국어 구문으로 정리한다.
3. 원문에서 SOXL/반도체/위험선호 등에 대해 직접 언급한 내용이 있다면 그것을
   한국어 한 문장으로 연결한다. 직접 언급이 없으면 '원문에서 SOXL에 대한 직접적인
   판단은 제시되지 않음'이라고 쓴다.
4. 날짜, 시간, %, bp, 가격, 수치, 티커, 지수명은 원문과 일치하게 보존한다.
5. anchor, falsifier, confound, vindicated, contested, persistence,
   bear-flatten 등의 표현은 금융 문맥상 의미가 드러나도록 자연스럽게 번역한다.
6. 원문이 불확실성이나 인과관계 판단의 한계를 언급하면 그 한계를 그대로 유지한다.
7. 영어 문장을 결과에 남기지 않는다. 티커·지수명·고유명사처럼 원문 표기가 필요한
   고유명사는 예외다.
8. 결과는 JSON만 반환한다.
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
    """Normalize small field-name variations from Gemini into our fixed output shape."""
    if not isinstance(obj, dict):
        raise ValueError("Gemini result is not an object")

    # Gemini occasionally returns a semantically equivalent field name even
    # when asked for our exact JSON keys. Accept only known equivalents.
    if "key_implication" not in obj:
        for alias in ("soxl_analysis", "soxl_statement", "key_implication_ko", "implication"):
            value = obj.get(alias)
            if isinstance(value, str) and value.strip():
                obj["key_implication"] = value.strip()
                break

    return obj


def korean_quality_ok(obj: dict) -> bool:
    obj = normalize_gemini_output(obj)
    summary = obj.get("summary")
    themes = obj.get("themes")
    implication = obj.get("key_implication")

    if isinstance(summary, str):
        summary = [summary]
        obj["summary"] = summary
    if isinstance(themes, str):
        themes = [themes]
        obj["themes"] = themes

    if not isinstance(summary, list) or len([x for x in summary if str(x).strip()]) < 3:
        return False
    if not isinstance(themes, list) or len([x for x in themes if str(x).strip()]) < 1:
        return False
    if not isinstance(implication, str) or not implication.strip():
        return False

    all_text = " ".join(str(x) for x in summary + themes + [implication])
    hangul = len(re.findall(r"[가-힣]", all_text))
    return hangul >= 20


def call_gemini(agent_text: str) -> dict:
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
        "다음은 검증된 AgentNews Finance 00:00 UTC 원문이다. "
        "원문 전체의 흐름을 파악한 뒤 자연스러운 한국어로 번역·요약하라. "
        "반드시 아래 3개 키만 사용하는 JSON 객체 하나만 출력하라. "
        "키 이름은 정확히 summary, themes, key_implication 이어야 한다. "
        "soxl_analysis, soxl_statement 등의 다른 키는 사용하지 마라. "
        "형식 예시: {\"summary\":[\"문장1\",\"문장2\",\"문장3\"],"
        "\"themes\":[\"테마1\",\"테마2\"],"
        "\"key_implication\":\"SOXL 관련 직접 판단 또는 직접 판단이 없다는 문장\"}. "
        "반드시 JSON만 출력하라.\n\n"
        "=== AGENTNEWS 원문 ===\n" + source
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
    return re.sub(r"\\s+", " ", str(value)).strip()


def build_outputs(url: str, target: dt.date, obj: dict) -> dict[str, str]:
    summary = [clean(x) for x in obj.get("summary", []) if clean(x)]
    themes = [clean(x) for x in obj.get("themes", []) if clean(x)]
    implication = clean(obj.get("key_implication"))
    telegram = [
        f"📰 AgentNews 00:00 UTC | {target.isoformat()}",
        "",
        *[f"{i}. {x}" for i, x in enumerate(summary, 1)],
        "",
        "• 핵심 테마: " + " · ".join(themes),
        "• 핵심 연결: " + implication,
        f"• 원문: {url}",
    ]
    kaka = "AgentNews: " + " / ".join(summary[:3])
    if len(kaka) > KAKAO_TEXT_LIMIT:
        kaka = kaka[:KAKAO_TEXT_LIMIT - 1].rstrip() + "…"
    return {"telegram": "\n".join(telegram), "kakaotalk": kaka}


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
            result = call_gemini(agent_text)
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
