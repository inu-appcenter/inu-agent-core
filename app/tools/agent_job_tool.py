"""
예약 작업 만들기 도구(schedule_agent_job).

학생이 "매일 8시에 장학 공지 새 글 있으면 알려줘"처럼 말하면 에이전트가 먼저 지금 한 번 확인하고, 이 도구를 부른다.
런타임이 이번 턴에 성공한 도구 호출로 레시피를 만들어 인자(recipe)에 넣고 승인 카드를 띄운다.
승인되면 인팁 서버에 AgentReminder(targetTool="AGENT_RECIPE", toolParamsJson=레시피)로 저장한다.
"""
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.agent.jobs.recipe import (
    DEVICE_SAFE_ACTIONS,
    Recipe,
    RecipeCondition,
    RecipeError,
    RecipeStep,
    is_device_action_safe,
    is_fast_seat_watch_recipe,
    validate_recipe,
)
from app.core.logging import logger
from app.tools.base import BaseTool

SCHEDULE_AGENT_JOB = "schedule_agent_job"
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_CONTINUOUS_WATCH_RE = re.compile(r"계속|매번|반복해서|여러\s*번")
# 예약 의도: 이런 말이 있으면 이 도구를 함께 내놓는다
SCHEDULE_INTENT_RE = re.compile(
    r"(매일|매주|평일|주말마다|아침마다|저녁마다|날마다|\d+\s*(시|분)(에|마다)|정기적으로|주기적으로).{0,40}(알려|확인|체크|챙겨|보내|브리핑|등록)"
    r"|(새\s*(글|공지|과제|성적)|올라오면|생기면|있으면|나오면|바뀌면|뜨면|나면|비면).{0,20}(알려|보내|톡|연락|푸시)"
    r"|(공지|과제|성적|빈자리|취소표|학사).{0,15}(알림|알람|감시|모니터링|브리핑|루틴).{0,10}(설정|등록|걸어|켜|맞춰|해\s*줘|받아|만들)"
    r"|(알림|알람|감시|모니터링|브리핑|루틴|예약\s*작업).{0,10}(설정|등록|걸어|켜|맞춰|해\s*줘|받아|만들)"
)


def resolve_default_repeat(execution_side: str, fast_seat_watch: bool, raw_target_time: str) -> str:
    """실행 위치·좌석 감시 여부·시각 지정 여부에 따라 기본 반복 주기를 결정한다."""
    if execution_side == "DEVICE" or fast_seat_watch or not str(raw_target_time or "").strip():
        return "INTERVAL"
    return "EVERYDAY"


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


