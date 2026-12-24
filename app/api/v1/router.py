from fastapi import APIRouter
from app.api.v1.health import router as health_router
from app.api.v1.campus_search import router as campus_search_router
from app.api.v1.chat import router as chat_router
from app.api.v1.rules import router as rules_router
from app.api.v1.action import router as action_router
from app.api.v1.agent import router as agent_router
from app.api.v1.auth import router as auth_router
from app.api.v1.jobs import router as jobs_router
from app.api.v1.me import router as me_router

api_v1_router = APIRouter(prefix="/v1")

api_v1_router.include_router(health_router, tags=["Health"])
api_v1_router.include_router(auth_router, tags=["Auth"])
api_v1_router.include_router(me_router, tags=["Me"])
api_v1_router.include_router(campus_search_router, tags=["Campus Search"])
api_v1_router.include_router(chat_router, tags=["Chat"])
api_v1_router.include_router(rules_router, tags=["Rules"])
api_v1_router.include_router(action_router, tags=["Action"])
api_v1_router.include_router(agent_router, tags=["Agent Task"])
api_v1_router.include_router(jobs_router, tags=["Agent Jobs"])
