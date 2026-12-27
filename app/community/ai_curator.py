"""트랙 2: 횃불이 AI 자율 이슈 큐레이션 파이프라인 (이벤트 감지 -> 4축 채점 -> RAG 보완 -> 참고 자료 부착 발행)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Set
from urllib.parse import urlparse

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.community.campus_briefing import lookup_inu_fact
from app.community.filters import (
    ALLOWED_CATEGORIES,
    _NONEXISTENT_FACILITY_RE,
    _PROFANITY_RE,
)
from app.community.generator import ChatLLMFn, RagLookupFn, _parse_json_obj, default_chat_llm
from app.community.portal_client import PortalCommunityClient
from app.core.config import settings
from app.core.logging import logger
from app.db.models import CommunityBotLog
from app.proactive.nudge_guard import KST
from app.proactive.portal_public_feed import (
    get_recent_council_notice_items,
    get_recent_portal_notices,
    get_upcoming_campus_schedules,
)

OFFICIAL_AI_BOT_CODE = "official_torch_ai"
POST_SCORE_THRESHOLD = 65
PUSH_SCORE_THRESHOLD = 85
URGENT_BYPASS_SCORE = 90
DAILY_AI_POST_LIMIT = 4
MIN_AI_POST_GAP_MINUTES = 120
MAX_EVAL_PER_CYCLE = 5

ALLOWED_REFERENCE_HOSTS: tuple[str, ...] = (
    "inu.ac.kr",
    "www.inu.ac.kr",
    "dorm.inu.ac.kr",
    "intip.inuappcenter.kr",
    "portal.inuappcenter.kr",
)

EVAL_SYSTEM_PROMPT = """너는 인천대학교 커뮤니티의 공식 정보 큐레이션 편집장 '횃불이 AI'다.
주어진 캠퍼스 이벤트(학교 공지 / 총학생회 공지 / 학사일정)가 전체 학생 커뮤니티에 요약 글로 올릴 가치가 있는지 0~100점으로 채점해라.

[채점 기준 — 총점 100점]
1. target_scope (0~30): 전교생/학부 전체(25~30), 단과대 단위(12~18), 소수 특정 학과·대학원 한정(0~6)
2. urgency (0~30): 당일~D-3 마감 또는 연장/변경/취소/정정(24~30), D-7 이내 신청 시작(15~22), 장기/단순 홍보(0~10)
3. student_benefit (0~25): 장학금·기숙사·수강신청·성적·등록금·졸업(20~25), 근로·공모전·대외활동(12~18), 단순 행사 안내(5~10)
4. novelty (0~15): 최근 발행 목록과 겹치지 않는 새 이슈(12~15), 유사 주제 기발행(0~4)

[카테고리]
- 허용 값: ["자유게시판", "정보게시판", "기숙사", "새내기게시판"]

[rag_query]
- 학칙·기숙사(1~3긱)·장학·학사 규정 확인이 필요할 때만 구체적 질문을 적고, 원문만으로 충분하면 ""로 비워라.

반드시 순수 JSON 한 개만 출력해라:
{"target_scope":0,"urgency":0,"student_benefit":0,"novelty":0,"total":0,"category":"정보게시판","reason":"짧은 채점 근거","rag_query":""}"""

COMPOSE_SYSTEM_PROMPT = """너는 인천대학교 공식 정보 요약 계정 '횃불이 AI'다.
주어진 캠퍼스 원문과 [확인된 공식 팩트]만을 바탕으로 학생이 10초 안에 핵심을 파악할 수 있는 깔끔한 요약 글을 작성해라.

[인천대 고정 사실]
- 기숙사(생활원)는 제1·2·3기숙사(1긱~3긱)만 존재한다. 4긱 이상 절대 금지.
- 입력 원문과 RAG 결과에 없는 금액·커트라인·날짜·선발 인원·예외 조건을 절대 지어내지 마라.

