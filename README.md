# SOXL Cloud Automation — Telegram

이 프로젝트는 Windows PC가 꺼져 있어도 매일 SOXL 거시 시나리오를 생성하고
Telegram으로 전송하도록 만든 GitHub Actions용 Python 프로젝트입니다.

## 구성

- `soxl_daily_report.py`
  - AgentNews의 **정확한 00:00 UTC** 페이지 확인
  - SOXL 기술지표
  - 금리/달러/유가/Nasdaq/SOX/VIX
  - Direxion 공식 SOXL 페이지의 상위 구성종목
  - 오늘/다음 미국 거래일의 실적 일정 확인
  - Bull / Base / Bear 시나리오와 전환 트리거
  - (구버전 스크립트, 현재 워크플로는 `soxl_daily_report_json.py` 사용)
- `.github/workflows/soxl_daily_v2.yml`
  - 매일 09:30 KST (= 00:30 UTC) 목표, 자동 발송은 하루 1번
  - 수동 실행(Run workflow)은 횟수 제한 없이 항상 발송

## 1. GitHub 저장소 만들기

GitHub에서 새 private repository를 하나 만들고 이 폴더의 파일을 업로드합니다.

## 2. GitHub Secrets

Repository → Settings → Secrets and variables → Actions → New repository secret에서 다음을 등록합니다.

- `GEMINI_API_KEY`
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

카카오톡 발송은 제거했습니다. 예전에 넣어 둔 `KAKAO_*` Secret은 더 이상 쓰지 않으니 삭제해도 됩니다.

**키/토큰을 소스코드에 넣거나 채팅으로 보내지 마세요.**

## 3. Telegram

기존에 사용 중인 Telegram bot token과 chat id를 GitHub Secrets에 넣습니다.

## 4. 실행

Actions → `SOXL Daily Scenario Report` → Run workflow

정상 실행되면 Telegram으로 전송됩니다.

## 5. 발송 시각을 정확히 맞추기 (외부 스케줄러)

GitHub Actions의 `schedule`은 무료 러너 부하에 따라 **몇 시간씩 늦게** 실행될 수 있습니다
(실제 기록: 09:30 KST 예약 → 14:00~15:40 KST 실행). 코드로는 이 지연을 없앨 수 없으므로,
정시 발송이 필요하면 외부 스케줄러가 워크플로를 직접 호출하게 합니다.

1. GitHub → Settings → Developer settings → Fine-grained personal access tokens → 새 토큰
   - Repository access: 이 저장소만
   - Permissions: **Contents: Read and write** (repository_dispatch 호출에 필요)
2. [cron-job.org](https://cron-job.org) 등에서 작업 생성
   - 시간: 매일 09:30, 시간대 `Asia/Seoul`
   - URL: `https://api.github.com/repos/<OWNER>/<REPO>/dispatches`
   - Method: `POST`
   - Headers:
     - `Authorization: Bearer <위 토큰>`
     - `Accept: application/vnd.github+json`
     - `Content-Type: application/json`
   - Body: `{"event_type": "soxl-daily"}`

외부 호출과 GitHub 예비 schedule 중 **먼저 성공한 1건만 발송**되고,
나머지 자동 실행은 발송 없이 바로 종료됩니다. 수동 실행은 이 계산에 포함되지 않습니다.

## 6. 중요한 동작 규칙

- AgentNews에서 오늘 날짜의 `00:00 UTC` 페이지를 정확히 찾습니다.
- 없으면 다른 시간대 업데이트로 대체하지 않습니다.
- 미국 휴장일을 고려하여 '다음 거래일'을 계산합니다.
- 실적은 상위 SOXL 구성종목부터 확인합니다.
- 회사의 공식 IR이 최종 확인원이며, Yahoo Finance 캘린더 값은 보조 데이터입니다.
- '실적 beat = 무조건 상승'으로 판단하지 않습니다.
- 결과/가이던스가 시장 기대를 얼마나 넘어섰는지를 함께 봅니다.
- 확률은 정보용 규칙 기반 추정치입니다.

## 7. 메시지 구성과 데이터 출처 (`soxl_daily_report_json.py`)

- 텔레그램: 경제 전문가가 일반인에게 설명하듯 쓴 문단형 브리핑
  (무슨 일이 있었나 → 왜 중요한가 → 경제 환경 → SOXL 시나리오 → 체크포인트).
- 거시환경 데이터: FRED(연준 H.15 국채금리·연방기금금리, BLS CPI·PPI, Census 소매판매)와
  연준 FOMC 일정 페이지에서 찾은 최신 성명 원문. API 키가 필요 없습니다.
- 텔레그램 발송이 실패하면 실행이 실패로 끝나고, 이후 예비 자동 실행이 다시 시도합니다.

## 주의

SOXL은 일일 3배 레버리지 ETF이므로 이 프로그램의 결과는 정보 정리/시나리오 분석용입니다.
자동 주문 기능은 포함하지 않습니다.

## v4 적응형 시나리오 엔진
- 당일 SOXL 추세, 모멘텀, VIX, DXY, 금리, SOX 상대강도를 다시 계산합니다.
- 변수별 방향(상방/하방/중립)과 중요도(1~5)를 매일 재평가합니다.
- 강세/기준/약세 시나리오의 설명과 전환·무효화 조건을 당일 수치에 맞춰 재생성합니다.
- 확률은 규칙 기반 참고치이며 예측이나 매매 신호가 아닙니다.
