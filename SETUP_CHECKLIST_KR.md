# 실제 설치 순서

## A. 지금 당장 할 것

1. GitHub private repository 생성
2. 이 ZIP을 압축 해제
3. 파일 전체를 repository에 업로드
4. GitHub Secrets 5개 입력
5. Actions에서 수동 실행
6. Telegram 도착 확인
7. Kakao '나와의 채팅' 도착 확인

## B. Kakao Secret

기존 로컬 sender가 이미 인증되어 있다면:

- `kakao_token.json`
- 그 안의 `refresh_token`

만 GitHub Secret `KAKAO_REFRESH_TOKEN`에 넣습니다.

**access_token을 넣지 않습니다.**
매 실행 시 refresh token으로 access token을 새로 받아 사용합니다.

## C. 시간

GitHub Actions의 cron은 UTC입니다.

`32 0 * * *` = 00:32 UTC = 한국시간 09:32 (예비 실행 10:07, 10:42 포함, 자동 발송은 하루 1번).

GitHub Actions schedule은 몇 시간씩 지연될 수 있습니다. 정시 발송은 README의
'외부 스케줄러' 설정(repository_dispatch)을 사용하세요.

## D. 실패 시

Telegram 또는 Kakao 중 하나라도 실패하면 Actions가 실패 상태가 됩니다.
GitHub Actions의 실행 로그에서 어느 단계가 실패했는지 확인할 수 있습니다.

## E. 향후 개선

현재 버전은 자동화 골격 + 핵심 데이터 수집을 먼저 안정화한 버전입니다.

다음 단계에서 기존 SOXL state-machine / indicator 엔진을 이 프로젝트의 `analysis/` 모듈로 붙이면,
현재 사용하던 LRS / Elder / ATR / PVT 기반 신호까지 같은 일일 보고서에 통합할 수 있습니다.
