"""
예약 작업 상태 저장소: 이미 알린 항목(중복 제거), 연속 실패 횟수, 실행 기록.

Redis가 있으면 쓰고, 없으면 data/jobs.json에 둔다(episodes.py와 같은 방식).
- inu_agent:job_seen:{reminderId}  처음 본 항목 키의 해시(최대 500개, 90일 뒤 만료)
- inu_agent:job_fail:{reminderId}  연속 실패 횟수
- inu_agent:job_runs               실행 기록 스트림(시각, 상태, 걸린 시간, 알림 여부)
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import redis.asyncio as aioredis

from app.core.config import settings
from app.core.logging import logger

SEEN_PREFIX = "inu_agent:job_seen:"
FAIL_PREFIX = "inu_agent:job_fail:"
LAST_PREFIX = "inu_agent:job_last:"
BASE_PREFIX = "inu_agent:job_base:"
RUNS_STREAM = "inu_agent:job_runs"
SEEN_LIMIT = 500
SEEN_TTL_SECONDS = 90 * 24 * 3600
RUNS_MAXLEN = 20_000
DEFAULT_FILE = Path(__file__).resolve().parents[3] / "data" / "jobs.json"


def item_hash(key: str) -> str:
    return hashlib.sha1(key.strip().encode("utf-8")).hexdigest()[:16]


class JobStateStore:
    def __init__(self, file_path: Optional[Path] = None) -> None:
        self._redis: Optional[aioredis.Redis] = None
        self._redis_unavailable = False
        self._file_path = file_path or DEFAULT_FILE

    async def _get_redis(self) -> Optional[aioredis.Redis]:
        if self._redis_unavailable:
            return None
        if self._redis is None:
            try:
                client = aioredis.Redis(
                    host=settings.REDIS_HOST, port=settings.REDIS_PORT,
                    password=settings.REDIS_PASSWORD or None, db=settings.REDIS_DB,
                    decode_responses=True, socket_connect_timeout=1.5, socket_timeout=1.5,
                )
                await client.ping()
                self._redis = client
            except Exception as e:
                self._redis_unavailable = True
                logger.warning(f"[JobStore] Redis unavailable ({type(e).__name__}); using local JSON fallback.")
                return None
        return self._redis

    # ---------------------------------------------------------------- 파일
    def _load(self) -> Dict[str, Any]:
        try:
            if self._file_path.exists():
                return json.loads(self._file_path.read_text(encoding="utf-8")) or {}
        except Exception as e:
            logger.warning(f"[JobStore] Failed to load local file: {e}")
        return {}

    def _save(self, data: Dict[str, Any]) -> None:
        try:
            self._file_path.parent.mkdir(parents=True, exist_ok=True)
            self._file_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            logger.warning(f"[JobStore] Failed to write local file: {e}")

    # ---------------------------------------------------------------- 중복 제거
    async def filter_new(self, reminder_id: str, keys: Iterable[str]) -> List[str]:
        """처음 보는 키만 돌려주고, 모두 본 것으로 기록한다."""
        keys = [k for k in dict.fromkeys(str(k) for k in keys) if k]
        hashes = {k: item_hash(k) for k in keys}
        r = await self._get_redis()
        now = time.time()
        if r is not None:
            name = SEEN_PREFIX + reminder_id
            try:
                known = set(await r.zrange(name, 0, -1))
                fresh = [k for k in keys if hashes[k] not in known]
                if keys:
                    await r.zadd(name, {hashes[k]: now for k in keys})
                    await r.zremrangebyrank(name, 0, -SEEN_LIMIT - 1)
                    await r.expire(name, SEEN_TTL_SECONDS)
                return fresh
            except Exception as e:
                logger.warning(f"[JobStore] Redis seen failed: {e}")
        data = self._load()
        seen: Dict[str, float] = data.setdefault("seen", {}).setdefault(reminder_id, {})
        seen = {h: t for h, t in seen.items() if now - t < SEEN_TTL_SECONDS}
        fresh = [k for k in keys if hashes[k] not in seen]
        for k in keys:
            seen[hashes[k]] = now
        if len(seen) > SEEN_LIMIT:
            seen = dict(sorted(seen.items(), key=lambda kv: kv[1])[-SEEN_LIMIT:])
        data["seen"][reminder_id] = seen
        self._save(data)
        return fresh

    # ---------------------------------------------------------------- 기준선
    async def has_baseline(self, reminder_id: str) -> bool:
        """이미 본 항목의 기준선이 있는지(등록 때 승인 카드 결과로 만들거나, 첫 실행에서 만든다)."""
        r = await self._get_redis()
        if r is not None:
            try:
                return bool(await r.exists(BASE_PREFIX + reminder_id))
            except Exception as e:
                logger.warning(f"[JobStore] Redis baseline check failed: {e}")
        return reminder_id in self._load().get("base", {})

    async def seed_baseline(self, reminder_id: str, keys: Iterable[str]) -> None:
        """keys를 이미 본 것으로 기록하고 기준선을 표시한다(알림은 보내지 않는다)."""
        await self.filter_new(reminder_id, keys)
        r = await self._get_redis()
        if r is not None:
            try:
                await r.set(BASE_PREFIX + reminder_id, str(time.time()), ex=SEEN_TTL_SECONDS)
                return
            except Exception as e:
                logger.warning(f"[JobStore] Redis baseline set failed: {e}")
        data = self._load()
        data.setdefault("base", {})[reminder_id] = time.time()
        self._save(data)

    # ---------------------------------------------------------------- 실패 횟수
    async def record_failure(self, reminder_id: str) -> int:
        r = await self._get_redis()
        if r is not None:
            try:
                n = await r.incr(FAIL_PREFIX + reminder_id)
                await r.expire(FAIL_PREFIX + reminder_id, SEEN_TTL_SECONDS)
                return int(n)
            except Exception as e:
                logger.warning(f"[JobStore] Redis fail count failed: {e}")
        data = self._load()
        fails = data.setdefault("fails", {})
        fails[reminder_id] = int(fails.get(reminder_id, 0)) + 1
        self._save(data)
        return fails[reminder_id]

    async def reset_failures(self, reminder_id: str) -> None:
        r = await self._get_redis()
        if r is not None:
            try:
                await r.delete(FAIL_PREFIX + reminder_id)
                return
            except Exception as e:
                logger.warning(f"[JobStore] Redis reset failed: {e}")
        data = self._load()
        if data.get("fails", {}).pop(reminder_id, None) is not None:
            self._save(data)

    # ---------------------------------------------------------------- 실행 기록
    async def log_run(self, entry: Dict[str, Any]) -> None:
        fields = {k: str(v) for k, v in entry.items()}
        r = await self._get_redis()
        if r is not None:
            try:
                await r.xadd(RUNS_STREAM, fields, maxlen=RUNS_MAXLEN, approximate=True)
                return
            except Exception as e:
                logger.warning(f"[JobStore] Redis run log failed: {e}")
        data = self._load()
        runs = data.setdefault("runs", [])
        runs.append(fields)
        data["runs"] = runs[-500:]
        self._save(data)

    async def claim_run(self, reminder_id: str, min_gap_seconds: int) -> bool:
        """같은 작업이 min_gap 안에 다시 돌지 않게 한다(1시간 간격 → 하루 최대 24회)."""
        r = await self._get_redis()
        if r is not None:
            try:
                return bool(await r.set(LAST_PREFIX + reminder_id, str(time.time()), nx=True, ex=min_gap_seconds))
            except Exception as e:
                logger.warning(f"[JobStore] Redis claim failed: {e}")
        data = self._load()
        last = data.setdefault("last", {})
        now = time.time()
        if now - float(last.get(reminder_id, 0)) < min_gap_seconds:
            return False
        last[reminder_id] = now
        self._save(data)
        return True


job_state_store = JobStateStore()
