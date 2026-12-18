"""
Agent Task 저장소: Redis 우선, 사용 불가 시 프로세스 메모리(TTL) 폴백.
같은 Task에 재개 요청이 겹치지 않도록 짧은 락도 제공합니다.
"""
import contextvars
from typing import Dict, Optional, Tuple
import time
from uuid import uuid4

import redis.asyncio as aioredis

from app.agent.state import AgentTask
from app.core.config import settings
from app.core.logging import logger
from app.core.redis_client import redis_manager

TASK_TTL_SECONDS = 60 * 60 * 6  # 6시간: 하루 안에 이어지는 대화는 서버가 기억
LOCK_TTL_SECONDS = 180
MAX_MEMORY_ENTRIES = 2000


_RELEASE_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


_lock_tokens_var: contextvars.ContextVar[Optional[Dict[str, str]]] = contextvars.ContextVar(
    "agent_task_lock_tokens", default=None
)


class AgentTaskStore:
    def __init__(self) -> None:
        self._redis: Optional[aioredis.Redis] = None
        self._redis_unavailable = False
        self._memory: Dict[str, Tuple[float, str]] = {}
        self._memory_locks: Dict[str, Tuple[float, str]] = {}

    @staticmethod
    def _record_owner_token(task_id: str, token: str) -> None:
        current = dict(_lock_tokens_var.get() or {})
        current[task_id] = token
        _lock_tokens_var.set(current)

    @staticmethod
    def _pop_owner_token(task_id: str) -> Optional[str]:
        current = dict(_lock_tokens_var.get() or {})
        token = current.pop(task_id, None)
        _lock_tokens_var.set(current)
        return token

    @staticmethod
    def _key(task_id: str) -> str:
        return f"inu_agent:task:{task_id}"

    @staticmethod
    def _lock_key(task_id: str) -> str:
        return f"inu_agent:task_lock:{task_id}"

    async def _get_redis(self) -> Optional[aioredis.Redis]:
        if self._redis_unavailable:
            return None
        if self._redis is not None:
            return self._redis
        return await redis_manager.get_client()

    def _prune(self) -> None:
        now = time.monotonic()
        for k in [k for k, (exp, _) in self._memory.items() if exp <= now]:
            del self._memory[k]
        for k in [k for k, (exp, _) in self._memory_locks.items() if exp <= now]:
            del self._memory_locks[k]
        if len(self._memory) >= MAX_MEMORY_ENTRIES:
            overflow = len(self._memory) - MAX_MEMORY_ENTRIES + 1
            for k, _ in sorted(self._memory.items(), key=lambda kv: kv[1][0])[:overflow]:
                self._memory.pop(k, None)
        if len(self._memory_locks) >= MAX_MEMORY_ENTRIES:
            overflow = len(self._memory_locks) - MAX_MEMORY_ENTRIES + 1
            for k, _ in sorted(self._memory_locks.items(), key=lambda kv: kv[1][0])[:overflow]:
                self._memory_locks.pop(k, None)

    async def save(self, task: AgentTask) -> None:
        task.updated_at = time.time()
        payload = task.model_dump_json()
        r = await self._get_redis()
        if r is not None:
            try:
                await r.set(self._key(task.task_id), payload, ex=TASK_TTL_SECONDS)
                return
            except Exception as e:
                logger.warning(f"[AgentTaskStore] Redis save failed ({type(e).__name__}); falling back to memory.")
        self._prune()
        self._memory[self._key(task.task_id)] = (time.monotonic() + TASK_TTL_SECONDS, payload)

    async def load(self, task_id: str) -> Optional[AgentTask]:
        if not task_id:
            return None
        raw: Optional[str] = None
        r = await self._get_redis()
        if r is not None:
            try:
                raw = await r.get(self._key(task_id))
            except Exception as e:
                logger.warning(f"[AgentTaskStore] Redis load failed ({type(e).__name__}); checking memory.")
        if raw is None:
            self._prune()
            entry = self._memory.get(self._key(task_id))
            raw = entry[1] if entry else None
        if not raw:
            return None
        try:
            return AgentTask.model_validate_json(raw)
        except Exception as e:
            logger.warning(f"[AgentTaskStore] Failed to decode task {task_id}: {e}")
            return None

    async def acquire_lock(self, task_id: str) -> bool:
        token = uuid4().hex
        key = self._lock_key(task_id)
        r = await self._get_redis()
        if r is not None:
            try:
                acquired = bool(await r.set(key, token, nx=True, ex=LOCK_TTL_SECONDS))
                if acquired:
                    self._record_owner_token(task_id, token)
                return acquired
            except Exception as exc:
                logger.debug(f"[AgentTaskStore] Redis acquire_lock failed, falling back to memory: {exc}")
        self._prune()
        if key in self._memory_locks:
            return False
        self._memory_locks[key] = (time.monotonic() + LOCK_TTL_SECONDS, token)
        self._record_owner_token(task_id, token)
        return True

    async def release_lock(self, task_id: str, owner_token: Optional[str] = None) -> None:
        token = owner_token if owner_token is not None else self._pop_owner_token(task_id)
        key = self._lock_key(task_id)
        r = await self._get_redis()
        if r is not None:
            try:
                if token is not None:
                    await r.eval(_RELEASE_LUA, 1, key, token)
                else:
                    await r.delete(key)
            except Exception as exc:
                logger.debug(f"[AgentTaskStore] Redis release_lock failed, falling back to memory: {exc}")
        existing = self._memory_locks.get(key)
        if existing is not None and (token is None or existing[1] == token):
            self._memory_locks.pop(key, None)


agent_task_store = AgentTaskStore()
