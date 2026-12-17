"""
설정 창 '작업' 탭용 API: 내 예약 작업(인팁 AgentReminder 중 AGENT_RECIPE) 목록·켜기·끄기·삭제·지금 실행.

웹은 에이전트 서버만 부르므로, 학생 토큰을 받아 인팁 서버 /api/agent/reminders로 그대로 전달한다.
GET    /api/v1/agent/jobs
PATCH  /api/v1/agent/jobs/{id}/toggle?enabled=true|false
DELETE /api/v1/agent/jobs/{id}
POST   /api/v1/agent/jobs/{id}/run      (인팁 테스트 발송 → 에이전트 서버 실행, 1시간 간격 제한 없음)
"""
import json
from typing import Any, Dict, List

import httpx
from fastapi import APIRouter, Header, HTTPException

from app.agent.jobs.recipe import TARGET_TOOL
from app.core.auth_token import first_token
from app.core.config import settings
from app.core.http_client import http_client_manager

router = APIRouter()


def _headers(token: str) -> Dict[str, str]:
    if not token:
        raise HTTPException(status_code=401, detail="인팁 로그인이 필요합니다.")
    return {"Accept": "application/json", "User-Agent": "inu-agent-core/0.1.0",
            "Auth": token, "Authorization": f"Bearer {token}"}


async def _call(method: str, path: str, token: str, **kw) -> Any:
    url = f"{settings.INU_PORTAL_SERVER_URL.rstrip('/')}/api/agent/reminders{path}"
    try:
        client = http_client_manager.get_client()
        res = await client.request(method, url, headers=_headers(token), timeout=10.0, **kw)
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"인팁 서버 연결 실패 ({type(e).__name__})")
    if res.status_code >= 400:
        raise HTTPException(status_code=res.status_code if res.status_code in (401, 403, 404) else 502,
                            detail="인팁 서버 요청 실패")
    try:
        body = res.json()
    except Exception:
        return None
    return body.get("data", body) if isinstance(body, dict) else body


def to_job(row: Dict[str, Any]) -> Dict[str, Any]:
    try:
        recipe = json.loads(row.get("toolParamsJson") or "{}")
    except Exception:
        recipe = {}
    return {
        "id": row.get("id"),
        "title": row.get("title") or "",
        "goal": recipe.get("goal") or row.get("title") or "",
        "targetTime": row.get("targetTime"),
        "repeatType": row.get("repeatType"),
        "repeatTypeDesc": row.get("repeatTypeDesc"),
        "schedulesJson": row.get("schedulesJson"),
        "enabled": bool(row.get("enabled")),
        "lastStatus": row.get("lastStatus"),
        "lastRunAt": row.get("lastRunAt"),
        "condition": (recipe.get("condition") or {}).get("type"),
    }


@router.get("/agent/jobs", summary="내 예약 작업 목록")
async def list_jobs(authorization: str = Header(default="", alias="Authorization"),
                    auth: str = Header(default="", alias="Auth")):
    rows = await _call("GET", "", first_token(auth, authorization)) or []
    jobs: List[Dict[str, Any]] = [to_job(r) for r in rows if isinstance(r, dict) and r.get("targetTool") == TARGET_TOOL]
    return {"jobs": jobs}


@router.patch("/agent/jobs/{job_id}/toggle", summary="예약 작업 켜기·끄기")
async def toggle_job(job_id: int, enabled: bool, authorization: str = Header(default="", alias="Authorization"),
                     auth: str = Header(default="", alias="Auth")):
    row = await _call("PATCH", f"/{job_id}/toggle", first_token(auth, authorization), params={"enabled": enabled})
    return {"job": to_job(row) if isinstance(row, dict) else None}


@router.delete("/agent/jobs/{job_id}", summary="예약 작업 삭제")
async def delete_job(job_id: int, authorization: str = Header(default="", alias="Authorization"),
                     auth: str = Header(default="", alias="Auth")):
    await _call("DELETE", f"/{job_id}", first_token(auth, authorization))
    return {"ok": True}


@router.post("/agent/jobs/{job_id}/run", summary="예약 작업 지금 실행해 보기")
async def run_job_now(job_id: int, authorization: str = Header(default="", alias="Authorization"),
                      auth: str = Header(default="", alias="Auth")):
    await _call("POST", f"/{job_id}/test", first_token(auth, authorization))
    return {"ok": True, "note": "실행을 시작했어요. 조건이 맞으면 잠시 뒤 알림이 와요."}
