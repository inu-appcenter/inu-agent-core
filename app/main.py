import time
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.core.config import settings
from app.core.http_client import http_client_manager
from app.core.logging import setup_logging, logger
from app.core.redis_client import redis_manager
from app.core.request_context import normalize_request_id, request_id_var
from app.api.v1.router import api_v1_router
from app.mcp.server import router as mcp_router
from app.api.internal.community_bot import router as internal_community_bot_router
from app.api.internal.crawler import router as internal_crawler_router
from app.api.internal.jobs import router as internal_jobs_router
from app.api.internal.proactive import router as internal_proactive_router
from app.api.internal.verify import router as internal_verify_router
from app.verify.runner import shutdown_verify_jobs
from app.proactive.scheduler import proactive_scheduler
from app.tools.registry import tool_registry
from app.orchestrator.retriever import tool_retriever
from app.agent.runtime import agent_runtime
from app.crawler.piggyback import piggyback_indexer
from app.db.base import close_db, init_db


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup actions
    setup_logging()
    logger.info(f"Starting {settings.APP_NAME} in [{settings.APP_ENV}] mode...")
    logger.info(f"Target LLM: {settings.LLM_MODEL_NAME} at {settings.LLM_BASE_URL}")

    # Validate production secrets before serving traffic
    settings.validate_production_config()

    # Initialize persistent database (if DATABASE_URL is configured)
    try:
        await init_db()
        proactive_scheduler.start()
    except Exception as e:
        logger.error(f"Error during persistent DB initialization: {e}", exc_info=True)
        if (settings.APP_ENV or "").strip().lower() == "production":
            raise

    # Initialize all tools (Client Action Rules + OpenAPI Tools)
    try:
        await tool_registry.initialize_all_tools()
        logger.info(f"Tool registry initialized with {len(tool_registry.list_tools())} active tools.")

        # Index all tools into In-Memory Semantic Tool Retriever (Tool RAG)
        indexed_count = await tool_retriever.index_tools(tool_registry.list_tools())
        logger.info(f"Semantic tool retriever indexed {indexed_count} active tools into in-memory vector store.")
    except Exception as e:
        logger.error(f"Error during tool registry initialization: {e}", exc_info=True)

    yield

    # Shutdown actions
    logger.info(f"Shutting down {settings.APP_NAME}...")
    await agent_runtime.shutdown(timeout=10.0)
    await shutdown_verify_jobs(timeout=10.0)
    await piggyback_indexer.shutdown(timeout=5.0)
    await proactive_scheduler.stop()
    await http_client_manager.close()
    await redis_manager.close()
    await close_db()


app = FastAPI(
    title="INU Agent Core",
    description="Central AI Agent Orchestration Hub for Incheon National University AppCenter",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs" if settings.DEBUG or settings.APP_ENV != "production" else None,
    redoc_url="/redoc" if settings.DEBUG or settings.APP_ENV != "production" else None,
)


@app.middleware("http")
async def request_context_middleware(request: Request, call_next):
    req_id = normalize_request_id(request.headers.get("X-Request-ID"))
    request.state.request_id = req_id
    token = request_id_var.set(req_id)
    started = time.perf_counter()
    try:
        response = await call_next(request)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        response.headers["X-Request-ID"] = req_id
        log_fn = logger.debug if request.url.path == "/api/v1/health" else logger.info
        log_fn(f"{request.method} {request.url.path} -> {response.status_code} ({elapsed_ms}ms)")
        return response
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        logger.error(
            f"Unhandled exception on {request.method} {request.url.path} ({elapsed_ms}ms): {exc}",
            exc_info=True,
        )
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error", "request_id": req_id},
            headers={"X-Request-ID": req_id},
        )
    finally:
        request_id_var.reset(token)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    req_id = getattr(request.state, "request_id", None) or request_id_var.get()
    logger.error(f"Unhandled exception on {request.method} {request.url.path}: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "request_id": req_id},
        headers={"X-Request-ID": req_id},
    )


# CORS Configuration (와일드카드 오리진과 allow_credentials=True 동시 사용 금지)
_cors_origins = settings.cors_origins_list
_cors_has_wildcard = not _cors_origins or "*" in _cors_origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins if _cors_origins else ["*"],
    allow_credentials=not _cors_has_wildcard,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Auth", "Content-Type", "X-AppCenter-Client", "X-Agent-Source", "X-Agent-Auth", "X-Admin-Key", "X-Internal-Secret", "X-Request-ID"],
    expose_headers=["X-Request-ID"],
)

# Include API Routers
app.include_router(api_v1_router, prefix="/api")
app.include_router(mcp_router)
app.include_router(internal_crawler_router)
app.include_router(internal_jobs_router)
app.include_router(internal_proactive_router)
app.include_router(internal_verify_router)
app.include_router(internal_community_bot_router)


@app.get("/", summary="Root index")
async def root():
    return {
        "service": settings.APP_NAME,
        "version": "0.1.0",
        "docs": "/docs" if settings.DEBUG or settings.APP_ENV != "production" else "disabled",
        "health": "/api/v1/health",
        "ready": "/api/v1/health/ready",
        "tools_count": len(tool_registry.list_tools()),
    }
