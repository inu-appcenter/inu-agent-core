"""
예약 작업 레시피: "매일 8시에 장학 공지 새 글 있으면 알려줘"를 서버가 혼자 다시 할 수 있게 정돈한 도구 호출 목록.

- 대화 중 성공한 도구 호출(이번 턴)에서 만든다. 날짜 인자는 {{today}} 같은 자리표시로 바꾼다.
- 공개 정보 조회 도구(JOB_SAFE_NAMED_TOOLS, JOB_SAFE_ROUTES)만 쓸 수 있다. 목록 밖 도구가 있으면 저장하지 않는다.
- 인팁 서버 AgentReminder(targetTool="AGENT_RECIPE")의 toolParamsJson에 그대로 저장된다.
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta
from typing import Any, Dict, List, Literal, Optional, Sequence

from pydantic import BaseModel, Field, field_validator

from app.agent.dates import today_kst

RECIPE_VERSION = 1
TARGET_TOOL = "AGENT_RECIPE"
MAX_STEPS = 4
MAX_JOBS_PER_MEMBER = 5
MAX_RUNS_PER_DAY = 24

# 단말기(DEVICE) 감시에서 허용되는 읽기 전용(QUERY) 액션 화이트리스트.
# MUTATION(예약/반납/신청 등) 도구는 여기에 절대 포함하지 않는다.
DEVICE_SAFE_ACTIONS = frozenset({
    "PORTAL_GET_PROVISIONAL_GRADES",
    "PORTAL_GET_COURSE_EVAL_STATUS",
    "PORTAL_GET_GRADUATION_PROGRESS",
    "PORTAL_GET_ATTENDANCE_APPEALS",
    "PORTAL_GET_DORM_APPLICATION",
    "PORTAL_GET_SEMESTER_GRADES",
    "PORTAL_GET_GRADE_REPORT",
    "PORTAL_GET_SCHOLARSHIP",
    "PORTAL_GET_TUITION",
    "PORTAL_GET_STUDENT_TIMETABLE",
    "PORTAL_GET_DORMITORY_STUDENT_INFO",
    "LMS_GET_UPCOMING_ASSIGNMENTS",
    "LMS_GET_COURSES",
    "LIB_GET_MY_SEAT",
    "LIB_GET_MY_STUDY_ROOMS",
})


def is_device_action_safe(name: str) -> bool:
    return (name or "").strip().upper() in DEVICE_SAFE_ACTIONS


# 혼자 도는 실행에서 부를 수 있는 공개 조회 도구(학생 토큰·변경 작업 없음)
# 에이전트 내장 도구: 이름으로 허용한다(tests/test_agent_jobs.py가 레지스트리·실행기에 있는지 확인한다)
JOB_SAFE_NAMED_TOOLS = frozenset({
    "search_notices",            # 공지 검색
    "search_knowledge",          # 학칙·학사 자료 검색
    "lookup_campus_sites",       # 학교 사이트 목록
    "read_site_guide",           # 사이트 안내
    "campus_web_fetch",          # 학교 페이지 읽기(서버에서 가져옴)
    "library_reading_rooms_status",
    "api_cafeteria",
    "api_bus",
    "api_weather",
    "api_schedule",
    "api_notice",
    "api_directory",
    "api_course_offerings",
    "api_get_course_options",
    "api_club_list",
    "api_lost_property",
    "api_unified_search",
})
# 인팁 앱 API 도구(OpenApiTool): 이름은 명세에서 자동으로 지어져 바뀔 수 있으므로 메서드+경로로 허용한다
JOB_SAFE_ROUTES = frozenset({
    ("GET", "/api/cafeterias"),                    # 학식
    ("GET", "/api/buses/arrivals"),                # 버스
    ("GET", "/api/weathers"),
    ("GET", "/api/schedules"),                     # 학사일정
    ("GET", "/api/notices"),                       # 학교 공지 목록
    ("GET", "/api/notices/{id}"),
    ("GET", "/api/notices/school-department"),     # 학교 학과 공지
    ("GET", "/api/notices/department"),
    ("GET", "/api/notices/department/{id}"),
    ("GET", "/api/councilNotices"),                # 총학생회 공지
    ("GET", "/api/councilNotices/{councilNoticeId}"),
})


def tool_route(tool: Any) -> Optional[tuple]:
    method, path = getattr(tool, "method", None), getattr(tool, "path", None)
    if isinstance(method, str) and isinstance(path, str):
        return method.upper(), path
    return None


def _registry_tool(name: str) -> Any:
    from app.tools.registry import tool_registry
    t = tool_registry.get_tool(name)
    return t if t is not None and t.name == name else None


def is_job_safe(name: str, route: Optional[Sequence[str]] = None) -> bool:
    """이름 도구는 목록으로, 앱 API 도구는 (레시피에 저장된 경로 또는 레지스트리 도구의) 메서드+경로로 판정한다."""
    if name in JOB_SAFE_NAMED_TOOLS:
        return True
    if route and tuple(route) in JOB_SAFE_ROUTES:
        return True
    r = tool_route(_registry_tool(name))
    return r is not None and r in JOB_SAFE_ROUTES


def resolve_tool(name: str, route: Optional[Sequence[str]] = None) -> Any:
    """실행할 레지스트리 도구. 이름이 바뀌었으면 같은 메서드+경로의 도구를 찾는다."""
    t = _registry_tool(name)
    if t is not None and (tool_route(t) is None or tool_route(t) in JOB_SAFE_ROUTES or name in JOB_SAFE_NAMED_TOOLS):
        if not route or tool_route(t) in (None, tuple(route)):
            return t
    if route and tuple(route) in JOB_SAFE_ROUTES:
        from app.tools.registry import tool_registry
        for cand in tool_registry.list_tools():
            if tool_route(cand) == tuple(route):
                return cand
    return t


# 레시피에 남기는 search_notices 인자(경로 기억의 notice:boards|keywords 일반화와 같은 기준)
_NOTICE_KEEP = ("keywords", "boards", "read_top", "max_results")
_PLACEHOLDER_RE = re.compile(r"\{\{(today|yesterday|this_week|tomorrow)(?::(compact))?\}\}")


class RecipeStep(BaseModel):
    tool: str
    args: Dict[str, Any] = Field(default_factory=dict)
    route: Optional[List[str]] = None  # 앱 API 도구의 [메서드, 경로]: 이름이 바뀌어도 같은 API를 찾는다


class RecipeCondition(BaseModel):
    type: Literal["always", "new_items", "nonempty", "llm_check", "count_increase"] = "new_items"
    key: str = "url"
    question: str = ""


class RecipeSummary(BaseModel):
    style: Literal["list", "text"] = "list"
    max_items: int = Field(default=3, ge=1, le=10)


class Recipe(BaseModel):
    version: int = RECIPE_VERSION
    execution_side: Literal["SERVER", "DEVICE"] = "SERVER"
    goal: str
    steps: List[RecipeStep]
    condition: RecipeCondition = Field(default_factory=RecipeCondition)
    summary: RecipeSummary = Field(default_factory=RecipeSummary)
    fallback: Literal["agent", "none"] = "agent"

    @field_validator("goal")
    @classmethod
    def _goal(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("goal이 비어 있습니다")
        return v[:200]


class RecipeError(ValueError):
    pass


def unsafe_tools(recipe: Recipe) -> List[str]:
    if recipe.execution_side == "DEVICE":
        return [s.tool for s in recipe.steps if not is_device_action_safe(s.tool)]
    return [s.tool for s in recipe.steps if not is_job_safe(s.tool, s.route)]


def validate_recipe(raw: Any) -> Recipe:
    """저장·실행 전에 확인한다. 허용 목록 밖 도구나 빈 단계는 거부한다."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception as e:
            raise RecipeError(f"레시피 JSON을 읽지 못했습니다: {e}") from e
    try:
        recipe = Recipe.model_validate(raw)
    except Exception as e:
        raise RecipeError(f"레시피 모양이 맞지 않습니다: {e}") from e
    if not recipe.steps:
        raise RecipeError("실행할 단계가 없습니다")
    if len(recipe.steps) > MAX_STEPS:
        raise RecipeError(f"단계는 최대 {MAX_STEPS}개입니다")
    bad = unsafe_tools(recipe)
    if bad:
        raise RecipeError(f"예약 작업에서 쓸 수 없는 도구입니다: {', '.join(bad)}")
    return recipe


