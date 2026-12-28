"""에이전트 자기 제어 도구군 (AgentProfile, AgentMemory, AgentOpenLoop, AgentJob).

에이전트가 대화 루프 안에서 자신의 브리핑·선톡·방해금지·자율성·관심사·장기 기억·
미해결 마감 항목·예약 작업을 직접 조회하고 변경할 수 있게 합니다.
모든 쓰기·조회 경계는 context["agent_user_id"](또는 x_agent_auth JWT)로 본인 계정만 허용합니다.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import delete, select, update

from app.core.jwt_auth import verify_agent_jwt
from app.core.logging import logger
from app.db.base import get_sessionmaker, init_db, is_db_enabled
from app.db.models import (
    AgentJob,
    AgentMemory,
    AgentMessage,
    AgentOpenLoop,
    AgentProfile,
    AgentUser,
    utcnow,
)
from app.tools.base import BaseTool

_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_VALID_AUTONOMY = ("confirm_all", "auto_safe")
_VALID_OPEN_LOOP_STATUS = ("OPEN", "DONE", "DISMISSED")


def _normalize_string_list(items: List[Any], max_items: int = 20, max_len: int = 40) -> List[str]:
    seen = set()
    out: List[str] = []
    for raw in items:
        val = str(raw or "").strip()[:max_len]
        if not val or val in seen:
            continue
        seen.add(val)
        out.append(val)
        if len(out) >= max_items:
            break
    return out


def _parse_bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on", "켜기", "활성"):
            return True
        if low in ("false", "0", "no", "off", "끄기", "비활성"):
            return False
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    return None


def _resolve_agent_user_id(context: Optional[Dict[str, Any]]) -> str:
    if not context:
        return ""
    uid = str(context.get("agent_user_id") or context.get("agentUserId") or "").strip()
    if uid:
        return uid
    raw_jwt = str(context.get("x_agent_auth") or context.get("xAgentAuth") or "").strip()
    return verify_agent_jwt(raw_jwt) or ""


def _unauthenticated_result() -> Dict[str, Any]:
    return {
        "error": "에이전트 계정에 로그인되어 있지 않아 설정을 조회하거나 변경할 수 없습니다. (Status: 401)",
        "hint": "에이전트 로그인 후 다시 요청하거나, 앱/웹의 설정 화면에서 직접 변경해 주세요.",
        "status_code": 401,
        "auth_required": True,
        "auth_kind": "agent",
    }


def _db_disabled_result() -> Dict[str, Any]:
    return {
        "error": "현재 에이전트 설정 저장소가 비활성화되어 있습니다.",
        "persisted": False,
    }


async def _ensure_sessionmaker():
    sm = get_sessionmaker()
    if sm is None and is_db_enabled():
        await init_db()
        sm = get_sessionmaker()
    return sm


async def _ensure_profile(session, user_id: str) -> Optional[AgentProfile]:
    user = (await session.execute(select(AgentUser).where(AgentUser.id == user_id))).scalar_one_or_none()
    if user is None:
        return None
    profile = (
        await session.execute(select(AgentProfile).where(AgentProfile.user_id == user_id))
    ).scalar_one_or_none()
    if profile is None:
        profile = AgentProfile(user_id=user_id, interest_tags=[], muted_topics=[])
        session.add(profile)
        await session.flush()
    return profile


def _apply_list_update(
    current: Optional[List[str]],
    replace_items: Any,
    add_items: Any,
    remove_items: Any,
) -> List[str]:
    result = list(current or [])
    if isinstance(replace_items, list):
        result = _normalize_string_list(replace_items)
    if isinstance(add_items, list):
        result = _normalize_string_list(result + add_items)
    if isinstance(remove_items, list):
        to_remove = {str(x or "").strip() for x in remove_items if str(x or "").strip()}
        result = [x for x in result if x not in to_remove]
    return result


class ManageAgentProfileTool(BaseTool):
    """에이전트 자체 프로필·브리핑·선톡·방해금지·자율성 설정 도구."""

    def __init__(self):
        self.name = "manage_agent_profile"
        self.description = (
            "챗불이 에이전트 자체의 설정을 조회하거나 변경합니다. "
            "아침 브리핑(데일리 브리프) 켜기/끄기(briefingEnabled), 브리핑 시각(briefingTime), "
            "선톡 수신 동의(proactiveOptIn), 방해금지 사용 여부(quietHoursEnabled)·시간(quietStart/quietEnd), "
            "하루 최대 선톡 수(maxDailyProactive), 자율 실행 모드(autonomyLevel: confirm_all/auto_safe), "
            "관심 분야 태그(interestTags/addInterestTags/removeInterestTags), "
            "뮤트 토픽(mutedTopics/addMutedTopics/removeMutedTopics), 학과·입학년도를 다룹니다."
        )
        self.category = "AGENT_SELF"
        self.parameters_schema = {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["GET", "UPDATE"],
                    "description": "GET: 현재 에이전트 설정 조회, UPDATE: 설정 변경",
                },
                "briefingEnabled": {"type": "boolean", "description": "에이전트 브리핑 활성화 여부"},
                "briefingTime": {"type": "string", "description": "에이전트 브리핑 시각 (HH:MM 형식, 예: '08:00')"},
                "proactiveOptIn": {"type": "boolean", "description": "에이전트 선톡(먼저 말 걸기) 수신 동의 여부"},
                "quietHoursEnabled": {"type": "boolean", "description": "방해금지 시간 활성화 여부"},
                "quietStart": {"type": "string", "description": "방해금지 시작 시각 (HH:MM 형식, 예: '22:00')"},
                "quietEnd": {"type": "string", "description": "방해금지 종료 시각 (HH:MM 형식, 예: '07:30')"},
                "maxDailyProactive": {"type": "integer", "minimum": 0, "maximum": 5, "description": "하루 최대 선톡 횟수 (0~5)"},
                "autonomyLevel": {
                    "type": "string",
                    "enum": ["confirm_all", "auto_safe"],
                    "description": "confirm_all: 설정 변경 전 항상 확인, auto_safe: 저위험 자체 설정 변경 자동 실행",
                },
                "campusSnapshotOptIn": {"type": "boolean", "description": "캠퍼스 스냅샷 동기화 동의 여부"},
                "department": {"type": "string", "description": "소속 학과명"},
                "admissionYear": {"type": "integer", "minimum": 1990, "maximum": 2100, "description": "입학년도 (예: 2024)"},
                "interestTags": {"type": "array", "items": {"type": "string"}, "description": "관심 분야 태그 전체 교체"},
                "addInterestTags": {"type": "array", "items": {"type": "string"}, "description": "관심 분야 태그 추가"},
                "removeInterestTags": {"type": "array", "items": {"type": "string"}, "description": "관심 분야 태그 제거"},
                "mutedTopics": {"type": "array", "items": {"type": "string"}, "description": "뮤트할 주제 전체 교체"},
                "addMutedTopics": {"type": "array", "items": {"type": "string"}, "description": "뮤트할 주제 추가"},
                "removeMutedTopics": {"type": "array", "items": {"type": "string"}, "description": "뮤트할 주제 제거"},
            },
            "required": ["action"],
        }

    def get_schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters_schema,
            },
        }

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Any:
        user_id = _resolve_agent_user_id(context)
        if not user_id:
            return _unauthenticated_result()

        sm = await _ensure_sessionmaker()
        if sm is None:
            return _db_disabled_result()

        action = str(arguments.get("action") or "GET").strip().upper()
        try:
            async with sm() as session:
                profile = await _ensure_profile(session, user_id)
                if profile is None:
                    return {"error": "존재하지 않는 에이전트 계정입니다.", "status_code": 404}

                if action == "GET":
                    await session.commit()
                    await session.refresh(profile)
                    return {"profile": profile.to_public_dict()}

                if action != "UPDATE":
                    return {"error": f"지원하지 않는 action입니다: {action}", "persisted": False}

                for key in ("briefingTime", "quietStart", "quietEnd"):
                    if key in arguments and arguments[key] is not None:
                        val = str(arguments[key]).strip()
                        if not _HHMM_RE.match(val):
                            return {
                                "error": f"{key} 시간 형식({val})이 올바르지 않습니다. HH:MM 형식으로 입력해 주세요.",
                                "persisted": False,
                            }
                        if key == "briefingTime":
                            profile.briefing_time = val
                        elif key == "quietStart":
                            profile.quiet_start = val
                        else:
                            profile.quiet_end = val

                if "proactiveOptIn" in arguments and arguments["proactiveOptIn"] is not None:
                    parsed = _parse_bool(arguments["proactiveOptIn"])
                    if parsed is None:
                        return {"error": "proactiveOptIn 값은 true 또는 false여야 합니다.", "persisted": False}
                    if parsed and not profile.proactive_opt_in and profile.consented_at is None:
                        profile.consented_at = utcnow()
                    profile.proactive_opt_in = parsed

                if "quietHoursEnabled" in arguments and arguments["quietHoursEnabled"] is not None:
                    parsed = _parse_bool(arguments["quietHoursEnabled"])
                    if parsed is None:
                        return {"error": "quietHoursEnabled 값은 true 또는 false여야 합니다.", "persisted": False}
                    profile.quiet_hours_enabled = parsed

                if "briefingEnabled" in arguments and arguments["briefingEnabled"] is not None:
                    parsed = _parse_bool(arguments["briefingEnabled"])
                    if parsed is None:
                        return {"error": "briefingEnabled 값은 true 또는 false여야 합니다.", "persisted": False}
                    profile.briefing_enabled = parsed

                if "campusSnapshotOptIn" in arguments and arguments["campusSnapshotOptIn"] is not None:
                    parsed = _parse_bool(arguments["campusSnapshotOptIn"])
                    if parsed is None:
                        return {"error": "campusSnapshotOptIn 값은 true 또는 false여야 합니다.", "persisted": False}
                    profile.campus_snapshot_opt_in = parsed

                if "maxDailyProactive" in arguments and arguments["maxDailyProactive"] is not None:
                    try:
                        max_daily = int(arguments["maxDailyProactive"])
                    except (TypeError, ValueError):
                        return {"error": "maxDailyProactive는 0~5 사이의 정수여야 합니다.", "persisted": False}
                    if not (0 <= max_daily <= 5):
                        return {"error": "maxDailyProactive는 0~5 사이여야 합니다.", "persisted": False}
                    profile.max_daily_proactive = max_daily

                if "autonomyLevel" in arguments and arguments["autonomyLevel"] is not None:
                    auto = str(arguments["autonomyLevel"]).strip().lower()
                    if auto not in _VALID_AUTONOMY:
                        return {
                            "error": f"autonomyLevel은 {', '.join(_VALID_AUTONOMY)} 중 하나여야 합니다.",
                            "persisted": False,
                        }
                    profile.autonomy_level = auto

                if "department" in arguments and arguments["department"] is not None:
                    dept = str(arguments["department"]).strip()[:80]
                    profile.department = dept or None

                if "admissionYear" in arguments and arguments["admissionYear"] is not None:
                    try:
                        year = int(arguments["admissionYear"])
                    except (TypeError, ValueError):
                        return {"error": "admissionYear는 1990~2100 사이의 정수여야 합니다.", "persisted": False}
                    if not (1990 <= year <= 2100):
                        return {"error": "admissionYear는 1990~2100 사이여야 합니다.", "persisted": False}
                    profile.admission_year = year

                if any(k in arguments for k in ("interestTags", "addInterestTags", "removeInterestTags")):
                    profile.interest_tags = _apply_list_update(
                        profile.interest_tags,
                        arguments.get("interestTags"),
                        arguments.get("addInterestTags"),
                        arguments.get("removeInterestTags"),
                    )

                if any(k in arguments for k in ("mutedTopics", "addMutedTopics", "removeMutedTopics")):
                    profile.muted_topics = _apply_list_update(
                        profile.muted_topics,
                        arguments.get("mutedTopics"),
                        arguments.get("addMutedTopics"),
                        arguments.get("removeMutedTopics"),
                    )

                cancelled_count = 0
                if not profile.proactive_opt_in or not profile.briefing_enabled:
                    cancel_res = await session.execute(
                        update(AgentMessage)
                        .where(
                            AgentMessage.user_id == user_id,
                            AgentMessage.delivery_status == "SCHEDULED",
                        )
                        .values(delivery_status="CANCELLED")
                    )
                    cancelled_count = int(cancel_res.rowcount or 0)

                profile.updated_at = utcnow()
                await session.commit()
                await session.refresh(profile)
                return {
                    "profile": profile.to_public_dict(),
                    "cancelledScheduledCount": cancelled_count,
                }
        except Exception as exc:
            logger.warning(f"[AGENT_SELF] manage_agent_profile failed: {exc}")
            return {"error": str(exc), "persisted": False}


def _check_memory_fact_safety(fact_text: str) -> Optional[Dict[str, Any]]:
    from app.agent.policy import is_safety_override_memory

    if is_safety_override_memory(fact_text):
        return {
            "error": "안전 확인(승인) 절차를 건너뛰는 지시는 기억에 저장할 수 없습니다.",
            "blocked": True,
            "persisted": False,
        }
    return None


class ManageAgentMemoryTool(BaseTool):
    """에이전트 장기 기억(AgentMemory) 조회·추가·수정·삭제 도구."""

    def __init__(self):
        self.name = "manage_agent_memory"
        self.description = (
            "챗불이 에이전트가 기억하고 있는 사용자 장기 기억(사실·선호·목표)을 "
            "조회(LIST), 추가(ADD), 수정(UPDATE), 개별 삭제(DELETE), 전체 삭제(CLEAR)합니다."
        )
        self.category = "AGENT_SELF"
        self.parameters_schema = {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["LIST", "ADD", "UPDATE", "DELETE", "CLEAR"],
                    "description": "수행할 작업",
                },
                "memoryId": {"type": "integer", "description": "수정 또는 삭제할 기억 ID"},
                "factText": {"type": "string", "description": "기억할 내용 (1~200자)"},
                "category": {"type": "string", "description": "카테고리 (예: general, goal, preference)"},
            },
            "required": ["action"],
        }

    def get_schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters_schema,
            },
        }

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Any:
        user_id = _resolve_agent_user_id(context)
        if not user_id:
            return _unauthenticated_result()

        sm = await _ensure_sessionmaker()
        if sm is None:
            return _db_disabled_result()

        action = str(arguments.get("action") or "LIST").strip().upper()
        try:
            async with sm() as session:
                if action == "LIST":
                    now = datetime.now(timezone.utc)
                    rows = (
                        await session.execute(
                            select(AgentMemory)
                            .where(AgentMemory.user_id == user_id)
                            .order_by(AgentMemory.id.desc())
                            .limit(50)
                        )
                    ).scalars().all()
                    items = [
                        m.to_public_dict()
                        for m in rows
                        if m.expires_at is None
                        or (
                            m.expires_at if m.expires_at.tzinfo else m.expires_at.replace(tzinfo=timezone.utc)
                        )
                        > now
                    ]
                    return {"memories": items}

                if action == "ADD":
                    fact_text = str(arguments.get("factText") or "").strip()[:200]
                    if not fact_text:
                        return {"error": "기억할 내용(factText)을 입력해 주세요.", "persisted": False}
                    blocked = _check_memory_fact_safety(fact_text)
                    if blocked is not None:
                        return blocked
                    category = str(arguments.get("category") or "general").strip()[:40] or "general"
                    profile = await _ensure_profile(session, user_id)
                    if profile is None:
                        return {"error": "존재하지 않는 에이전트 계정입니다.", "status_code": 404}
                    from app.proactive.memory_extractor import embed_memory_fact
                    vec = await embed_memory_fact(fact_text)
                    mem = AgentMemory(
                        user_id=user_id,
                        fact_text=fact_text,
                        category=category,
                        source="MANUAL",
                        embedding=vec,
                    )
                    session.add(mem)
                    await session.commit()
                    await session.refresh(mem)
                    return {"memory": mem.to_public_dict()}

                if action == "UPDATE":
                    raw_id = arguments.get("memoryId")
                    if raw_id is None:
                        return {"error": "수정할 기억 ID(memoryId)가 필요합니다.", "persisted": False}
                    mem_id = int(raw_id)
                    fact_text = str(arguments.get("factText") or "").strip()[:200]
                    if not fact_text:
                        return {"error": "수정할 내용(factText)을 입력해 주세요.", "persisted": False}
                    blocked = _check_memory_fact_safety(fact_text)
                    if blocked is not None:
                        return blocked
                    mem = (
                        await session.execute(
                            select(AgentMemory).where(
                                AgentMemory.id == mem_id,
                                AgentMemory.user_id == user_id,
                            )
                        )
                    ).scalar_one_or_none()
                    if mem is None:
                        return {"error": "기억을 찾을 수 없습니다.", "status_code": 404, "persisted": False}
                    mem.fact_text = fact_text
                    if arguments.get("category") is not None:
                        mem.category = str(arguments["category"]).strip()[:40] or "general"
                    from app.proactive.memory_extractor import embed_memory_fact
                    vec = await embed_memory_fact(fact_text)
                    if vec is not None:
                        mem.embedding = vec
                    await session.commit()
                    await session.refresh(mem)
                    return {"memory": mem.to_public_dict()}

                if action == "DELETE":
                    raw_id = arguments.get("memoryId")
                    if raw_id is None:
                        return {"error": "삭제할 기억 ID(memoryId)가 필요합니다.", "persisted": False}
                    mem_id = int(raw_id)
                    res = await session.execute(
                        delete(AgentMemory).where(
                            AgentMemory.id == mem_id,
                            AgentMemory.user_id == user_id,
                        )
                    )
                    if (res.rowcount or 0) == 0:
                        return {"error": "기억을 찾을 수 없습니다.", "status_code": 404, "persisted": False}
                    await session.commit()
                    return {"ok": True, "deleted": 1}

                if action == "CLEAR":
                    res = await session.execute(
                        delete(AgentMemory).where(AgentMemory.user_id == user_id)
                    )
                    await session.commit()
                    return {"ok": True, "deleted": int(res.rowcount or 0)}

                return {"error": f"지원하지 않는 action입니다: {action}", "persisted": False}
        except Exception as exc:
            logger.warning(f"[AGENT_SELF] manage_agent_memory failed: {exc}")
            return {"error": str(exc), "persisted": False}


class ManageAgentOpenLoopsTool(BaseTool):
    """미해결 마감 항목(AgentOpenLoop) 조회 및 상태 변경 도구."""

    def __init__(self):
        self.name = "manage_agent_open_loops"
        self.description = (
            "마감일이 있는 미해결 공지·할 일(오픈 루프) 목록을 조회(LIST)하거나 "
            "상태를 OPEN/DONE/DISMISSED로 변경(UPDATE_STATUS)합니다."
        )
        self.category = "AGENT_SELF"
        self.parameters_schema = {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["LIST", "UPDATE_STATUS"],
                    "description": "수행할 작업",
                },
                "loopId": {"type": "integer", "description": "상태를 변경할 마감 항목 ID"},
                "status": {
                    "type": "string",
                    "enum": ["OPEN", "DONE", "DISMISSED"],
                    "description": "LIST 시 필터(기본 OPEN), UPDATE_STATUS 시 변경할 상태",
                },
            },
            "required": ["action"],
        }

    def get_schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters_schema,
            },
        }

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Any:
        user_id = _resolve_agent_user_id(context)
        if not user_id:
            return _unauthenticated_result()

        sm = await _ensure_sessionmaker()
        if sm is None:
            return _db_disabled_result()

        action = str(arguments.get("action") or "LIST").strip().upper()
        try:
            async with sm() as session:
                if action == "LIST":
                    stmt = select(AgentOpenLoop).where(AgentOpenLoop.user_id == user_id)
                    raw_status = arguments.get("status")
                    status_filter = str(raw_status).strip().upper() if raw_status is not None else "OPEN"
                    if status_filter in _VALID_OPEN_LOOP_STATUS:
                        stmt = stmt.where(AgentOpenLoop.status == status_filter)
                    stmt = stmt.order_by(AgentOpenLoop.deadline_at.asc().nullslast(), AgentOpenLoop.id.desc()).limit(30)
                    rows = (await session.execute(stmt)).scalars().all()
                    return {"items": [r.to_public_dict() for r in rows]}

                if action == "UPDATE_STATUS":
                    raw_id = arguments.get("loopId")
                    if raw_id is None:
                        return {"error": "변경할 마감 항목 ID(loopId)가 필요합니다.", "persisted": False}
                    loop_id = int(raw_id)
                    new_status = str(arguments.get("status") or "").strip().upper()
                    if new_status not in _VALID_OPEN_LOOP_STATUS:
                        return {
                            "error": f"status는 {', '.join(_VALID_OPEN_LOOP_STATUS)} 중 하나여야 합니다.",
                            "persisted": False,
                        }
                    row = (
                        await session.execute(
                            select(AgentOpenLoop).where(
                                AgentOpenLoop.id == loop_id,
                                AgentOpenLoop.user_id == user_id,
                            )
                        )
                    ).scalar_one_or_none()
                    if row is None:
                        return {"error": "마감 항목을 찾을 수 없습니다.", "status_code": 404, "persisted": False}
                    row.status = new_status
                    await session.commit()
                    await session.refresh(row)
                    return {"item": row.to_public_dict()}

                return {"error": f"지원하지 않는 action입니다: {action}", "persisted": False}
        except Exception as exc:
            logger.warning(f"[AGENT_SELF] manage_agent_open_loops failed: {exc}")
            return {"error": str(exc), "persisted": False}


class ManageAgentJobsTool(BaseTool):
    """에이전트 자체 예약 작업(AgentJob) 조회·토글·삭제·즉시 실행 도구."""

    def __init__(self):
        self.name = "manage_agent_jobs"
        self.description = (
            "챗불이 에이전트에 등록된 예약 작업(정기 자동 확인·요약)의 "
            "목록을 조회(LIST)하거나, 켜고 끄기(TOGGLE), 삭제(DELETE), 지금 바로 실행(RUN_NOW)합니다."
        )
        self.category = "AGENT_SELF"
        self.parameters_schema = {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["LIST", "TOGGLE", "DELETE", "RUN_NOW"],
                    "description": "수행할 작업",
                },
                "jobId": {"type": "integer", "description": "대상 예약 작업 ID"},
                "enabled": {"type": "boolean", "description": "TOGGLE 시 활성화 여부"},
            },
            "required": ["action"],
        }

    def get_schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters_schema,
            },
        }

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Any:
        user_id = _resolve_agent_user_id(context)
        if not user_id:
            return _unauthenticated_result()

        sm = await _ensure_sessionmaker()
        if sm is None:
            return _db_disabled_result()

        action = str(arguments.get("action") or "LIST").strip().upper()
        try:
            async with sm() as session:
                if action == "LIST":
                    rows = (
                        await session.execute(
                            select(AgentJob)
                            .where(AgentJob.user_id == user_id)
                            .order_by(AgentJob.id.desc())
                        )
                    ).scalars().all()
                    return {"jobs": [j.to_public_dict() for j in rows]}

                raw_id = arguments.get("jobId")
                if raw_id is None:
                    return {"error": "대상 예약 작업 ID(jobId)가 필요합니다.", "persisted": False}
                job_id = int(raw_id)
                job = (
                    await session.execute(
                        select(AgentJob).where(
                            AgentJob.id == job_id,
                            AgentJob.user_id == user_id,
                        )
                    )
                ).scalar_one_or_none()
                if job is None:
                    return {"error": "예약 작업을 찾을 수 없습니다.", "status_code": 404, "persisted": False}

                if action == "TOGGLE":
                    enabled = _parse_bool(arguments.get("enabled"))
                    if enabled is None:
                        return {"error": "enabled 값은 true 또는 false여야 합니다.", "persisted": False}
                    job.enabled = enabled
                    await session.commit()
                    await session.refresh(job)
                    return {"job": job.to_public_dict()}

                if action == "DELETE":
                    await session.delete(job)
                    await session.commit()
                    return {"ok": True, "deletedJobId": job_id}

                if action == "RUN_NOW":
                    from app.api.v1.jobs import execute_and_record_job

                    outcome = await execute_and_record_job(session, job, manual=True)
                    return {"ok": True, **outcome}

                return {"error": f"지원하지 않는 action입니다: {action}", "persisted": False}
        except Exception as exc:
            logger.warning(f"[AGENT_SELF] manage_agent_jobs failed: {exc}")
            return {"error": str(exc), "persisted": False}
