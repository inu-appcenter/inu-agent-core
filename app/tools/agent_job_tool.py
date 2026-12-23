"""
예약 작업 만들기 도구(schedule_agent_job).

학생이 "매일 8시에 장학 공지 새 글 있으면 알려줘"처럼 말하면 에이전트가 먼저 지금 한 번 확인하고, 이 도구를 부른다.
런타임이 이번 턴에 성공한 도구 호출로 레시피를 만들어 인자(recipe)에 넣고 승인 카드를 띄운다.
승인되면 인팁 서버에 AgentReminder(targetTool="AGENT_RECIPE", toolParamsJson=레시피)로 저장한다.
"""
import json
import re
from typing import Any, Dict, Optional

import httpx

from app.agent.jobs.recipe import MAX_JOBS_PER_MEMBER, TARGET_TOOL, RecipeError, validate_recipe
from app.core.config import settings
from app.core.logging import logger
from app.tools.base import BaseTool
from app.tools.notification_tools import _extract_clean_token

SCHEDULE_AGENT_JOB = "schedule_agent_job"
JOB_ROUTE = "/mypage/notification/daily-brief?tab=agent"
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
# 예약 의도: 이런 말이 있으면 이 도구를 함께 내놓는다
SCHEDULE_INTENT_RE = re.compile(
    r"(매일|매주|평일|주말마다|아침마다|저녁마다|날마다|\d+\s*시(에|마다)|정기적으로|주기적으로).{0,40}(알려|확인|체크|챙겨|보내)"
    r"|(새\s*(글|공지)|올라오면|생기면|있으면).{0,15}알려"
)


async def _seed_seen(saved: Any, recipe: Any, keys: Any) -> None:
    """등록 시점에 승인 카드에서 본 항목을 기준선으로 남긴다(new_items 작업만)."""
    rid = saved.get("id") if isinstance(saved, dict) else None
    if rid is None or recipe.condition.type != "new_items":
        return
    from app.agent.jobs.store import job_state_store
    try:
        await job_state_store.seed_baseline(str(rid), [str(k) for k in (keys or []) if k])
    except Exception as e:
        logger.warning(f"ScheduleAgentJobTool seed failed: {e}")

# 기존 알림이 같은 일을 더 잘하는 레시피(말투가 아니라 레시피 모양으로 판정한다)
# - 학교 공지 키워드: 인팁 서버가 공지를 수집해 저장하는 즉시 보낸다(NoticeEventListener → KeywordService)
# - 좌석: campus_seat_sniper_and_watch가 계속 지켜본다(예약 작업은 1시간에 한 번만 본다)
# - 학식·날씨·버스·학사일정을 매번: 기존 루틴·데일리 브리프가 모델 없이 보낸다
_KEYWORD_ALERT_BOARDS = {"전체", "학사", "학점교류", "일반", "장학금", "등록금", "교육시험", "봉사",
                         "장학", "근로", "행사", "모집", "공지", "공지사항"}
_ROUTINE_ROUTES = {("GET", "/api/cafeterias"), ("GET", "/api/weathers"), ("GET", "/api/buses/arrivals")}
_BRIEF_ROUTES = {("GET", "/api/schedules")}

ALERT_TOOL_NOTES = {
    "action_notice_keyword": "학교 공지 키워드 알림은 action_notice_keyword(action=ADD)로 등록하세요. 공지가 올라오는 즉시 오므로 답에 '정해진 시각이 아니라 올라오는 즉시 알려 드려요'를 한 줄 넣으세요.",
    "campus_seat_sniper_and_watch": "좌석·스터디룸 빈자리 알림은 campus_seat_sniper_and_watch로 등록하세요(계속 지켜보다가 바로 알림).",
    "action_manage_reminder": "학식·날씨·버스를 정해진 시각에 매번 보내는 알림은 action_manage_reminder(루틴)로 만드세요.",
    "action_daily_brief": "학사일정 아침 요약은 action_daily_brief(데일리 브리프)로 켜거나 시각을 바꾸세요.",
}


def _step_route(step: Any) -> tuple:
    r = getattr(step, "route", None)
    return tuple(r) if r else ()


