# SOXL Cloud Automation — Telegram + KakaoTalk

이 프로젝트는 Windows PC가 꺼져 있어도 매일 SOXL 거시 시나리오를 생성하고
Telegram + KakaoTalk '나에게 보내기'로 전송하도록 만든 GitHub Actions용 Python 프로젝트입니다.

## 구성

- `soxl_daily_report.py`
  - AgentNews의 **정확한 00:00 UTC** 페이지 확인
  - SOXL 기술지표
  - 금리/달러/유가/Nasdaq/SOX/VIX
  - Direxion 공식 SOXL 페이지의 상위 구성종목
  - 오늘/다음 미국 거래일의 실적 일정 확인
  - Bull / Base / Bear 시나리오와 전환 트리거
  - Telegram + Kakao 전송
- `.github/workflows/soxl_daily.yml`
  - 매일 01:00 UTC (= 한국시간 10:00) 실행
  - 수동 실행도 가능

## 1. GitHub 저장소 만들기

GitHub에서 새 private repository를 하나 만들고 이 폴더의 파일을 업로드합니다.

## 2. GitHub Secrets

Repository → Settings → Secrets and variables → Actions → New repository secret에서 다음 5개를 등록합니다.

- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`
- `KAKAO_REST_API_KEY`
- `KAKAO_CLIENT_SECRET` (앱에서 사용한다면, 아니면 빈 값)
- `KAKAO_REFRESH_TOKEN`

**키/토큰을 소스코드에 넣거나 채팅으로 보내지 마세요.**

## 3. Kakao 최초 인증

현재 로컬 Kakao sender에서 이미 OAuth 인증을 했다면 `kakao_token.json`의
refresh token을 GitHub Secret `KAKAO_REFRESH_TOKEN`에 등록합니다.

아직 인증하지 않았다면 기존 `kakao_sender.py`를 PC에서 한 번 실행해 인증합니다.

1. Kakao Developers에서 Kakao Login 활성화
2. Redirect URI: `http://localhost:4000/redirect`
3. `talk_message` 동의항목 설정
4. 기존 sender:
   `python kakao_sender.py auth`
5. 생성된 `kakao_token.json`에서 `refresh_token` 값을 GitHub Secret에 넣습니다.

refresh token은 비밀번호처럼 취급하세요.

## 4. Telegram

기존에 사용 중인 Telegram bot token과 chat id를 GitHub Secrets에 넣습니다.

## 5. 실행

Actions → `SOXL Daily Scenario Report` → Run workflow

정상 실행되면 Telegram과 Kakao '나와의 채팅'으로 전송됩니다.

## 6. 중요한 동작 규칙

- AgentNews에서 오늘 날짜의 `00:00 UTC` 페이지를 정확히 찾습니다.
- 없으면 다른 시간대 업데이트로 대체하지 않습니다.
- 미국 휴장일을 고려하여 '다음 거래일'을 계산합니다.
- 실적은 상위 SOXL 구성종목부터 확인합니다.
- 회사의 공식 IR이 최종 확인원이며, Yahoo Finance 캘린더 값은 보조 데이터입니다.
- '실적 beat = 무조건 상승'으로 판단하지 않습니다.
- 결과/가이던스가 시장 기대를 얼마나 넘어섰는지를 함께 봅니다.
- 확률은 정보용 규칙 기반 추정치입니다.

## 주의

SOXL은 일일 3배 레버리지 ETF이므로 이 프로그램의 결과는 정보 정리/시나리오 분석용입니다.
자동 주문 기능은 포함하지 않습니다.

## v4 적응형 시나리오 엔진
- 당일 SOXL 추세, 모멘텀, VIX, DXY, 금리, SOX 상대강도를 다시 계산합니다.
- 변수별 방향(상방/하방/중립)과 중요도(1~5)를 매일 재평가합니다.
- 강세/기준/약세 시나리오의 설명과 전환·무효화 조건을 당일 수치에 맞춰 재생성합니다.
- 확률은 규칙 기반 참고치이며 예측이나 매매 신호가 아닙니다.