# --------------------------------------------------------------------------- 자리표시
def _dates(today: date) -> Dict[str, date]:
    return {
        "today": today,
        "yesterday": today - timedelta(days=1),
        "tomorrow": today + timedelta(days=1),
        "this_week": today - timedelta(days=today.weekday()),
    }


def generalize_value(value: Any, today: Optional[date] = None) -> Any:
    """대화한 날의 날짜 값을 자리표시로 바꾼다(YYYY-MM-DD, YYYYMMDD)."""
    if isinstance(value, dict):
        return {k: generalize_value(v, today) for k, v in value.items()}
    if isinstance(value, list):
        return [generalize_value(v, today) for v in value]
    if not isinstance(value, str):
        return value
    out = value
    for name, d in _dates(today or today_kst()).items():
        out = out.replace(d.isoformat(), "{{%s}}" % name)
        out = re.sub(r"(?<!\d)%s(?!\d)" % d.strftime("%Y%m%d"), "{{%s:compact}}" % name, out)
    return out


def fill_placeholders(value: Any, today: Optional[date] = None) -> Any:
    if isinstance(value, dict):
        return {k: fill_placeholders(v, today) for k, v in value.items()}
    if isinstance(value, list):
        return [fill_placeholders(v, today) for v in value]
    if not isinstance(value, str):
        return value
    ds = _dates(today or today_kst())

    def sub(m: re.Match) -> str:
        d = ds[m.group(1)]
        return d.strftime("%Y%m%d") if m.group(2) == "compact" else d.isoformat()

    return _PLACEHOLDER_RE.sub(sub, value)


