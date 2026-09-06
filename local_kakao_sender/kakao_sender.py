#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SOXL KakaoTalk 'My Chatroom' sender.

First-time setup:
    1) Set KAKAO_REST_API_KEY and (if enabled) KAKAO_CLIENT_SECRET.
    2) Register http://localhost:4000/redirect as Kakao Login Redirect URI.
    3) Enable Kakao Login and the talk_message consent item.
    4) Run: python kakao_sender.py auth
    5) Run: python kakao_sender.py test

Normal use:
    python kakao_sender.py send --text "SOXL report..."
    python kakao_sender.py send-file soxl_report.txt --title "SOXL Daily Report" --url "https://example.com/report"

The access/refresh tokens are stored locally in kakao_token.json.
Do NOT commit that file to Git or upload it anywhere.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse, parse_qs

import requests

BASE_DIR = Path(__file__).resolve().parent
TOKEN_FILE = BASE_DIR / "kakao_token.json"

REDIRECT_URI = "http://localhost:4000/redirect"
AUTHORIZE_URL = "https://kauth.kakao.com/oauth/authorize"
TOKEN_URL = "https://kauth.kakao.com/oauth/token"
SEND_URL = "https://kapi.kakao.com/v2/api/talk/memo/default/send"

MAX_TEXT = 2000


def get_config() -> tuple[str, str | None]:
    client_id = os.getenv("KAKAO_REST_API_KEY", "").strip()
    client_secret = os.getenv("KAKAO_CLIENT_SECRET", "").strip() or None

    if not client_id:
        print("ERROR: KAKAO_REST_API_KEY is not set.")
        print("PowerShell example:")
        print('  $env:KAKAO_REST_API_KEY="YOUR_REST_API_KEY"')
        print('  $env:KAKAO_CLIENT_SECRET="YOUR_CLIENT_SECRET"')
        raise SystemExit(2)

    return client_id, client_secret


def save_token(data: dict[str, Any]) -> None:
    # Add local acquisition time for easier diagnostics.
    data = dict(data)
    data["_saved_at"] = int(time.time())
    TOKEN_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def load_token() -> dict[str, Any] | None:
    if not TOKEN_FILE.exists():
        return None
    try:
        return json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(f"Cannot read {TOKEN_FILE}: {exc}") from exc


def refresh_access_token(token: dict[str, Any]) -> dict[str, Any]:
    client_id, client_secret = get_config()
    refresh_token = token.get("refresh_token")
    if not refresh_token:
        raise RuntimeError("No refresh_token found. Run `python kakao_sender.py auth` again.")

    data = {
        "grant_type": "refresh_token",
        "client_id": client_id,
        "refresh_token": refresh_token,
    }
    if client_secret:
        data["client_secret"] = client_secret

    r = requests.post(TOKEN_URL, data=data, timeout=20)
    if not r.ok:
        raise RuntimeError(f"Kakao token refresh failed: HTTP {r.status_code}: {r.text}")

    new_data = r.json()
    merged = dict(token)
    merged.update(new_data)
    save_token(merged)
    return merged


def ensure_access_token() -> str:
    token = load_token()
    if not token or not token.get("access_token"):
        raise RuntimeError("No Kakao token. Run `python kakao_sender.py auth` first.")

    # Refresh proactively if the access token is close to expiry.
    saved_at = int(token.get("_saved_at", 0))
    expires_in = int(token.get("expires_in", 0))
    if expires_in and time.time() >= saved_at + expires_in - 60:
        token = refresh_access_token(token)

    return token["access_token"]


class CallbackHandler(BaseHTTPRequestHandler):
    result: dict[str, str] = {}

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/redirect":
            self.send_response(404)
            self.end_headers()
            return

        q = parse_qs(parsed.query)
        if "code" in q:
            CallbackHandler.result["code"] = q["code"][0]
            body = "Kakao authorization succeeded. You can close this browser window."
            status = 200
        else:
            CallbackHandler.result["error"] = q.get("error_description", ["Unknown error"])[0]
            body = f"Kakao authorization failed: {CallbackHandler.result['error']}"
            status = 400

        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(f"<html><body><h3>{body}</h3></body></html>".encode("utf-8"))

    def log_message(self, format: str, *args: Any) -> None:
        return


