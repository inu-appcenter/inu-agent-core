"""연동 상태 확인: 설정 창의 '연동' 탭이 보여 줄 인팁 계정 상태.

학생 토큰으로 앱 서버의 본인 정보(GET /api/members)를 한 번 불러 살아 있는지만 본다.
토큰과 응답 원문은 저장하지도, 로그에 남기지도 않는다. 학번은 가려서 돌려준다.
"""
import hashlib
import time
from typing import Any, Dict, Literal, Optional, Tuple

import httpx

from app.core.config import settings
from app.core.logging import logger

IntipStatus = Literal["linked", "expired", "none", "unknown"]

CACHE_SECONDS = 60
TIMEOUT_SECONDS = 5.0
_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def mask_student_id(student_id: Any) -> str:
    """202312345 → 2023***45. 너무 짧으면 전부 가린다."""
    s = str(student_id or "").strip()
    if not s:
        return ""
    if len(s) <= 6:
        return "*" * len(s)
    return s[:4] + "*" * (len(s) - 6) + s[-2:]


def _cache_key(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _member_payload(body: Any) -> Optional[Dict[str, Any]]:
    """{"data": {...}} 또는 {...} 모양의 응답에서 회원 정보를 꺼낸다."""
    if isinstance(body, dict) and isinstance(body.get("data"), dict):
        return body["data"]
    if isinstance(body, dict) and ("studentId" in body or "id" in body):
        return body
    return None


async def check_intip_account(token: str) -> Dict[str, Any]:
    if not token:
        return {"status": "none"}
    key = _cache_key(token)
    hit = _cache.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < CACHE_SECONDS:
        return dict(hit[1])

    result = await _fetch(token)
    if result["status"] in ("linked", "expired"):
        _cache[key] = (now, result)
        if len(_cache) > 2000:
            for k, (ts, _) in list(_cache.items()):
                if now - ts >= CACHE_SECONDS:
                    _cache.pop(k, None)
            if len(_cache) > 2000:
                overflow = len(_cache) - 2000
                for k, _ in sorted(_cache.items(), key=lambda kv: kv[1][0])[:overflow]:
                    _cache.pop(k, None)
    return dict(result)


async def _fetch(token: str) -> Dict[str, Any]:
    url = f"{settings.INU_PORTAL_SERVER_URL.rstrip('/')}/api/members"
    headers = {"Auth": token, "Authorization": f"Bearer {token}", "Accept": "application/json"}
    if settings.INU_INTERNAL_S2S_SECRET:
        headers["X-Internal-Secret"] = settings.INU_INTERNAL_S2S_SECRET
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            res = await client.get(url, headers=headers)
    except httpx.HTTPError as e:
        logger.warning(f"[INTEGRATIONS] member check failed: {type(e).__name__}")
        return {"status": "unknown"}

    if res.status_code in (401, 403):
        return {"status": "expired"}
    if res.status_code >= 400:
        logger.warning(f"[INTEGRATIONS] member check status={res.status_code}")
        return {"status": "unknown"}
    try:
        body = res.json()
    except ValueError:
        return {"status": "unknown"}
    # 일부 응답은 200 본문에 {"data": 401, "msg": "인증이 실패하였습니다."}를 싣는다
    if isinstance(body, dict) and body.get("data") in (401, 403):
        return {"status": "expired"}
    member = _member_payload(body)
    if member is None:
        return {"status": "unknown"}
    out: Dict[str, Any] = {"status": "linked", "studentId": mask_student_id(member.get("studentId"))}
    name = member.get("displayName") or member.get("nickname")
    if isinstance(name, str) and name.strip():
        out["displayName"] = name.strip()[:30]
    return out
