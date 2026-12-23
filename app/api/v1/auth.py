"""외부 토큰(INTIP / UNIDORM) 검증 후 에이전트 자체 유저 조회·자동 생성 및 JWT 발급.

POST /api/v1/auth/exchange
- 쿠키(Set-Cookie)를 사용하지 않고 Bearer JWT를 JSON으로 반환한다.
- 원문 학번은 DB·로그에 남기지 않고 HMAC 해시와 입학년도(앞 4자리)만 파생한다.
"""
from __future__ import annotations

from typing import Any, Dict, Literal, Optional, Tuple

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.integrations import _member_payload
from app.core.auth_token import first_token
from app.core.config import settings
from app.core.jwt_auth import (
    compute_identity_hash,
    issue_agent_jwt,
    parse_admission_year,
)
from app.core.logging import logger
from app.db.base import get_db_session
from app.db.models import (
    AgentDeliveryChannel,
    AgentProfile,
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

    # 전달 채널 자동 등록/갱신
    channel_type = "INTIP_PUSH" if verified.provider == "INTIP" else "UNIDORM_PUSH"
    ch_res = await session.execute(
        select(AgentDeliveryChannel).where(
            AgentDeliveryChannel.user_id == user.id,
            AgentDeliveryChannel.channel_type == channel_type,
        )
    )
    channel = ch_res.scalar_one_or_none()
    if channel is None:
        session.add(
            AgentDeliveryChannel(
                user_id=user.id,
                channel_type=channel_type,
                external_target_id=verified.external_subject,
                enabled=True,
            )
        )
    else:
        channel.external_target_id = verified.external_subject
        channel.updated_at = utcnow()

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
