# SOXL → KakaoTalk "나와의 채팅" 연결

이 폴더는 **카카오톡 개인 나와의 채팅방**으로 SOXL 알림을 보내는 별도 송신기입니다.

## 1. 카카오디벨로퍼스 앱 설정

카카오디벨로퍼스에서 새 앱을 만들거나 기존 앱을 사용합니다.

필수 설정:

1. **카카오 로그인 사용 설정 ON**
2. **REST API 키 확인**
3. **Redirect URI 등록**
   - `http://localhost:4000/redirect`
4. **카카오 로그인 > 동의항목**
   - `talk_message` 사용 설정
5. Client Secret을 사용한다면 그 값도 준비합니다.

## 2. Windows PowerShell

이 폴더에서:

```powershell
python -m pip install -r requirements.txt
```

그 다음 현재 PowerShell 세션에 키를 넣습니다.

```powershell
$env:KAKAO_REST_API_KEY="여기에_REST_API_키"
$env:KAKAO_CLIENT_SECRET="여기에_CLIENT_SECRET"
```

Client Secret을 사용하지 않는 앱이라면 두 번째 줄은 생략할 수 있습니다.

## 3. 최초 1회 카카오 인증

```powershell
python kakao_sender.py auth
```

브라우저에서 카카오 로그인 → 동의합니다.

성공하면 같은 폴더에:

```text
kakao_token.json
```

이 생성됩니다.

이 파일에는 인증 토큰이 있으므로 **공유하거나 GitHub에 올리면 안 됩니다.**

## 4. 테스트

```powershell
python kakao_sender.py test
```

카카오톡의 **나와의 채팅**에 테스트 메시지가 도착하면 성공입니다.

## 5. SOXL 분석 파일 보내기

예:

```powershell
python kakao_sender.py send-file .\soxl_report.txt --title "SOXL Daily Report"
```

웹페이지 링크도 같이 보낼 수 있습니다.

```powershell
python kakao_sender.py send-file .\soxl_report.txt --title "SOXL Daily Report" --url "https://example.com/soxl"
```

## 6. 직접 텍스트 보내기

```powershell
python kakao_sender.py send --title "SOXL 알림" --text "오늘 SOXL 핵심 변수는 10년물 금리와 반도체 상대강도입니다."
```

## 7. 현재 Telegram 자동화와의 관계

Telegram 자동화는 그대로 유지합니다.

구조:

```text
SOXL 분석
   ├─ Telegram 자동화 → Telegram
   │
   └─ 로컬 Kakao Sender → 카카오톡 나와의 채팅
```

중요:
현재 ChatGPT의 자동화가 사용자의 Windows PC에서 실행 중인 Python 파일을 직접 호출하는 구조는 아닙니다.
따라서 **카카오 발송기 자체는 먼저 독립적으로 연결/테스트**하고,
그 다음 기존 SOXL 분석 프로그램이 생성하는 결과 파일과 연결하는 것이 안전합니다.

권장 최종 연결:

```text
SOXL 분석 프로그램
       ↓
soxl_report.txt
       ↓
kakao_sender.py
       ↓
카카오톡 나와의 채팅
```

## 8. 보안

절대로 다음을 공개하지 마세요.

- REST API Key
- Client Secret
- `kakao_token.json`

특히 `kakao_token.json`은 GitHub에 업로드하지 않습니다.
