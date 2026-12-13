from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import settings
from app.core.logging import setup_logging, logger
from app.api.v1.router import api_v1_router
from app.mcp.server import router as mcp_router
from app.api.internal.jobs import router as internal_jobs_router
from app.tools.registry import tool_registry
from app.orchestrator.retriever import tool_retriever


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup actions
    setup_logging()
    logger.info(f"Starting {settings.APP_NAME} in [{settings.APP_ENV}] mode...")
    logger.info(f"Target LLM: {settings.LLM_MODEL_NAME} at {settings.LLM_BASE_URL}")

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


app = FastAPI(
    title="INU Agent Core",
    description="Central AI Agent Orchestration Hub for Incheon National University AppCenter",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs" if settings.DEBUG or settings.APP_ENV != "production" else None,
    redoc_url="/redoc" if settings.DEBUG or settings.APP_ENV != "production" else None,
)

# CORS Configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list if settings.cors_origins_list else ["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include API Routers
app.include_router(api_v1_router, prefix="/api")
app.include_router(mcp_router)
app.include_router(internal_jobs_router)


@app.get("/", summary="Root index")
async def root():
    return {
        "service": settings.APP_NAME,
        "version": "0.1.0",
        "docs": "/docs" if settings.DEBUG or settings.APP_ENV != "production" else "disabled",
        "health": "/api/v1/health",
        "tools_count": len(tool_registry.list_tools()),
    }
