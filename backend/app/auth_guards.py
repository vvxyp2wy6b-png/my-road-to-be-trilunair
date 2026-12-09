"""
حُرّاس مصادقة مشتركة (بلا حالة، بلا كتابة):
- is_direct_loopback_request: الطلب من نفس الجهاز مباشرة، بلا وكيل/نفق عكسي (cloudflared/nginx يُظهر المصدر 127.0.0.1).
- admin_session_claims: مطالبات جلسة المسؤول من الكوكي أو Bearer، أو None.
"""

from __future__ import annotations

from typing import Any

from fastapi import Request

from app.security import ADMIN_SESSION_COOKIE, HOST_ONLY_PRODUCTION_SESSION_COOKIE, verify_session_token

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
PROXY_HEADERS = ("x-forwarded-for", "x-real-ip", "cf-connecting-ip", "forwarded", "x-forwarded-host")


def is_direct_loopback_request(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    if host not in LOOPBACK_HOSTS:
        return False
    return not any(request.headers.get(h) for h in PROXY_HEADERS)


def admin_session_claims(request: Request) -> dict[str, Any] | None:
    auth_header = request.headers.get("authorization", "").strip()
    bearer = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else None
    cookie = request.cookies.get(HOST_ONLY_PRODUCTION_SESSION_COOKIE) or request.cookies.get(ADMIN_SESSION_COOKIE)
    return verify_session_token(bearer or cookie)