def generalize_step(tool: str, args: Dict[str, Any], today: Optional[date] = None) -> RecipeStep:
    if tool == "search_notices":
        args = {k: args[k] for k in _NOTICE_KEEP if k in args}
    r = tool_route(_registry_tool(tool))
    return RecipeStep(tool=tool, args=generalize_value(dict(args), today), route=list(r) if r else None)


# --------------------------------------------------------------------------- 대화에서 만들기
def successful_calls(messages: List[Dict[str, Any]]) -> List[RecipeStep]:
    """이번 턴의 도구 호출 가운데 결과가 오류가 아니었던 것(순서 유지, 같은 호출은 한 번)."""
    calls: Dict[str, tuple] = {}
    order: List[str] = []
    for m in messages:
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "")
            raw = fn.get("arguments") or "{}"
            try:
                args = raw if isinstance(raw, dict) else json.loads(raw)
            except Exception:
                args = {}
            calls[str(tc.get("id"))] = (name, args if isinstance(args, dict) else {})
        if m.get("role") == "tool":
            cid = str(m.get("tool_call_id"))
            if cid in calls and not _is_error(str(m.get("content") or "")):
                order.append(cid)
    steps: List[RecipeStep] = []
    seen = set()
    for cid in order:
        name, args = calls[cid]
        if not is_job_safe(name):
            continue
        step = generalize_step(name, args)
        sig = json.dumps(step.model_dump(), sort_keys=True, ensure_ascii=False)
        if sig not in seen:
            seen.add(sig)
            steps.append(step)
    return steps[:MAX_STEPS]


def _is_error(content: str) -> bool:
    head = content.lstrip()[:200]
    return head.startswith('{"error"') or '"error":' in head[:40]


def is_fast_seat_watch_recipe(recipe: Recipe) -> bool:
    """도서관 열람실 빈자리 감시처럼 1분 주기로 실행해야 하는 서버 레시피인지 판별한다."""
    return (
        recipe.execution_side == "SERVER"
        and recipe.condition.type != "always"
        and any(s.tool == "library_reading_rooms_status" for s in recipe.steps)
    )


