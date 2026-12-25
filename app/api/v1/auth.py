"""외부 토큰(INTIP / UNIDORM) 검증 후 에이전트 자체 유저 조회·자동 생성 및 JWT 발급.

POST /api/v1/auth/exchange
- 쿠키(Set-Cookie)를 사용하지 않고 Bearer JWT를 JSON으로 반환한다.
- 원문 학번은 DB·로그에 남기지 않고 HMAC 해시와 입학년도(앞 4자리)만 파생한다.
"""
from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from typing import Any, Dict, Literal, Optional, Tuple

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.integrations import _member_payload
from app.core.auth_token import first_token
from app.core.config import settings
from app.core.jwt_auth import (
    compute_identity_hash,
    generate_refresh_token,
    hash_refresh_token,
    issue_agent_jwt,
    parse_admission_year,
)
from app.core.logging import logger
from app.core.portal_auth import login_rate_limiter, verify_portal_credentials
from app.core.redis_client import redis_manager
from app.db.base import get_db_session
from app.db.models import (
    AgentDeliveryChannel,
    AgentDeviceToken,
    AgentProfile,
    AgentRefreshToken,
    AgentUser,
    AgentUserIdentity,
    utcnow,
)

router = APIRouter()

VERIFY_TIMEOUT_SECONDS = 5.0


class AuthExchangeRequest(BaseModel):
    provider: Literal["INTIP", "UNIDORM"] = "INTIP"
    token: Optional[str] = Field(default=None, description="외부 클라이언트 액세스 토큰 (헤더 대신 본문 전달 가능)")

    model_config = {"populate_by_name": True, "extra": "ignore"}


class VerifiedExternalMember(BaseModel):
    provider: str
    external_subject: str
    identity_hash: Optional[str] = None
    department: Optional[str] = None
    admission_year: Optional[int] = None


async def verify_external_token(provider: str, token: str) -> VerifiedExternalMember:
    """외부 클라이언트 토큰을 해당 서버로 검증해 최소 식별 정보만 추출한다."""
    if not token:
        raise HTTPException(status_code=401, detail="연동 토큰이 필요합니다.")
    if provider == "UNIDORM":
        raise HTTPException(status_code=501, detail="UNIDORM 토큰 교환은 아직 지원하지 않습니다.")

    url = f"{settings.INU_PORTAL_SERVER_URL.rstrip('/')}/api/members"
    headers = {"Auth": token, "Authorization": f"Bearer {token}", "Accept": "application/json"}
    if settings.INU_INTERNAL_S2S_SECRET:
        headers["X-Internal-Secret"] = settings.INU_INTERNAL_S2S_SECRET
    try:
        async with httpx.AsyncClient(timeout=VERIFY_TIMEOUT_SECONDS) as client:
            res = await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        logger.warning(f"[AUTH] INTIP member verify failed: {type(exc).__name__}")
        raise HTTPException(status_code=502, detail="인팁 서버에 연결할 수 없습니다.")

    if res.status_code in (401, 403):
        raise HTTPException(status_code=401, detail="인팁 로그인 토큰이 유효하지 않거나 만료되었습니다.")
    if res.status_code >= 400:
        logger.warning(f"[AUTH] INTIP member verify status={res.status_code}")
        raise HTTPException(status_code=502, detail="인팁 계정 확인에 실패했습니다.")
    try:
        body: Any = res.json()
    except ValueError:
        raise HTTPException(status_code=502, detail="인팁 응답을 해석할 수 없습니다.")

    # 일부 응답은 HTTP 200 본문에 {"data": 401}을 내려준다
    if isinstance(body, dict) and body.get("data") in (401, 403):
        raise HTTPException(status_code=401, detail="인팁 로그인 토큰이 유효하지 않거나 만료되었습니다.")

    member = _member_payload(body)
    if member is None:
        raise HTTPException(status_code=502, detail="인팁 회원 정보 형식이 올바르지 않습니다.")

    raw_id = member.get("id")
    raw_student_id = str(member.get("studentId") or "").strip()
    external_subject = str(raw_id).strip() if raw_id is not None else ""
    if not external_subject:
        raise HTTPException(status_code=502, detail="인팁 회원 식별자를 찾을 수 없습니다.")

    dept_raw = member.get("department")
    department = dept_raw.strip()[:80] if isinstance(dept_raw, str) and dept_raw.strip() else None

    return VerifiedExternalMember(
        provider=provider,
        external_subject=external_subject,
        identity_hash=compute_identity_hash(raw_student_id),
        department=department,
        admission_year=parse_admission_year(raw_student_id),
    )