def authenticate() -> None:
    client_id, _ = get_config()
    state = secrets.token_urlsafe(24)
    CallbackHandler.result = {}

    server = HTTPServer(("127.0.0.1", 4000), CallbackHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    params = {
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": "talk_message",
        "state": state,
    }
    url = AUTHORIZE_URL + "?" + urlencode(params)

    print("\n카카오 로그인 창을 엽니다.")
    print("브라우저가 열리지 않으면 아래 주소를 직접 열어주세요:\n")
    print(url)
    webbrowser.open(url)

    deadline = time.time() + 180
    while time.time() < deadline and not CallbackHandler.result:
        time.sleep(0.2)

    server.shutdown()
    server.server_close()

    if "error" in CallbackHandler.result:
        raise RuntimeError(CallbackHandler.result["error"])
    code = CallbackHandler.result.get("code")
    if not code:
        raise RuntimeError("Authorization timed out.")

    data = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "code": code,
    }
    client_secret = os.getenv("KAKAO_CLIENT_SECRET", "").strip()
    if client_secret:
        data["client_secret"] = client_secret

    r = requests.post(TOKEN_URL, data=data, timeout=20)
    if not r.ok:
        raise RuntimeError(f"Kakao token request failed: HTTP {r.status_code}: {r.text}")

    token = r.json()
    save_token(token)
    print(f"\n인증 성공. 토큰을 {TOKEN_FILE.name}에 저장했습니다.")


def build_template(text: str, title: str, url: str | None) -> dict[str, Any]:
    text = text.strip()
    if not text:
        raise ValueError("Message text is empty.")

    # Kakao Text template is compact and robust for automated reports.
    obj: dict[str, Any] = {
        "object_type": "text",
        "text": text[:MAX_TEXT],
        "link": {
            "web_url": url or "https://developers.kakao.com/",
            "mobile_web_url": url or "https://developers.kakao.com/",
        },
    }

    # Text template does not need a separate title field.
    # Put the title at the top of the text for predictable rendering.
    if title.strip():
        obj["text"] = f"{title.strip()}\n\n{obj['text']}"[:MAX_TEXT]

    return obj


def send_message(text: str, title: str = "", url: str | None = None) -> dict[str, Any]:
    access_token = ensure_access_token()
    payload = {
        "template_object": json.dumps(
            build_template(text, title, url),
            ensure_ascii=False,
        )
    }

    r = requests.post(
        SEND_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        data=payload,
        timeout=20,
    )

    if r.status_code == 401:
        token = load_token()
        if token:
            token = refresh_access_token(token)
            payload_token = token["access_token"]
            r = requests.post(
                SEND_URL,
                headers={"Authorization": f"Bearer {payload_token}"},
                data=payload,
                timeout=20,
            )

    if not r.ok:
        raise RuntimeError(f"Kakao message send failed: HTTP {r.status_code}: {r.text}")

    return r.json()


def send_file(path: str, title: str, url: str | None) -> None:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(p)
    text = p.read_text(encoding="utf-8")
    result = send_message(text, title=title, url=url)
    print("Kakao message sent:", result)


def main() -> None:
    parser = argparse.ArgumentParser(description="SOXL KakaoTalk My Chatroom sender")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("auth", help="Run Kakao OAuth and save tokens locally")
    sub.add_parser("test", help="Send a small test message")

    p_send = sub.add_parser("send", help="Send text")
    p_send.add_argument("--text", required=True)
    p_send.add_argument("--title", default="SOXL 알림")
    p_send.add_argument("--url", default=None)

    p_file = sub.add_parser("send-file", help="Send UTF-8 text file")
    p_file.add_argument("path")
    p_file.add_argument("--title", default="SOXL Daily Report")
    p_file.add_argument("--url", default=None)

    args = parser.parse_args()

    try:
        if args.command == "auth":
            authenticate()
        elif args.command == "test":
            print(send_message(
                "카카오톡 나에게 보내기 테스트가 정상적으로 연결되었습니다.",
                title="SOXL Kakao 연결 테스트",
            ))
        elif args.command == "send":
            print(send_message(args.text, title=args.title, url=args.url))
        elif args.command == "send-file":
            send_file(args.path, args.title, args.url)
    except Exception as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
