"""커뮤니티 봇 일일 가중치 랜덤 타임테이블 및 글별 댓글 지연 계산기."""
from __future__ import annotations

import hashlib
import json
import random
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from app.proactive.campus_calendar import get_holiday_context
from app.proactive.nudge_guard import KST

# 시간대 버킷: (시작시, 종료시(포함), 가중치)
HOURLY_WEIGHT_BUCKETS: Tuple[Tuple[int, int, float], ...] = (
    (0, 1, 0.08),    # 새벽 야행성 잡담
    (8, 10, 0.12),   # 통학·아침
    (11, 13, 0.25),  # 점심·학식 피크
    (14, 17, 0.20),  # 오후 공강·수업
    (18, 23, 0.35),  # 저녁·도서관·기숙사 피크
)

MIN_POST_GAP_MINUTES = 20
MIN_REPLY_DELAY_MINUTES = 8
MAX_REPLY_DELAY_MINUTES = 47
_REDIS_TTL_SECONDS = 30 * 3600

# Redis 미연결/테스트 환경용 인메모리 캐시
_mem_daily_slots: Dict[str, List[str]] = {}


def clear_daily_slots_cache() -> None:
    _mem_daily_slots.clear()


def build_daily_post_slots(
    day_kst: datetime,
    max_daily_limit: int,
    *,
    is_off_day: Optional[bool] = None,
    active_start_hour: int = 8,
    active_end_hour: int = 2,
    rng: Optional[random.Random] = None,
) -> List[str]:
    """하루 발행 시각("HH:MM") 목록을 시간대 가중치 + 최소 간격으로 생성한다."""
    if max_daily_limit <= 0:
        return []
    from app.community.runtime_config import is_within_active_hours

    local = day_kst.astimezone(KST) if day_kst.tzinfo else day_kst.replace(tzinfo=KST)
    if is_off_day is None:
        hctx = get_holiday_context(local)
        off_day = local.weekday() >= 5 or hctx.is_holiday
    else:
        off_day = is_off_day

    seed_int = int(hashlib.sha256(local.strftime("%Y-%m-%d").encode("utf-8")).hexdigest()[:12], 16)
    r = rng if rng is not None else random.Random(seed_int)

    if off_day:
        low = max(1, int(max_daily_limit * 0.50))
        high = max(low, int(max_daily_limit * 0.70))
    else:
        low = max(1, int(max_daily_limit * 0.75))
        high = max(low, max_daily_limit)
    target_count = r.randint(low, high)

    allowed_hours = [h for h in range(24) if is_within_active_hours(h, active_start_hour, active_end_hour)]
    if not allowed_hours:
        allowed_hours = list(range(24))

    filtered_buckets: List[Tuple[int, int, float]] = []
    for start_h, end_h, weight in HOURLY_WEIGHT_BUCKETS:
        hrs = [h for h in range(start_h, end_h + 1) if h in allowed_hours]
        if hrs:
            filtered_buckets.append((hrs[0], hrs[-1], weight))

    if filtered_buckets:
        buckets = filtered_buckets
        weights = [w for _, _, w in buckets]
    else:
        buckets = [(h, h, 1.0) for h in allowed_hours]
        weights = [1.0 for _ in buckets]

    chosen_minutes: List[int] = []
    for _ in range(target_count * 40):
        if len(chosen_minutes) >= target_count:
            break
        start_h, end_h, _ = r.choices(buckets, weights=weights, k=1)[0]
        hour = r.randint(start_h, end_h)
        if hour not in allowed_hours:
            hour = r.choice(allowed_hours)
        minute = r.randint(0, 59)
        total_min = hour * 60 + minute
        if all(abs(total_min - existing) >= MIN_POST_GAP_MINUTES for existing in chosen_minutes):
            chosen_minutes.append(total_min)

    chosen_minutes.sort()
    return [f"{m // 60:02d}:{m % 60:02d}" for m in chosen_minutes]


async def get_or_create_daily_slots(
    now_kst: datetime,
    max_daily_limit: int,
    *,
    active_start_hour: int = 8,
    active_end_hour: int = 2,
) -> List[str]:
    """오늘 날짜·정책 해시별 랜덤 발행 슬롯을 Redis에서 조회하거나 1회 생성해 저장한다."""
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    date_key = local.strftime("%Y-%m-%d")
    policy_key = f"{date_key}:{max_daily_limit}:{active_start_hour}:{active_end_hour}"
    redis_key = f"community:bot:slots:{policy_key}"

    try:
        from app.core.redis_client import redis_manager

        client = await redis_manager.get_client()
        if client is not None:
            raw = await client.get(redis_key)
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(x) for x in parsed]
            slots = build_daily_post_slots(
                local,
                max_daily_limit,
                active_start_hour=active_start_hour,
                active_end_hour=active_end_hour,
            )
            await client.set(redis_key, json.dumps(slots), ex=_REDIS_TTL_SECONDS)
            return slots
    except Exception:
        pass

    cached = _mem_daily_slots.get(policy_key)
    if cached is not None:
        return cached
    slots = build_daily_post_slots(
        local,
        max_daily_limit,
        active_start_hour=active_start_hour,
        active_end_hour=active_end_hour,
    )
    _mem_daily_slots[policy_key] = slots
    return slots


def target_reply_count_for_post(post_id: int, author_is_bot: bool) -> int:
    """게시글 ID별로 목표 봇 댓글 수(0~3)를 결정적으로 반환한다.

    - 봇 작성 글: 0개(무플) 45%, 1개 35%, 2개 15%, 3개 5%
    - 실제 학생 글: 0개 15%, 1개 55%, 2개 25%, 3개 5%
    """
    digest = hashlib.sha256(f"community-reply-target:{post_id}:{int(author_is_bot)}".encode("utf-8")).digest()
    bucket = int.from_bytes(digest[:4], "big") % 100
    if author_is_bot:
        if bucket < 45:
            return 0
        if bucket < 80:
            return 1
        if bucket < 95:
            return 2
        return 3
    if bucket < 15:
        return 0
    if bucket < 70:
        return 1
    if bucket < 95:
        return 2
    return 3


def reply_delay_minutes_for_post(post_id: int, reply_index: int = 0) -> int:
    """게시글 ID와 댓글 순번별 결정적 랜덤 지연(분)을 반환한다."""
    digest = hashlib.sha256(f"community-reply-delay:{post_id}".encode("utf-8")).digest()
    span = MAX_REPLY_DELAY_MINUTES - MIN_REPLY_DELAY_MINUTES + 1
    total = MIN_REPLY_DELAY_MINUTES + (int.from_bytes(digest[:4], "big") % span)
    if reply_index <= 0:
        return total
    for step in range(1, reply_index + 1):
        step_digest = hashlib.sha256(f"community-reply-delay:{post_id}:{step}".encode("utf-8")).digest()
        total += 18 + (int.from_bytes(step_digest[:4], "big") % 38)  # 18~55분 누적
    return min(total, 165)
