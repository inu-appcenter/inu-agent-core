from typing import List
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Application Configuration
    APP_NAME: str = "inu-agent-core"
    APP_ENV: str = "development"
    APP_PORT: int = 8000
    DEBUG: bool = False

    # GPU / LLM Inference Cluster (LiteLLM / vLLM - OpenAI-Compatible)
    LLM_BASE_URL: str = Field(
        default="http://localhost:8000/v1",
        description="OpenAI-compatible LiteLLM/vLLM base URL",
    )
    LLM_API_KEY: str = Field(
        default="not-set",
        description="LiteLLM or vLLM API key",
    )
    LLM_MODEL_NAME: str = Field(
        default="gemma-27b",
        description="Default served model name",
    )
    LLM_TEMPERATURE: float = 0.1
    LLM_MAX_TOKENS: int = 2048
    LLM_CONTEXT_WINDOW: int = 32768
    LLM_TIMEOUT_SECONDS: float = 60.0

    # Semantic Tool Retriever & Embeddings
    EMBEDDING_BACKEND: str = Field(
        default="fastembed",
        description="Embedding backend: 'fastembed' (in-process ONNX), 'openai' (HTTP), or 'mock' (tests)",
    )
    EMBEDDING_MODEL_NAME: str = Field(
        default="sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
        description="FastEmbed or OpenAI embedding model name",
    )
    EMBEDDING_SIMILARITY_THRESHOLD: float = Field(
        default=0.25,
        description="Minimum cosine similarity threshold to retrieve tools",
    )

    # Redis Cache & Session
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    REDIS_PASSWORD: str = ""
    REDIS_DB: int = 0

    # Persistent Database (PostgreSQL+pgvector in prod, SQLite supported for local/tests)
    DATABASE_URL: str = Field(
        default="",
        description="Async SQLAlchemy database URL (e.g. postgresql+asyncpg://... or sqlite+aiosqlite:///...)",
    )

    # Agent Self-Auth (JWT & HMAC Identity Hash)
    AGENT_JWT_SECRET: str = Field(
        default="",
        description="Secret key used to sign/verify agent-owned JWTs (HS256)",
    )
    AGENT_JWT_EXPIRE_MINUTES: int = 60 * 24 * 7  # 7일 (기존 교환 호환)
    AGENT_ACCESS_JWT_EXPIRE_MINUTES: int = 30  # 단독 앱 단기 Access JWT (30분)
    AGENT_REFRESH_TOKEN_EXPIRE_DAYS: int = 30  # 단독 앱 Refresh Token (30일)
    AGENT_REFRESH_IDEMPOTENCY_TTL_SECONDS: int = 60  # 응답 유실 재시도 허용 창(초, 0 이하면 비활성)
    AGENT_REFRESH_IDEMPOTENCY_MAX_RETRIES: int = 2  # 동일 requestId 최대 재시도 횟수
    AGENT_IDENTITY_PEPPER: str = Field(
        default="",
        description="Server-side pepper for HMAC-SHA256 student ID hashing (raw student ID is never stored)",
    )

    # Standalone App Direct Portal Auth
    PORTAL_AUTH_MODE: str = Field(
        default="oracle",
        description="Direct portal auth mode: 'oracle' | 'dev_seed' (dev_seed blocked in production)",
    )
    PORTAL_ORACLE_DSN: str = ""
    PORTAL_ORACLE_USER: str = ""
    PORTAL_ORACLE_PASSWORD: str = ""
    PORTAL_DEV_SEED_USERS: str = ""  # JSON dict {"studentId": "password"} — 개발/테스트 전용

    # Direct FCM Push (Standalone App)
    FIREBASE_SERVICE_ACCOUNT_JSON: str = ""

    # Proactive Personal Agent Scheduler & Batch Controls (H100 x 4)
    PROACTIVE_SCHEDULER_ENABLED: bool = True
    PROACTIVE_CRAWLER_HOOK_ENABLED: bool = True
    PROACTIVE_PRECOMPUTE_HOUR_KST: int = 4
    PROACTIVE_BRIEFING_JITTER_MINUTES: int = 10
    PROACTIVE_DAY_LLM_CONCURRENCY: int = 2
    PROACTIVE_NIGHT_LLM_CONCURRENCY: int = 16

    # Community Track 1 Bot (safe defaults: disabled & dry-run)
    COMMUNITY_BOT_ENABLED: bool = False
    COMMUNITY_BOT_DRY_RUN: bool = True
    COMMUNITY_BOT_DAILY_POST_LIMIT: int = 20
    COMMUNITY_BOT_DAILY_REPLY_LIMIT: int = 30

    # Campus Web Unified Search & Crawler
    CAMPUS_SEARCH_ENABLED: bool = True
    CAMPUS_SEARCH_PREFETCH_ENABLED: bool = True
    CAMPUS_SEARCH_PREFETCH_TIMEOUT: float = 6.0
    CAMPUS_SEARCH_PREFETCH_LIMIT: int = 4
    CAMPUS_SEARCH_PREFETCH_MIN_SCORE: float = 0.15
    CRAWLER_EMBEDDING_BASE_URL: str = ""
    CRAWLER_EMBEDDING_API_KEY: str = ""
    CRAWLER_EMBEDDING_MODEL: str = "nlpai-lab/KURE-v1"
    CRAWLER_EMBEDDING_DIM: int = 1024
    CRAWLER_EMBEDDING_TIMEOUT_SECONDS: float = 15.0
    CRAWLER_RERANKER_ENABLED: bool = True
    CRAWLER_RERANKER_MODEL: str = "BAAI/bge-reranker-v2-m3"
    CRAWLER_RERANKER_TIMEOUT_SECONDS: float = 8.0
    CRAWLER_RERANKER_TOP_N: int = 20
    CRAWLER_RERANKER_MIN_SCORE: float = 0.05
    CRAWLER_HOST_CONCURRENCY: int = 2
    CRAWLER_REQUEST_DELAY_SEC: float = 0.7
    CRAWLER_BATCH_SIZE: int = 20
    CRAWLER_IDLE_SLEEP_SEC: int = 30
    CRAWLER_RSS_INTERVAL_MINUTES: int = 20
    CAMPUS_SEARCH_PIGGYBACK_ENABLED: bool = True

    # Internal Service Endpoints
    INU_PORTAL_SERVER_URL: str = "http://localhost:8080"
    INUCHAT_BASE_URL: str = "https://ai-server.inuappcenter.kr"
    # AI 서버 내부 검색 API(/inuchat/retrieve) 키. 비어 있으면 search_knowledge 도구를 노출하지 않는다.
    AI_SERVER_INTERNAL_API_KEY: str = ""
    # 규정 답은 서버가 근거와 대조해 다시 쓰므로, 켜면 첫 초안을 짧게(결론·근거 사실만) 쓰게 해 응답 시간을 줄인다
    REVIEW_SHORT_DRAFT: bool = True
    # 0단계 병렬 지식 프리페치 및 Default-Deny 근거화 정책
    KNOWLEDGE_PREFETCH_ENABLED: bool = True
    KNOWLEDGE_PREFETCH_TIMEOUT: float = 3.5
    KNOWLEDGE_PREFETCH_LIMIT: int = 5
    DEFAULT_DENY_UNGROUNDED_ENABLED: bool = True
    # 경로 기억 v2(app/agent/route_memory.py): 켜면 확정된 근거 경로를 힌트로 주고, 예전 브라우저 플레이북은 쓰지 않는다.
    # 꺼져 있어도 에피소드·신호·후보 경로는 쌓인다(행동만 바뀌지 않는다).
    ROUTE_MEMORY_V2: bool = True
    # 운영자용 기억 조회·삭제 API(/agent/memory) 키. 비어 있으면 API가 꺼진다.
    AGENT_ADMIN_API_KEY: str = ""
    INU_INTERNAL_S2S_SECRET: str = Field(
        default="",
        description="Shared secret for internal service-to-service communication",
    )

    # Security & CORS
    CORS_ALLOWED_ORIGINS: str = "http://localhost:3000,http://localhost:5173"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def cors_origins_list(self) -> List[str]:
        return [origin.strip() for origin in self.CORS_ALLOWED_ORIGINS.split(",") if origin.strip()]

    def validate_production_config(self) -> None:
        """production 환경에서 필수 보안 시크릿이 비어 있으면 기동을 중단한다."""
        if (self.APP_ENV or "").strip().lower() != "production":
            return
        missing = []
        if not (self.AGENT_JWT_SECRET or "").strip():
            missing.append("AGENT_JWT_SECRET")
        if not (self.AGENT_IDENTITY_PEPPER or "").strip():
            missing.append("AGENT_IDENTITY_PEPPER")
        if not (self.INU_INTERNAL_S2S_SECRET or "").strip():
            missing.append("INU_INTERNAL_S2S_SECRET")
        if missing:
            raise RuntimeError(f"production 필수 환경 변수가 누락되었습니다: {', '.join(missing)}")


settings = Settings()
