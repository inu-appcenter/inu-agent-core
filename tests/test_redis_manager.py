"""공유 RedisManager, 인메모리 상한, UUID 락 토큰, EpisodeStore 인덱스 테스트."""
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent.episodes import Episode, EpisodeStore
from app.agent.store import AgentTaskStore, MAX_MEMORY_ENTRIES as TASK_MAX_ENTRIES
from app.core.redis_client import RedisManager
from app.orchestrator.session_store import ActionSessionStore, MAX_MEMORY_ENTRIES as SESSION_MAX_ENTRIES


@pytest.mark.asyncio
async def test_redis_manager_cooldown_and_auto_recovery():
    mgr = RedisManager(cooldown_seconds=0.05)

    failing_client = MagicMock()
    failing_client.ping = AsyncMock(side_effect=ConnectionError("down"))
    failing_client.aclose = AsyncMock()

    healthy_client = MagicMock()
    healthy_client.ping = AsyncMock(return_value=True)
    healthy_client.aclose = AsyncMock()

    with patch("app.core.redis_client.aioredis.Redis", side_effect=[failing_client, healthy_client]) as ctor:
        assert await mgr.get_client() is None
        # 쿨다운 중에는 재연결을 시도하지 않는다
        assert await mgr.get_client() is None
        assert ctor.call_count == 1

        # 쿨다운 만료 후 자동 재연결에 성공한다
        time.sleep(0.07)
        client = await mgr.get_client()
        assert client is healthy_client
        assert ctor.call_count == 2

    await mgr.close()
    healthy_client.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_action_session_store_memory_eviction():
    store = ActionSessionStore()
    store._redis_unavailable = True

    for i in range(SESSION_MAX_ENTRIES + 50):
        await store.save("s1", f"act_{i}", {"i": i}, ttl_seconds=600)

    assert len(store._memory_store) <= SESSION_MAX_ENTRIES


@pytest.mark.asyncio
async def test_agent_task_store_lock_ownership_and_eviction():
    store = AgentTaskStore()
    store._redis_unavailable = True

    assert await store.acquire_lock("t1") is True
    assert await store.acquire_lock("t1") is False

    # 다른 소유자가 잡은 락을 잘못 해제하지 않는지 확인
    key = store._lock_key("t1")
    store._memory_locks[key] = (time.monotonic() + 60, "other-owner")
    await store.release_lock("t1")
    assert key in store._memory_locks

    # 정당한 소유자 토큰이면 해제된다
    await store.release_lock("t1", owner_token="other-owner")
    assert key not in store._memory_locks

    # resume()에 없는 task_id를 넘겨도 AttributeError 없이 락이 정상 해제된다
    from app.agent.runtime import agent_runtime
    events = [ev async for ev in agent_runtime.resume("nonexistent-task", "user_input", answer="hi")]
    assert any(ev.event_type == "ERROR" for ev in events)
    assert await store.acquire_lock("nonexistent-task") is True
    await store.release_lock("nonexistent-task")

    # 서로 다른 asyncio 태스크는 ContextVar가 격리되어 타 태스크의 락을 해제할 수 없다
    import asyncio

    async def task_a():
        assert await store.acquire_lock("t_iso") is True
        # TTL 만료 시뮬레이션: 다른 태스크가 새 락을 획득한 상황
        store._memory_locks[store._lock_key("t_iso")] = (time.monotonic() + 60, "task-b-token")
        await store.release_lock("t_iso")

    await asyncio.create_task(task_a())
    assert store._lock_key("t_iso") in store._memory_locks
    await store.release_lock("t_iso", owner_token="task-b-token")

    for i in range(TASK_MAX_ENTRIES + 20):
        store._memory[f"k_{i}"] = (time.monotonic() + 60, "{}")
    store._prune()
    assert len(store._memory) <= TASK_MAX_ENTRIES


@pytest.mark.asyncio
async def test_episode_store_secondary_index_lookup(tmp_path):
    store = EpisodeStore(data_dir=tmp_path)
    store._redis_unavailable = True

    ep = Episode(task_id="task_idx", turn=2, question="질문", answer="답변")
    await store.add_episode(ep)

    # JSONL 스캔 없이 인덱스에서 즉시 조회된다
    with patch.object(store, "episodes", side_effect=AssertionError("should not scan")):
        found = await store.find_episode("task_idx", turn=2)
    assert found is not None
    assert found.episode_id == ep.episode_id
