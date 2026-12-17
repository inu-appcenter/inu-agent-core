from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.core.config import settings
from app.core.http_client import http_client_manager
from app.core.redis_client import redis_manager
from app.tools.registry import tool_registry

router = APIRouter()


@router.get("/health", summary="Liveness check endpoint")
async def health_check():
    """프로세스 생존 확인(Liveness): 외부 네트워크 호출 없이 즉시 응답."""
    return {
        "status": "ok",
        "app_name": settings.APP_NAME,
        "environment": settings.APP_ENV,
        "llm_base_url_configured": bool(settings.LLM_BASE_URL),
    }


@router.get("/health/ready", summary="Readiness check endpoint")
async def readiness_check():
    """트래픽 수신 준비 확인(Readiness): 도구 초기화, Redis, 포털 연결 상태 점검."""
    tools_count = len(tool_registry.list_tools())
    tools_ready = tools_count > 0

    redis_ok, redis_err = await redis_manager.ping()

    portal_ok = False
    portal_status = "unknown"
    try:
        client = http_client_manager.get_client()
        resp = await client.get(
            f"{settings.INU_PORTAL_SERVER_URL.rstrip('/')}/mcp",
            timeout=3.0,
        )
        portal_status = f"HTTP {resp.status_code}"
        portal_ok = resp.status_code < 500
    except Exception as exc:
        portal_status = f"failed ({type(exc).__name__})"

    ready = tools_ready
    status_code = 200 if ready else 503
    return JSONResponse(
        status_code=status_code,
        content={
            "status": "ready" if ready else "not_ready",
            "tools_ready": tools_ready,
            "tools_count": tools_count,
            "redis": "ok" if redis_ok else f"degraded ({redis_err})",
            "portal": portal_status if portal_ok else f"degraded ({portal_status})",
        },
    )