async def _find_or_create_user(
    session: AsyncSession, verified: VerifiedExternalMember
) -> Tuple[AgentUser, AgentProfile, bool]:
    # 1) (provider, external_subject)로 기존 연결 조회
    res = await session.execute(
        select(AgentUserIdentity).where(
            AgentUserIdentity.provider == verified.provider,
            AgentUserIdentity.external_subject == verified.external_subject,
        )
    )
    identity = res.scalar_one_or_none()
    user: Optional[AgentUser] = None
    is_new = False

    if identity is not None:
        user_res = await session.execute(select(AgentUser).where(AgentUser.id == identity.user_id))
        user = user_res.scalar_one_or_none()

    # 2) 없으면 단방향 학번 HMAC 해시로 기존 에이전트 유저 통합
    if user is None and verified.identity_hash:
        hash_res = await session.execute(
            select(AgentUser).where(AgentUser.identity_hash == verified.identity_hash)
        )
        user = hash_res.scalar_one_or_none()
        if user is not None:
            session.add(
                AgentUserIdentity(
                    user_id=user.id,
                    provider=verified.provider,
                    external_subject=verified.external_subject,
                )
            )

    # 3) 둘 다 없으면 신규 에이전트 유저 자동 생성(JIT)
    if user is None:
        user = AgentUser(identity_hash=verified.identity_hash, status="ACTIVE")
        session.add(user)
        await session.flush()
        session.add(
            AgentUserIdentity(
                user_id=user.id,
                provider=verified.provider,
                external_subject=verified.external_subject,
            )
        )
        is_new = True

    # 프로필 조회 또는 생성 (+ 빈 값일 때만 학과/입학년도 동기화)
    prof_res = await session.execute(select(AgentProfile).where(AgentProfile.user_id == user.id))
    profile = prof_res.scalar_one_or_none()
    if profile is None:
        profile = AgentProfile(
            user_id=user.id,
            department=verified.department,
            admission_year=verified.admission_year,
            interest_tags=[],
            muted_topics=[],
        )
        session.add(profile)
    else:
        if verified.department and not profile.department:
            profile.department = verified.department
        if verified.admission_year and not profile.admission_year:
            profile.admission_year = verified.admission_year

    # 단독 앱(inu-agent-app) 직접 FCM 푸시(AGENT_APP_PUSH)만 사용한다.
    # INTIP·유니돔 앱 푸시 채널은 자동 등록하지 않는다.

    await session.commit()
    await session.refresh(profile)
    return user, profile, is_new