class ScheduleAgentJobTool(BaseTool):
    requires_confirmation = True
    # 런타임이 승인 카드를 만들 때 채우는 인자(스키마에는 없다: 모델이 레시피를 직접 쓰지 못하게)
    server_injected_args = ("recipe", "seen_keys")

    def __init__(self):
        self.name = SCHEDULE_AGENT_JOB
        self.category = "AGENT_SELF"
        self.description = (
            "정해진 시각·주기마다 서버 또는 사용자 기기(앱)가 대신 확인하고 조건이 맞을 때만 푸시로 알리는 '범용 감시·루틴'을 만듭니다. "
            "공개 감시·루틴(SERVER): 공지 키워드 새 글 감시, 도서관 열람실 빈자리 1분 주기 감시(library_reading_rooms_status 선행 조회 후 등록), "
            "학식·날씨·버스 정기 알림, 학교 웹페이지 조건 감시. "
            "개인 기기 감시(DEVICE, Zero-Credential, 최소 주기 30분·유저당 활성 최대 5개): executionSide='DEVICE'와 deviceActionId("
            + ", ".join(sorted(DEVICE_SAFE_ACTIONS))
            + ")를 지정해 단말기에서 감시할 수 있습니다. 성적 공개 감시 기본 규칙은 PORTAL_GET_PROVISIONAL_GRADES(확정전 성적조회)입니다. "
            "주의: '~올라오면/생기면/나오면 알려줘' 같은 미래·반복 감시 요청은 말로만 약속하지 말고, 공개 감시(SERVER)는 먼저 조회 도구(search_notices, library_reading_rooms_status 등)를 1회 실행한 뒤 이 도구를 호출하세요(특정 시각이 없으면 repeatType='INTERVAL'). "
            "중요: 사용자가 지금 당장 목록·현황·마감을 보여달라고 한 일회성 조회 요청에는 절대 호출하지 말고 조회 결과만 바로 답하세요(결과가 0건이면 0건이라고 안내). "
            "스터디룸·좌석의 실제 예약/배정 신청은 이 도구가 아니라 도서관 액션 또는 브라우저(browser_open)로 진행하세요. "
            "읽기 전용(QUERY) 작업만 등록할 수 있습니다."
        )
        self.parameters_schema = {
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "작업 목표 한 문장. 예: '포탈에 이번 학기 성적 나오면 알려줘', '힐링존 빈자리 나면 알려줘'"},
                "targetTime": {"type": "string", "description": "실행 시각 HH:mm (INTERVAL일 때는 생략 가능)"},
                "repeatType": {
                    "type": "string",
                    "enum": ["EVERYDAY", "WEEKDAYS", "WEEKLY", "INTERVAL", "ONCE"],
                    "description": "반복(열람실 빈자리 감시는 기본 INTERVAL, 일반 예약은 EVERYDAY). 주기 감시는 INTERVAL, 특정 요일은 WEEKLY, 1회 감시는 ONCE",
                },
                "weekdays": {
                    "type": "array",
                    "items": {"type": "integer", "minimum": 0, "maximum": 6},
                    "description": "WEEKLY일 때 실행 요일 목록 (0=월 .. 6=일)",
                },
                "intervalMinutes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1440,
                    "description": "INTERVAL일 때 확인 주기(분). 도서관 열람실 빈자리 감시는 기본 1분, 일반 공개 감시는 최소 15분, 기기(DEVICE) 감시는 최소 30분",
                },
                "oneShot": {"type": "boolean", "description": "조건이 한 번 충족되면 자동으로 감시를 끝낼지 여부"},
                "ttlDays": {"type": "integer", "minimum": 1, "maximum": 30, "description": "감시 자동 만료 기간(일, 기본 14일, 열람실 빈자리 감시는 1일)"},
                "executionSide": {
                    "type": "string",
                    "enum": ["SERVER", "DEVICE"],
                    "description": "공개 정보는 SERVER, 포털·LMS·개인 도서관은 DEVICE",
                },
                "deviceActionId": {
                    "type": "string",
                    "enum": sorted(DEVICE_SAFE_ACTIONS),
                    "description": "executionSide='DEVICE'일 때 실행할 읽기 전용 액션 ID",
                },
                "condition": {
                    "type": "string",
                    "enum": ["new_items", "nonempty", "always", "llm_check", "count_increase"],
                    "description": "알릴 조건. new_items: 처음 보는 항목, count_increase: 개수 증가(성적 등록 등), nonempty: 결과 있음(빈자리 등), always: 매번, llm_check: AI 조건 판정",
                },
                "conditionQuestion": {"type": "string", "description": "llm_check일 때 판정 질문"},
            },
            "required": ["goal"],
        }

    def get_schema(self) -> Dict[str, Any]:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.parameters_schema}}

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Any:
        execution_side = str(arguments.get("executionSide") or "SERVER").strip().upper()
        if execution_side not in ("SERVER", "DEVICE"):
            execution_side = "SERVER"
        device_action_id = str(arguments.get("deviceActionId") or "").strip().upper()
        raw_recipe = arguments.get("recipe")
        goal_text = str(arguments.get("goal") or "").strip()[:200]
        cond_type = str(arguments.get("condition") or ("count_increase" if "GRADE" in device_action_id else "new_items")).strip()
        if cond_type not in ("always", "new_items", "nonempty", "llm_check", "count_increase"):
            cond_type = "new_items"
        cond_question = str(arguments.get("conditionQuestion") or "").strip()[:200]

        if raw_recipe is None and execution_side == "DEVICE":
            if not is_device_action_safe(device_action_id):
                return {"error": f"지원하지 않거나 변경 작업(MUTATION)인 기기 감시 도구입니다: {device_action_id or '미지정'}"}
            raw_recipe = Recipe(
                execution_side="DEVICE",
                goal=goal_text or f"{device_action_id} 감시",
                steps=[RecipeStep(tool=device_action_id, args={})],
                condition=RecipeCondition(type=cond_type, question=cond_question),
                fallback="none",
            ).model_dump()

        try:
            recipe = validate_recipe(raw_recipe)
        except RecipeError as e:
            return {"error": f"예약 작업을 만들 수 없습니다: {e}"}

        execution_side = recipe.execution_side
        fast_seat_watch = is_fast_seat_watch_recipe(recipe)
        default_repeat = resolve_default_repeat(execution_side, fast_seat_watch, str(arguments.get("targetTime") or ""))
        repeat = str(arguments.get("repeatType") or default_repeat).upper()
        if repeat not in ("EVERYDAY", "WEEKDAYS", "WEEKLY", "INTERVAL", "ONCE"):
            return {"error": f"예약 작업의 반복 주기 '{repeat}'는 지원되지 않습니다."}

        raw_time = str(arguments.get("targetTime") or "").strip()
        if repeat == "INTERVAL" and not raw_time:
            target_time = "00:00"
        else:
            m = _TIME_RE.match(raw_time)
            if not m:
                return {"error": "실행 시각(targetTime)을 HH:mm으로 주세요."}
            target_time = f"{int(m.group(1)):02d}:{m.group(2)}"

        interval_minutes: Optional[int] = None
        if repeat == "INTERVAL":
            raw_interval = arguments.get("intervalMinutes")
            try:
                default_iv = 1 if fast_seat_watch else 60
                iv = int(raw_interval) if raw_interval is not None else default_iv
            except (TypeError, ValueError):
                iv = 1 if fast_seat_watch else 60
            min_iv = 1 if fast_seat_watch else (30 if execution_side == "DEVICE" else 15)
            interval_minutes = max(min_iv, min(1440, iv))

        weekdays: List[int] = []
        if repeat == "WEEKLY":
            raw_days = arguments.get("weekdays")
            if isinstance(raw_days, list):
                weekdays = sorted({int(d) for d in raw_days if isinstance(d, (int, str)) and str(d).isdigit() and 0 <= int(d) <= 6})
            if not weekdays:
                return {"error": "WEEKLY 반복은 weekdays(0=월..6=일)가 필요합니다."}

        if fast_seat_watch and not _CONTINUOUS_WATCH_RE.search(goal_text):
            one_shot = True
        elif arguments.get("oneShot") is not None:
            one_shot = bool(arguments.get("oneShot")) or repeat == "ONCE"
        else:
            one_shot = fast_seat_watch or repeat == "ONCE"
        raw_ttl = arguments.get("ttlDays")
        expires_at: Optional[datetime] = None
        if execution_side == "DEVICE" or repeat == "INTERVAL" or raw_ttl is not None:
            try:
                default_ttl = 1 if fast_seat_watch else 14
                ttl_days = int(raw_ttl) if raw_ttl is not None else default_ttl
            except (TypeError, ValueError):
                ttl_days = 1 if fast_seat_watch else 14
            ttl_days = max(1, min(30, ttl_days))
            expires_at = datetime.now(timezone.utc) + timedelta(days=ttl_days)

        # 자체 에이전트 유저 ID로 자체 agent_jobs 테이블에 직접 저장한다.
        agent_user_id = str(context.get("agent_user_id") or "").strip()
        if not agent_user_id:
            from app.core.jwt_auth import verify_agent_jwt
            agent_user_id = verify_agent_jwt(str(context.get("x_agent_auth") or "")) or ""
        if not agent_user_id:
            return {
                "ok": False,
                "executed": False,
                "error": "AUTH_REQUIRED",
                "message": "예약·감시 작업은 포털 계정 로그인이 필요합니다. (Status: 401)",
                "status_code": 401,
                "auth_required": True,
                "auth_kind": "agent",
            }

        from sqlalchemy import func, select
        from app.db.base import get_sessionmaker, is_db_enabled
        from app.db.models import AgentJob

        if not is_db_enabled():
            return {"error": "예약 작업 저장소가 비활성화되어 있습니다.", "persisted": False}
        sm = get_sessionmaker()
        if sm is None:
            return {"error": "예약 작업 저장소에 연결할 수 없습니다.", "persisted": False}

        async with sm() as session:
            cnt = (
                await session.execute(
                    select(func.count(AgentJob.id)).where(AgentJob.user_id == agent_user_id)
                )
            ).scalar_one()
            if int(cnt or 0) >= 15:
                return {"error": "예약 작업은 최대 15개까지 만들 수 있어요. 안 쓰는 작업을 먼저 지워 주세요."}
            if execution_side == "DEVICE":
                dev_cnt = (
                    await session.execute(
                        select(func.count(AgentJob.id)).where(
                            AgentJob.user_id == agent_user_id,
                            AgentJob.execution_side == "DEVICE",
                            AgentJob.enabled.is_(True),
                        )
                    )
                ).scalar_one()
                if int(dev_cnt or 0) >= 5:
                    return {"error": "활성 기기 감시는 최대 5개까지 등록할 수 있어요. 기존 감시를 끄거나 삭제한 뒤 다시 등록해 주세요."}
            job = AgentJob(
                user_id=agent_user_id,
                title=recipe.goal[:120],
                goal=recipe.goal[:300],
                recipe_json=recipe.model_dump(),
                target_time=target_time,
                repeat_type=repeat,
                execution_side=execution_side,
                interval_minutes=interval_minutes,
                weekdays_json=weekdays,
                one_shot=one_shot,
                expires_at=expires_at,
                enabled=True,
            )
            session.add(job)
            await session.commit()
            await session.refresh(job)
            await _seed_seen(job.to_public_dict(), recipe, arguments.get("seen_keys"))
            return {
                "ok": True,
                "saved": job.to_public_dict(),
                "note": (
                    "기기 감시 작업을 저장했습니다. 앱이 백그라운드 주기 및 포그라운드 복귀 시 단말기에서 확인하며, 민감 원문(점수·학번)은 서버에 저장하지 않습니다."
                    if execution_side == "DEVICE"
                    else "예약 작업을 저장했습니다. 일정과 알림 조건을 짧게 알려 주세요."
                ),
            }