def alert_tool_for_recipe(recipe: Any) -> Optional[str]:
    """레시피가 기존 알림 하나로 같은 일을 할 수 있으면 그 도구 이름, 아니면 None(예약 작업으로 둔다).

    판단 조건(llm_check)이 있거나 여러 단계인 레시피는 기존 알림이 대신할 수 없으므로 예약 작업으로 남는다.
    """
    steps = list(getattr(recipe, "steps", None) or [])
    cond = getattr(getattr(recipe, "condition", None), "type", "")
    if len(steps) != 1 or cond == "llm_check":
        return None
    step = steps[0]
    if step.tool == "search_notices" and cond == "new_items":
        boards = step.args.get("boards") or ["전체"]
        boards = [boards] if isinstance(boards, str) else boards
        if step.args.get("keywords") and all(str(b) in _KEYWORD_ALERT_BOARDS for b in boards):
            return "action_notice_keyword"
        return None
    if step.tool == "library_reading_rooms_status":
        return "campus_seat_sniper_and_watch"
    if cond == "always" and _step_route(step) in _ROUTINE_ROUTES:
        return "action_manage_reminder"
    if cond == "always" and _step_route(step) in _BRIEF_ROUTES:
        return "action_daily_brief"
    return None


class ScheduleAgentJobTool(BaseTool):
    requires_confirmation = True
    # 런타임이 승인 카드를 만들 때 채우는 인자(스키마에는 없다: 모델이 레시피를 직접 쓰지 못하게)
    server_injected_args = ("recipe", "seen_keys")

    def __init__(self):
        self.name = SCHEDULE_AGENT_JOB
        self.category = "REMINDER"
        self.description = (
            "정해진 시각마다 서버가 대신 확인하고 조건이 맞을 때만 푸시로 알리는 '예약 작업'을 만듭니다. "
            "기존 알림이 못 하는 일에만 씁니다: 공지 게시판이 아닌 학교 웹페이지 감시, '나한테 해당되는 것만' 같은 AI 판단 조건, "
            "여러 정보 조합이나 정기 요약, 키워드 알림이 다루지 않는 게시판(총학생회 공지 등). "
            "다른 요청은 기존 도구로: 학교·학과 공지 키워드가 올라오면 → action_notice_keyword(즉시 발송), "
            "도서관 자리·스터디룸 나면 → campus_seat_sniper_and_watch, 학식·날씨·버스를 정해진 시각에 매번 → action_manage_reminder, "
            "오늘 일정·시간표 아침 요약 → action_daily_brief. "
            "반드시 먼저 공개 조회 도구(search_notices 등)로 지금 한 번 확인해 결과를 보여 준 뒤 부르세요. "
            "서버가 이번에 성공한 조회를 그대로 다시 실행하므로 확인 방법은 따로 적지 않습니다. "
            "포털 성적·개인 기록 확인은 아직 예약할 수 없습니다."
        )
        self.parameters_schema = {
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "작업 목표 한 문장. 예: '장학 공지 중 새 글이 있으면 알려줘'"},
                "targetTime": {"type": "string", "description": "실행 시각 HH:mm (예: '08:00')"},
                "repeatType": {"type": "string", "enum": ["EVERYDAY", "WEEKDAYS"], "description": "반복(기본 EVERYDAY)"},
                "condition": {
                    "type": "string", "enum": ["new_items", "nonempty", "always", "llm_check"],
                    "description": "알릴 조건. new_items: 처음 보는 글만(기본), nonempty: 결과가 있으면, always: 매번, llm_check: conditionQuestion이 '예'일 때",
                },
                "conditionQuestion": {"type": "string", "description": "llm_check일 때 판정 질문"},
            },
            "required": ["goal", "targetTime"],
        }

    def get_schema(self) -> Dict[str, Any]:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.parameters_schema}}

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Any:
        try:
            recipe = validate_recipe(arguments.get("recipe"))
        except RecipeError as e:
            return {"error": f"예약 작업을 만들 수 없습니다: {e}"}
        target_time = str(arguments.get("targetTime") or "").strip()
        m = _TIME_RE.match(target_time)
        if not m:
            return {"error": "실행 시각(targetTime)을 HH:mm으로 주세요."}
        target_time = f"{int(m.group(1)):02d}:{m.group(2)}"
        repeat = str(arguments.get("repeatType") or "EVERYDAY").upper()
        if repeat not in ("EVERYDAY", "WEEKDAYS"):
            return {
                "error": f"예약 작업의 반복 주기 '{repeat}'는 지원되지 않습니다.",
                "note": "예약 작업은 '매일(EVERYDAY)'과 '평일(WEEKDAYS)'만 지원합니다. 특정 요일(예: 매주 월요일)이나 1회성 예약은 지원되지 않음을 솔직히 안내하고, 매일 또는 평일로 대신 설정할지 물어보세요.",
            }

        # 자체 에이전트 유저 ID가 있으면 inu-portal-server 대신 자체 agent_jobs 테이블에 저장한다.
        agent_user_id = str(context.get("agent_user_id") or "").strip()
        if not agent_user_id:
            from app.core.jwt_auth import verify_agent_jwt
            agent_user_id = verify_agent_jwt(str(context.get("x_agent_auth") or "")) or ""
        if agent_user_id:
            from sqlalchemy import func, select
            from app.db.base import get_sessionmaker, is_db_enabled
            from app.db.models import AgentJob

            if is_db_enabled():
                sm = get_sessionmaker()
                if sm is not None:
                    async with sm() as session:
                        cnt = (
                            await session.execute(
                                select(func.count(AgentJob.id)).where(AgentJob.user_id == agent_user_id)
                            )
                        ).scalar_one()
                        if int(cnt or 0) >= 15:
                            return {"error": "예약 작업은 최대 15개까지 만들 수 있어요. 안 쓰는 작업을 먼저 지워 주세요."}
                        job = AgentJob(
                            user_id=agent_user_id,
                            title=recipe.goal[:120],
                            goal=recipe.goal[:300],
                            recipe_json=recipe.model_dump(),
                            target_time=target_time,
                            repeat_type=repeat,
                            enabled=True,
                        )
                        session.add(job)
                        await session.commit()
                        await session.refresh(job)
                        await _seed_seen(job.to_public_dict(), recipe, arguments.get("seen_keys"))
                        return {
                            "ok": True,
                            "saved": job.to_public_dict(),
                            "note": "예약 작업을 저장했습니다. 일정과 알림 조건을 짧게 알려 주세요.",
                        }

        token = _extract_clean_token(context)
        if not token:
            return {"error": "예약 작업은 INTIP 계정 로그인이 필요합니다. (Status: 401)", "auth_required": True}
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "User-Agent": "inu-agent-core/0.1.0", "Auth": token, "Authorization": f"Bearer {token}"}
        base = settings.INU_PORTAL_SERVER_URL.rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                listed = await client.get(f"{base}/api/agent/reminders", headers=headers)
                if listed.status_code < 400:
                    rows = listed.json()
                    rows = rows.get("data", rows) if isinstance(rows, dict) else rows
                    mine = [r for r in rows or [] if isinstance(r, dict) and r.get("targetTool") == TARGET_TOOL]
                    if len(mine) >= MAX_JOBS_PER_MEMBER:
                        return {"error": f"예약 작업은 최대 {MAX_JOBS_PER_MEMBER}개까지 만들 수 있어요. 안 쓰는 작업을 먼저 지워 주세요."}
                payload = {
                    "title": recipe.goal[:40],
                    "targetTime": target_time,
                    "repeatType": repeat,
                    "targetTool": TARGET_TOOL,
                    "toolParamsJson": json.dumps(recipe.model_dump(), ensure_ascii=False),
                    "route": JOB_ROUTE,
                }
                res = await client.post(f"{base}/api/agent/reminders", json=payload, headers=headers)
                if res.status_code >= 400:
                    return {"error": f"예약 작업 저장 실패 (Status: {res.status_code})"}
                data = res.json()
                saved = data.get("data", data) if isinstance(data, dict) else data
                await _seed_seen(saved, recipe, arguments.get("seen_keys"))
                return {"ok": True, "saved": data.get("data", data) if isinstance(data, dict) else data,
                        "note": "예약 작업을 저장했습니다. 일정과 알림 조건을 짧게 알려 주세요."}
        except Exception as e:
            logger.warning(f"ScheduleAgentJobTool failed: {e}")
            return {"error": f"예약 작업 저장 실패 ({type(e).__name__})"}
