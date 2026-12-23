"""에이전트 자체 JWT 발급·검증 및 학번 단방향 HMAC 해시 유틸.

- 쿠키(Set-Cookie) 대신 Authorization / X-Agent-Auth Bearer 헤더만 사용한다(iOS WKWebView iframe ITP 대응).
- 원문 학번은 DB나 로그에 저장하지 않고 HMAC-SHA256(pepper, student_id) 해시만 파생한다.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

import jwt
from fastapi import Header, HTTPException

from app.core.config import settings

JWT_ISSUER = "inu-agent-core"
JWT_ALGORITHM = "HS256"


def _strip_bearer(raw: str) -> str:
    s = (raw or "").strip()
    if s.lower().startswith("bearer "):
        return s[7:].strip()
    return s


def issue_agent_jwt(user_id: str, expire_minutes: Optional[int] = None) -> Tuple[str, int]:
    secret = (settings.AGENT_JWT_SECRET or "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="AGENT_JWT_SECRET이 설정되지 않았습니다.")
    ttl_minutes = max(1, int(expire_minutes if expire_minutes is not None else settings.AGENT_JWT_EXPIRE_MINUTES))
    now = datetime.now(timezone.utc)
    exp = now + timedelta(minutes=ttl_minutes)
    payload = {
        "sub": user_id,
        "iss": JWT_ISSUER,
        "typ": "access",
        "iat": int(now.timestamp()),
        "exp": int(exp.timestamp()),
    }
    token = jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)
    return token, ttl_minutes * 60


def hash_refresh_token(raw_token: str) -> str:
    return hashlib.sha256((raw_token or "").encode("utf-8")).hexdigest()


def generate_refresh_token() -> Tuple[str, str]:
    """(원문 Refresh Token, SHA-256 hex 해시) 쌍을 생성한다. DB에는 해시만 저장한다."""
    raw = secrets.token_urlsafe(48)
    return raw, hash_refresh_token(raw)


def verify_agent_jwt(raw_token: str) -> Optional[str]:
    secret = (settings.AGENT_JWT_SECRET or "").strip()
    token = _strip_bearer(raw_token)
    if not secret or not token:
        return None
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=[JWT_ALGORITHM],
            issuer=JWT_ISSUER,
            options={"require": ["sub", "exp", "iss"]},
        )
    except jwt.PyJWTError:
        return None
    if payload.get("typ") != "access":
        return None
    sub = payload.get("sub")
    if isinstance(sub, str) and sub.strip():
        return sub.strip()
    return None


def compute_identity_hash(student_id: str) -> Optional[str]:
    """학번을 서버 전용 pepper로 단방향 HMAC-SHA256 해싱한다. 원문은 반환·저장하지 않는다."""
    pepper = (settings.AGENT_IDENTITY_PEPPER or "").strip()
    normalized = (student_id or "").strip()
    if not pepper or not normalized:
        return None
    return hmac.new(pepper.encode("utf-8"), normalized.encode("utf-8"), hashlib.sha256).hexdigest()


def parse_admission_year(student_id: str) -> Optional[int]:
    """학번 앞 4자리가 유효한 연도(1990~2100)면 정수로 돌려준다."""
    s = (student_id or "").strip()
    if len(s) >= 4 and s[:4].isdigit():
        year = int(s[:4])
        if 1990 <= year <= 2100:
            return year
    return None


async def get_current_agent_user_id(
    x_agent_auth: str = Header(default="", alias="X-Agent-Auth"),
    authorization: str = Header(default="", alias="Authorization"),
) -> str:
    """필수 인증 의존성: X-Agent-Auth 우선, 없으면 Authorization Bearer에서 에이전트 JWT를 검증."""
    user_id = verify_agent_jwt(x_agent_auth) or verify_agent_jwt(authorization)
    if not user_id:
        raise HTTPException(status_code=401, detail="에이전트 로그인이 필요합니다.")
    return user_id


async def get_optional_agent_user_id(
    x_agent_auth: str = Header(default="", alias="X-Agent-Auth"),
    authorization: str = Header(default="", alias="Authorization"),
) -> Optional[str]:
    """선택 인증 의존성: 실패해도 401을 내지 않고 None을 반환(기존 INTIP 토큰 호환)."""
    return verify_agent_jwt(x_agent_auth) or verify_agent_jwt(authorization)