[형식 규칙]
1. 제목: 말머리([모집], [마감 D-N], [일정 변경], [일정], [안내] 중 1개) + 핵심 공지명 (최대 40자).
2. 본문(120~420자):
   - 첫 문장: 한 줄 핵심 요약 (일정 변경이면 기존→변경을 두괄식 명시).
   - 빈 줄 후 `· 항목: 내용` 형식으로 확인된 핵심 정보 2~4줄(대상/기간/제출서류/참고 등). 확인되지 않은 항목은 생략.
   - 마지막 줄: "세부 기준과 서류는 아래 참고 자료에서 확인해 보세요."
3. 말투: 담백한 해요체(~예요, ~해요, ~보세요). "학우 여러분", "~하시기 바랍니다", "놓치지 마세요!", 느낌표 남발, 이모지, 마크다운(**), URL 직접 작성 금지.
4. URL은 코드가 자동으로 부착하므로 본문에 http://, https://, /home/notice 경로를 직접 쓰지 마라.

반드시 순수 JSON 한 개만 출력해라:
{"category":"정보게시판","title":"...","content":"..."}"""


@dataclass(frozen=True)
class CuratableEvent:
    source_type: str  # notice | council | schedule
    source_id: str
    seed_key: str
    title: str
    category_hint: str
    body: str
    writer: str
    date_str: str
    internal_path: Optional[str] = None
    external_url: Optional[str] = None


def _is_allowed_external_url(raw_url: Optional[str]) -> bool:
    s = (raw_url or "").strip()
    if not s.startswith("https://"):
        return False
    try:
        host = (urlparse(s).hostname or "").lower()
    except ValueError:
        return False
    return any(host == allowed or host.endswith("." + allowed) for allowed in ALLOWED_REFERENCE_HOSTS)


def build_reference_block(event: CuratableEvent) -> str:
    """검증된 내부/외부 공식 근거 링크 블록을 코드가 직접 생성한다."""
    lines: List[str] = []
    if event.internal_path and event.internal_path.startswith("/"):
        label = "총학생회 공지에서 보기" if event.source_type == "council" else "학교 공지사항에서 보기"
        lines.append(f"- {label}: {event.internal_path}")
    if _is_allowed_external_url(event.external_url):
        lines.append(f"- 원문 링크: {event.external_url}")
    if not lines:
        return ""
    return "[참고 자료]\n" + "\n".join(lines)


def _decision_from_score(total: int) -> str:
    if total >= PUSH_SCORE_THRESHOLD:
        return "POST_AND_PUSH_READY"
    if total >= POST_SCORE_THRESHOLD:
        return "POST_ONLY"
    return "SKIP"


def _clamp_int(val: Any, low: int, high: int) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return low
    return max(low, min(high, n))


async def collect_curatable_events(now_kst: datetime) -> List[CuratableEvent]:
    """신규 학교 공지 · 총학생회 공지 · 마감 임박 학사일정을 병렬 수집한다."""
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)

    async def _safe(coro: Any, default: Any) -> Any:
        try:
            return await coro
        except Exception as exc:
            logger.debug(f"[AI_CURATOR] collect failed ({type(exc).__name__})")
            return default

    notices, council_items, schedules = await asyncio.gather(
        _safe(get_recent_portal_notices(limit=12, days=5, now_kst=local), []),
        _safe(get_recent_council_notice_items(limit=6), []),
        _safe(get_upcoming_campus_schedules(local, days_ahead=3), []),
    )

    events: List[CuratableEvent] = []
    for n in notices or []:
        nid = str(n.get("id") or "").strip()
        title = str(n.get("title") or "").strip()
        if not nid or not title:
            continue
        ext_url = str(n.get("url") or "").strip()
        events.append(
            CuratableEvent(
                source_type="notice",
                source_id=nid,
                seed_key=f"ai:notice:{nid}",
                title=title,
                category_hint=str(n.get("category") or "공지"),
                body=str(n.get("description") or title),
                writer=str(n.get("writer") or "인천대학교"),
                date_str=str(n.get("createDate") or ""),
                internal_path=f"/home/notice/{nid}" if nid.isdigit() else None,
                external_url=ext_url if _is_allowed_external_url(ext_url) else None,
            )
        )

    for c in council_items or []:
        cid = str(c.get("id") or "").strip()
        title = str(c.get("title") or "").strip()
        if not cid or not title:
            continue
        ext_url = str(c.get("url") or "").strip()
        events.append(
            CuratableEvent(
                source_type="council",
                source_id=cid,
                seed_key=f"ai:council:{cid}",
                title=title,
                category_hint="총학생회",
                body=str(c.get("content") or title),
                writer="총학생회",
                date_str=str(c.get("createDate") or ""),
                internal_path=f"/councilnoticedetail?id={cid}" if cid.isdigit() else None,
                external_url=ext_url if _is_allowed_external_url(ext_url) else None,
            )
        )

    for s in schedules or []:
        title = str(s.get("title") or "").strip()
        start = str(s.get("start") or "").strip()
        end = str(s.get("end") or start).strip()
        if not title or not start:
            continue
        events.append(
            CuratableEvent(
                source_type="schedule",
                source_id=f"{title}:{start}",
                seed_key=f"ai:schedule:{title}:{start}",
                title=title,
                category_hint="학사일정",
                body=f"학사일정 기간: {start} ~ {end}",
                writer="학사일정",
                date_str=start,
                internal_path=None,
                external_url=None,
            )
        )
    return events


async def _load_evaluated_keys(session: Optional[AsyncSession]) -> Set[str]:
    if session is None:
        return set()
    try:
        rows = (
            await session.execute(
                select(CommunityBotLog.seed_key)
                .where(CommunityBotLog.persona_code == OFFICIAL_AI_BOT_CODE)
                .where(CommunityBotLog.action_type.in_(("ai_post", "ai_eval")))
            )
        ).scalars().all()
        return {str(k) for k in rows if k}
    except Exception as exc:
        logger.warning(f"[AI_CURATOR] load_evaluated_keys failed ({type(exc).__name__})")
        return set()


async def _load_recent_ai_titles(session: Optional[AsyncSession], now_kst: datetime) -> List[str]:
    if session is None:
        return []
    cutoff = now_kst - timedelta(hours=72)
    try:
        rows = (
            await session.execute(
                select(CommunityBotLog.title)
                .where(CommunityBotLog.persona_code == OFFICIAL_AI_BOT_CODE)
                .where(CommunityBotLog.action_type == "ai_post")
                .where(CommunityBotLog.created_at >= cutoff)
                .order_by(CommunityBotLog.created_at.desc())
                .limit(10)
            )
        ).scalars().all()
        return [str(t) for t in rows if t]
    except Exception:
        return []


async def _count_today_ai_posts(session: Optional[AsyncSession], now_kst: datetime) -> int:
    if session is None:
        return 0
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    start_of_day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        cnt = (
            await session.execute(
                select(func.count(CommunityBotLog.id))
                .where(CommunityBotLog.persona_code == OFFICIAL_AI_BOT_CODE)
                .where(CommunityBotLog.action_type == "ai_post")
                .where(CommunityBotLog.created_at >= start_of_day)
            )
        ).scalar_one()
        return int(cnt or 0)
    except Exception:
        return 0


async def _last_ai_post_time(session: Optional[AsyncSession]) -> Optional[datetime]:
    if session is None:
        return None
    try:
        dt = (
            await session.execute(
                select(CommunityBotLog.created_at)
                .where(CommunityBotLog.persona_code == OFFICIAL_AI_BOT_CODE)
                .where(CommunityBotLog.action_type == "ai_post")
                .order_by(CommunityBotLog.created_at.desc())
                .limit(1)
            )
        ).scalars().first()
        if dt is None:
            return None
        return dt.astimezone(KST) if dt.tzinfo else dt.replace(tzinfo=KST)
    except Exception:
        return None


async def _safe_log(session: Optional[AsyncSession], row: CommunityBotLog) -> None:
    if session is None:
        return
    try:
        session.add(row)
        await session.commit()
    except Exception as exc:
        logger.warning(f"[AI_CURATOR] log write skipped ({type(exc).__name__})")
        try:
            await session.rollback()
        except Exception:
            pass


async def evaluate_event_value(
    event: CuratableEvent,
    recent_ai_titles: Sequence[str],
    now_kst: datetime,
    llm_fn: ChatLLMFn = default_chat_llm,
) -> Optional[Dict[str, Any]]:
    local = now_kst.astimezone(KST) if now_kst.tzinfo else now_kst.replace(tzinfo=KST)
    recent_block = "\n".join(f"- {t}" for t in recent_ai_titles[:8]) if recent_ai_titles else "- 없음"
    user_prompt = (
        f"[현재 시각]\n- {local.strftime('%Y-%m-%d %H:%M KST')}\n\n"
        f"[최근 발행한 횃불이 AI 글]\n{recent_block}\n\n"
        f"[평가 대상 이벤트]\n"
        f"- 출처: {event.source_type} ({event.writer}, {event.date_str})\n"
        f"- 분류: {event.category_hint}\n"
        f"- 제목: {event.title}\n"
        f"- 내용 발췌: {event.body[:600]}\n"
    )
    try:
        raw = await llm_fn(EVAL_SYSTEM_PROMPT, user_prompt, 0.2)
    except Exception as exc:
        logger.warning(f"[AI_CURATOR] eval llm failed ({type(exc).__name__})")
        return None

    parsed = _parse_json_obj(raw)
    if not parsed:
        return None

    target_scope = _clamp_int(parsed.get("target_scope"), 0, 30)
    urgency = _clamp_int(parsed.get("urgency"), 0, 30)
    student_benefit = _clamp_int(parsed.get("student_benefit"), 0, 25)
    novelty = _clamp_int(parsed.get("novelty"), 0, 15)
    total = target_scope + urgency + student_benefit + novelty
    category = str(parsed.get("category") or "정보게시판").strip()
    if category not in ALLOWED_CATEGORIES:
        category = "정보게시판"

    return {
        "target_scope": target_scope,
        "urgency": urgency,
        "student_benefit": student_benefit,
        "novelty": novelty,
        "total": total,
        "decision": _decision_from_score(total),
        "category": category,
        "reason": str(parsed.get("reason") or "").strip()[:180],
        "rag_query": str(parsed.get("rag_query") or "").strip()[:160],
    }


async def compose_ai_post(
    event: CuratableEvent,
    evaluation: Dict[str, Any],
    verified_fact: Optional[str] = None,
    llm_fn: ChatLLMFn = default_chat_llm,
) -> Optional[Dict[str, str]]:
    fact_block = verified_fact.strip() if verified_fact and verified_fact.strip() else "별도 RAG 조회 없음 (원문 범위 안에서만 작성)"
    user_prompt = (
        f"[권장 카테고리]\n- {evaluation['category']}\n\n"
        f"[원문 이벤트]\n"
        f"- 출처: {event.writer} ({event.date_str})\n"
        f"- 제목: {event.title}\n"
        f"- 본문 발췌: {event.body[:800]}\n\n"
        f"[확인된 공식 팩트]\n- {fact_block}\n"
    )
    try:
        raw = await llm_fn(COMPOSE_SYSTEM_PROMPT, user_prompt, 0.3)
    except Exception as exc:
        logger.warning(f"[AI_CURATOR] compose llm failed ({type(exc).__name__})")
        return None

    parsed = _parse_json_obj(raw)
    if not parsed:
        return None

    category = str(parsed.get("category") or evaluation["category"]).strip()
    if category not in ALLOWED_CATEGORIES:
        category = evaluation["category"]
    title = str(parsed.get("title") or "").strip()[:60]
    body = str(parsed.get("content") or "").strip()
    if not title or len(body) < 40:
        return None
    if _PROFANITY_RE.search(f"{title}\n{body}") or _NONEXISTENT_FACILITY_RE.search(f"{title}\n{body}"):
        return None

    ref_block = build_reference_block(event)
    full_content = f"{body}\n\n{ref_block}" if ref_block else body
    return {"category": category, "title": title, "content": full_content}


async def run_ai_curation_cycle(
    session: Optional[AsyncSession],
    now_kst: Optional[datetime] = None,
    *,
    portal_client: Optional[PortalCommunityClient] = None,
    llm_fn: ChatLLMFn = default_chat_llm,
    rag_fn: Optional[RagLookupFn] = lookup_inu_fact,
    dry_run: Optional[bool] = None,
    force: bool = False,
) -> Dict[str, Any]:
    local = now_kst or datetime.now(KST)
    local = local.astimezone(KST) if local.tzinfo else local.replace(tzinfo=KST)
    is_dry = settings.COMMUNITY_BOT_DRY_RUN if dry_run is None else dry_run

    if not force and not (8 <= local.hour < 22):
        return {"status": "skipped_quiet_hours"}

    client = portal_client or PortalCommunityClient()
    if not force:
        flags = await client.get_feature_flags()
        if not flags.get("aiPostEnabled", False):
            return {"status": "skipped_feature_flag_disabled"}
        today_count = await _count_today_ai_posts(session, local)
        if today_count >= DAILY_AI_POST_LIMIT:
            return {"status": "skipped_daily_limit", "today": today_count}

    events = await collect_curatable_events(local)
    evaluated_keys = await _load_evaluated_keys(session)
    candidates = [e for e in events if e.seed_key not in evaluated_keys]
    if not candidates:
        return {"status": "skipped_no_new_events"}

    recent_titles = await _load_recent_ai_titles(session, local)
    last_post_dt = await _last_ai_post_time(session)
    evaluated_summary: List[Dict[str, Any]] = []

    for event in candidates[:MAX_EVAL_PER_CYCLE]:
        evaluation = await evaluate_event_value(event, recent_titles, local, llm_fn=llm_fn)
        if evaluation is None:
            continue

        total = int(evaluation["total"])
        decision = str(evaluation["decision"])
        evaluated_summary.append({"seed_key": event.seed_key, "score": total, "decision": decision, "reason": evaluation["reason"]})

        if decision == "SKIP":
            await _safe_log(
                session,
                CommunityBotLog(
                    action_type="ai_eval",
                    persona_code=OFFICIAL_AI_BOT_CODE,
                    seed_type="SKIP",
                    seed_key=event.seed_key,
                    title=event.title[:255],
                    content=f"score={total} {evaluation['reason']}",
                    dry_run=is_dry,
                    created_at=local,
                ),
            )
            continue

        if not force and last_post_dt is not None and total < URGENT_BYPASS_SCORE:
            elapsed_min = (local - last_post_dt).total_seconds() / 60.0
            if elapsed_min < MIN_AI_POST_GAP_MINUTES:
                return {
                    "status": "skipped_min_gap",
                    "elapsed_minutes": round(elapsed_min, 1),
                    "evaluated": evaluated_summary,
                }

        verified_fact: Optional[str] = None
        if rag_fn is not None and evaluation.get("rag_query"):
            verified_fact = await rag_fn(evaluation["rag_query"])

        composed = await compose_ai_post(event, evaluation, verified_fact=verified_fact, llm_fn=llm_fn)
        if composed is None:
            continue

        created_post_id: Optional[int] = None
        if not is_dry:
            created_post_id = await client.create_post(
                persona_code=OFFICIAL_AI_BOT_CODE,
                category=composed["category"],
                title=composed["title"],
                content=composed["content"],
                anonymous=False,
            )
            if created_post_id is None:
                return {"status": "publish_failed", "seed_key": event.seed_key, "evaluated": evaluated_summary}

        await _safe_log(
            session,
            CommunityBotLog(
                action_type="ai_post",
                persona_code=OFFICIAL_AI_BOT_CODE,
                seed_type=decision,
                seed_key=event.seed_key,
                created_post_id=created_post_id,
                title=composed["title"][:255],
                content=composed["content"],
                dry_run=is_dry,
                created_at=local,
            ),
        )
        logger.info(
            f"[AI_CURATOR] published dry_run={is_dry} force={force} decision={decision} "
            f"score={total} postId={created_post_id} key={event.seed_key}"
        )
        return {
            "status": "ok",
            "dry_run": is_dry,
            "decision": decision,
            "score": total,
            "reason": evaluation["reason"],
            "seed_key": event.seed_key,
            "post_id": created_post_id,
            "category": composed["category"],
            "title": composed["title"],
            "evaluated": evaluated_summary,
        }

    return {"status": "skipped_low_score", "evaluated": evaluated_summary}