def build_recipe(goal: str, steps: List[RecipeStep], condition: str = "new_items",
                 condition_question: str = "") -> Recipe:
    allowed_conds = ("always", "new_items", "nonempty", "llm_check", "count_increase")
    cond_type: Literal["always", "new_items", "nonempty", "llm_check", "count_increase"] = (
        condition if condition in allowed_conds else "new_items"
    )
    key = "url"
    normalized_steps: List[RecipeStep] = []
    has_seat_watch = False
    for s in steps:
        if s.tool == "library_reading_rooms_status" and cond_type != "always":
            has_seat_watch = True
            new_args = dict(s.args or {})
            new_args["only_available"] = True
            normalized_steps.append(RecipeStep(tool=s.tool, args=new_args, route=s.route))
        else:
            normalized_steps.append(s)
    if has_seat_watch and cond_type in ("new_items", "nonempty"):
        cond_type = "nonempty"
        key = "id"
    cond = RecipeCondition(type=cond_type, key=key, question=condition_question[:200])
    return validate_recipe(Recipe(goal=goal, steps=normalized_steps, condition=cond).model_dump())


def describe_condition(c: RecipeCondition) -> str:
    return {
        "always": "매번 알림",
        "new_items": "처음 보는 글이 있을 때만",
        "nonempty": "결과가 있을 때만",
        "llm_check": f"조건이 맞을 때만: {c.question}" if c.question else "조건이 맞을 때만",
        "count_increase": "항목 수가 늘어났을 때만",
    }[c.type]


def describe_steps(recipe: Recipe) -> str:
    labels = {
        "search_notices": "공지 검색",
        "search_knowledge": "학칙·학사 자료 검색",
        "campus_web_fetch": "학교 페이지 읽기",
        "api_getBusArrivals": "버스 도착 정보",
        "api_getWeather": "날씨",
        "api_getScheduleByMonth": "학사일정",
        "api_cafeteria": "학식",
        "api_bus": "버스 도착 정보",
        "api_weather": "날씨",
        "api_schedule": "학사일정",
        "api_notice": "공지",
        "api_directory": "교내 연락처",
        "api_course_offerings": "개설 강의",
        "api_get_course_options": "개설 강의 옵션",
        "api_club_list": "동아리 목록",
        "api_lost_property": "분실물",
        "api_unified_search": "통합 검색",
        "library_reading_rooms_status": "도서관 열람실",
        "PORTAL_GET_PROVISIONAL_GRADES": "포털 확정전 성적 조회",
        "PORTAL_GET_SEMESTER_GRADES": "포털 학기 성적 조회",
        "PORTAL_GET_GRADE_REPORT": "포털 성적표 조회",
        "PORTAL_GET_COURSE_EVAL_STATUS": "포털 강의평가 현황",
        "PORTAL_GET_GRADUATION_PROGRESS": "포털 졸업진도 조회",
        "PORTAL_GET_SCHOLARSHIP": "포털 장학 조회",
        "PORTAL_GET_TUITION": "포털 등록금 조회",
        "PORTAL_GET_STUDENT_TIMETABLE": "포털 시간표 조회",
        "PORTAL_GET_ATTENDANCE_APPEALS": "포털 출결 이의신청",
        "PORTAL_GET_DORM_APPLICATION": "기숙사 신청 현황",
        "PORTAL_GET_DORMITORY_STUDENT_INFO": "기숙사 사생 정보",
        "LMS_GET_UPCOMING_ASSIGNMENTS": "이러닝 마감 과제 조회",
        "LMS_GET_COURSES": "이러닝 수강 강좌 조회",
        "LIB_GET_MY_SEAT": "도서관 내 좌석 조회",
        "LIB_GET_MY_STUDY_ROOMS": "도서관 내 스터디룸 조회",
    }
    parts = []
    for s in recipe.steps:
        label = labels.get(s.tool) or ("학식" if "enu" in s.tool else s.tool)
        kws = s.args.get("keywords") or s.args.get("queries")
        if isinstance(kws, list) and kws:
            label += f"({', '.join(map(str, kws[:4]))})"
        parts.append(label)
    return " → ".join(parts)