@router.post("/auth/exchange", summary="외부 토큰 검증 후 에이전트 자체 JWT 발급")
async def exchange_auth_token(
    body: AuthExchangeRequest,
    authorization: str = Header(default="", alias="Authorization"),
    auth: str = Header(default="", alias="Auth"),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    if not (settings.AGENT_JWT_SECRET or "").strip():
        raise HTTPException(status_code=503, detail="AGENT_JWT_SECRET이 설정되지 않았습니다.")

    external_token = (body.token or "").strip() or first_token(auth, authorization)
    verified = await verify_external_token(body.provider, external_token)
    user, profile, is_new = await _find_or_create_user(session, verified)
    access_token, expires_in = issue_agent_jwt(user.id)

    logger.info(f"[AUTH] token exchanged user={user.id} provider={verified.provider} is_new={is_new}")
    return {
        "accessToken": access_token,
        "tokenType": "Bearer",
        "expiresIn": expires_in,
        "userId": user.id,
        "isNewUser": is_new,
        "profile": profile.to_public_dict(),
    }


class PortalLoginRequest(BaseModel):
    studentId: str = Field(..., min_length=4, max_length=32)
    password: str = Field(..., min_length=1, max_length=128)
    deviceId: str = Field(..., min_length=4, max_length=64)
    department: Optional[str] = Field(default=None, max_length=80)

    model_config = {"extra": "ignore"}


class RefreshRequest(BaseModel):
    refreshToken: str = Field(..., min_length=16, max_length=256)
    deviceId: str = Field(..., min_length=4, max_length=64)
    requestId: Optional[str] = Field(default=None, max_length=64)

    model_config = {"extra": "ignore"}


def _normalize_request_id(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    cleaned = raw.strip()
    return cleaned if len(cleaned) >= 8 else None


def _refresh_idem_key(token_hash: str, device_id: str, request_id: str) -> str:
    dev_h = hashlib.sha256(device_id.encode("utf-8")).hexdigest()[:32]
    req_h = hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:32]
    return f"auth:refresh:idem:{token_hash}:{dev_h}:{req_h}"


async def _load_refresh_idempotency(key: str) -> Optional[Dict[str, Any]]:
    client = await redis_manager.get_client()
    if client is None:
        return None
    try:
        raw = await client.get(key)
        if not raw:
            return None
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception as exc:
        logger.warning(f"[AUTH] refresh idempotency load failed: {type(exc).__name__}")
        return None


async def _save_refresh_idempotency(key: str, payload: Dict[str, Any], ttl_seconds: int) -> None:
    if ttl_seconds <= 0:
        return
    client = await redis_manager.get_client()
    if client is None:
        return
    try:
        await client.set(key, json.dumps(payload), ex=ttl_seconds)
    except Exception as exc:
        logger.warning(f"[AUTH] refresh idempotency save failed: {type(exc).__name__}")


class LogoutRequest(BaseModel):
    refreshToken: Optional[str] = Field(default=None, max_length=256)
    deviceId: Optional[str] = Field(default=None, max_length=64)

    model_config = {"extra": "ignore"}


@router.post("/auth/portal-login", summary="단독 앱용 인천대 포털 직접 로그인 (Access + Refresh 발급)")
async def portal_login(
    body: PortalLoginRequest,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    if not (settings.AGENT_JWT_SECRET or "").strip():
        raise HTTPException(status_code=503, detail="AGENT_JWT_SECRET이 설정되지 않았습니다.")
    if not (settings.AGENT_IDENTITY_PEPPER or "").strip():
        raise HTTPException(status_code=503, detail="AGENT_IDENTITY_PEPPER가 설정되지 않았습니다.")

    forwarded_for = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    client_ip = forwarded_for or (request.client.host if request.client else "unknown")
    identity_hash = compute_identity_hash(body.studentId)
    rate_keys = (f"ip:{client_ip}", f"id:{identity_hash}" if identity_hash else "")
    login_rate_limiter.check_allowed(*rate_keys)

    if not verify_portal_credentials(body.studentId, body.password):
        login_rate_limiter.record_failure(*rate_keys)
        raise HTTPException(status_code=401, detail="학번 또는 비밀번호를 다시 확인해 주세요.")

    login_rate_limiter.reset(*rate_keys)

    # 원문 학번·비밀번호는 바로 폐기하고 해시·입학년도 4자리만 사용
    if not identity_hash:
        raise HTTPException(status_code=503, detail="AGENT_IDENTITY_PEPPER가 설정되지 않았습니다.")

    verified = VerifiedExternalMember(
        provider="PORTAL",
        external_subject=identity_hash,
        identity_hash=identity_hash,
        department=body.department.strip()[:80] if body.department and body.department.strip() else None,
        admission_year=parse_admission_year(body.studentId),
    )
    user, profile, is_new = await _find_or_create_user(session, verified)

    access_token, expires_in = issue_agent_jwt(user.id, expire_minutes=settings.AGENT_ACCESS_JWT_EXPIRE_MINUTES)
    raw_refresh, refresh_hash = generate_refresh_token()
    session.add(
        AgentRefreshToken(
            user_id=user.id,
            device_id=body.deviceId.strip(),
            token_hash=refresh_hash,
            expires_at=utcnow() + timedelta(days=max(1, int(settings.AGENT_REFRESH_TOKEN_EXPIRE_DAYS))),
        )
    )
    await session.commit()

    logger.info(f"[AUTH] portal login user={user.id} is_new={is_new}")
    return {
        "accessToken": access_token,
        "refreshToken": raw_refresh,
        "tokenType": "Bearer",
        "expiresIn": expires_in,
        "userId": user.id,
        "isNewUser": is_new,
        "profile": profile.to_public_dict(),
    }


@router.post("/auth/refresh", summary="Refresh Token 회전 (재사용 탐지 시 전체 세션 폐기)")
async def refresh_auth_token(
    body: RefreshRequest,
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    if not (settings.AGENT_JWT_SECRET or "").strip():
        raise HTTPException(status_code=503, detail="AGENT_JWT_SECRET이 설정되지 않았습니다.")

    token_hash = hash_refresh_token(body.refreshToken.strip())
    normalized_device_id = body.deviceId.strip()
    normalized_request_id = _normalize_request_id(body.requestId)
    ttl_seconds = max(0, int(settings.AGENT_REFRESH_IDEMPOTENCY_TTL_SECONDS))
    max_retries = max(0, int(settings.AGENT_REFRESH_IDEMPOTENCY_MAX_RETRIES))
    idem_key = (
        _refresh_idem_key(token_hash, normalized_device_id, normalized_request_id)
        if normalized_request_id is not None and ttl_seconds > 0
        else None
    )

    rec = (
        await session.execute(select(AgentRefreshToken).where(AgentRefreshToken.token_hash == token_hash))
    ).scalar_one_or_none()
    if rec is None:
        raise HTTPException(status_code=401, detail="세션이 만료되었어요. 다시 로그인해 주세요.")

    now = utcnow()
    exp = rec.expires_at if rec.expires_at.tzinfo else rec.expires_at.replace(tzinfo=now.tzinfo)
    # Replay Defense: 이미 폐기된 Refresh Token이 재사용되면 탈취로 간주하고 해당 유저 전체 세션을 폐기.
    # 단, 동일 requestId·deviceId·TTL 이내·재시도 상한 이내이고 직전 교체 토큰이 미사용인 응답 유실 재시도만 멱등 복구한다.
    if rec.revoked_at is not None:
        revoked_at = rec.revoked_at if rec.revoked_at.tzinfo else rec.revoked_at.replace(tzinfo=now.tzinfo)
        elapsed = (now - revoked_at).total_seconds()
        if (
            idem_key is not None
            and max_retries > 0
            and rec.device_id == normalized_device_id
            and exp > now
            and 0 <= elapsed <= ttl_seconds
        ):
            idem = await _load_refresh_idempotency(idem_key)
            current_hash = idem.get("currentTokenHash") if idem else None
            retry_count = int(idem.get("retryCount", 0)) if idem else max_retries
            if (
                idem is not None
                and idem.get("userId") == rec.user_id
                and idem.get("deviceId") == normalized_device_id
                and isinstance(current_hash, str)
                and current_hash
                and retry_count < max_retries
            ):
                replace_res = await session.execute(
                    update(AgentRefreshToken)
                    .where(
                        AgentRefreshToken.token_hash == current_hash,
                        AgentRefreshToken.user_id == rec.user_id,
                        AgentRefreshToken.device_id == normalized_device_id,
                        AgentRefreshToken.revoked_at.is_(None),
                    )
                    .values(revoked_at=now)
                )
                if (replace_res.rowcount or 0) == 1:
                    new_raw, new_hash = generate_refresh_token()
                    session.add(
                        AgentRefreshToken(
                            user_id=rec.user_id,
                            device_id=rec.device_id,
                            token_hash=new_hash,
                            expires_at=now + timedelta(days=max(1, int(settings.AGENT_REFRESH_TOKEN_EXPIRE_DAYS))),
                        )
                    )
                    await session.commit()
                    remaining_ttl = max(1, int(ttl_seconds - elapsed))
                    await _save_refresh_idempotency(
                        idem_key,
                        {
                            "userId": rec.user_id,
                            "deviceId": rec.device_id,
                            "currentTokenHash": new_hash,
                            "retryCount": retry_count + 1,
                        },
                        remaining_ttl,
                    )
                    access_token, expires_in = issue_agent_jwt(
                        rec.user_id, expire_minutes=settings.AGENT_ACCESS_JWT_EXPIRE_MINUTES
                    )
                    logger.info(
                        f"[AUTH] refresh idempotency recovered user={rec.user_id} retry={retry_count + 1}"
                    )
                    return {
                        "accessToken": access_token,
                        "refreshToken": new_raw,
                        "tokenType": "Bearer",
                        "expiresIn": expires_in,
                        "userId": rec.user_id,
                    }

        await session.execute(
            update(AgentRefreshToken)
            .where(AgentRefreshToken.user_id == rec.user_id, AgentRefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        await session.commit()
        logger.warning(f"[AUTH] refresh token replay detected! revoked all sessions user={rec.user_id}")
        raise HTTPException(status_code=401, detail="보안을 위해 로그아웃되었어요. 다시 로그인해 주세요.")

    if exp <= now or rec.device_id != normalized_device_id:
        await session.execute(
            update(AgentRefreshToken)
            .where(AgentRefreshToken.id == rec.id, AgentRefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        await session.commit()
        raise HTTPException(status_code=401, detail="세션이 만료되었어요. 다시 로그인해 주세요.")

    # 원자적 조건부 UPDATE로 병렬 refresh 경쟁(TOCTOU)을 차단한다.
    revoked_res = await session.execute(
        update(AgentRefreshToken)
        .where(AgentRefreshToken.id == rec.id, AgentRefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    if (revoked_res.rowcount or 0) == 0:
        await session.execute(
            update(AgentRefreshToken)
            .where(AgentRefreshToken.user_id == rec.user_id, AgentRefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        await session.commit()
        logger.warning(f"[AUTH] concurrent refresh replay detected! revoked all sessions user={rec.user_id}")
        raise HTTPException(status_code=401, detail="보안을 위해 로그아웃되었어요. 다시 로그인해 주세요.")

    new_raw, new_hash = generate_refresh_token()
    session.add(
        AgentRefreshToken(
            user_id=rec.user_id,
            device_id=rec.device_id,
            token_hash=new_hash,
            expires_at=now + timedelta(days=max(1, int(settings.AGENT_REFRESH_TOKEN_EXPIRE_DAYS))),
        )
    )
    await session.commit()

    if idem_key is not None:
        await _save_refresh_idempotency(
            idem_key,
            {
                "userId": rec.user_id,
                "deviceId": rec.device_id,
                "currentTokenHash": new_hash,
                "retryCount": 0,
            },
            ttl_seconds,
        )

    access_token, expires_in = issue_agent_jwt(rec.user_id, expire_minutes=settings.AGENT_ACCESS_JWT_EXPIRE_MINUTES)
    return {
        "accessToken": access_token,
        "refreshToken": new_raw,
        "tokenType": "Bearer",
        "expiresIn": expires_in,
        "userId": rec.user_id,
    }


@router.post("/auth/logout", summary="로그아웃 (Refresh Token 폐기 및 기기 푸시 비활성화)")
async def logout_auth(
    body: LogoutRequest,
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    now = utcnow()
    user_id: Optional[str] = None
    if body.refreshToken:
        token_hash = hash_refresh_token(body.refreshToken.strip())
        rec = (
            await session.execute(select(AgentRefreshToken).where(AgentRefreshToken.token_hash == token_hash))
        ).scalar_one_or_none()
        if rec is not None and rec.revoked_at is None:
            user_id = rec.user_id
            rec.revoked_at = now

    if user_id and body.deviceId:
        await session.execute(
            update(AgentDeviceToken)
            .where(AgentDeviceToken.user_id == user_id, AgentDeviceToken.device_id == body.deviceId.strip())
            .values(enabled=False, updated_at=now)
        )
    await session.commit()
    return {"ok": True}
