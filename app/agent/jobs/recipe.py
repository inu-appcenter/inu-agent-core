"""
예약 작업 레시피: "매일 8시에 장학 공지 새 글 있으면 알려줘"를 서버가 혼자 다시 할 수 있게 정돈한 도구 호출 목록.

- 대화 중 성공한 도구 호출(이번 턴)에서 만든다. 날짜 인자는 {{today}} 같은 자리표시로 바꾼다.
- 공개 정보 조회 도구(JOB_SAFE_TOOLS)만 쓸 수 있다. 목록 밖 도구가 있으면 저장하지 않는다.
- 인팁 서버 AgentReminder(targetTool="AGENT_RECIPE")의 toolParamsJson에 그대로 저장된다.
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from app.agent.dates import today_kst

RECIPE_VERSION = 1
TARGET_TOOL = "AGENT_RECIPE"
MAX_STEPS = 4
MAX_JOBS_PER_MEMBER = 5
MAX_RUNS_PER_DAY = 24

# 혼자 도는 실행에서 부를 수 있는 공개 조회 도구(학생 토큰·변경 작업 없음)
JOB_SAFE_TOOLS = frozenset({
    "search_notices",            # 공지 검색
    "search_knowledge",          # 학칙·학사 자료 검색
    "lookup_campus_sites",       # 학교 사이트 목록
    "read_site_guide",           # 사이트 안내
    "campus_web_fetch",          # 학교 페이지 읽기(서버에서 가져옴)
    "library_reading_rooms_status",
    "api_getCafeteriaMenu", "api_getMenu", "api_cafeterias_getMenu",   # 학식
    "api_getBusArrivals",                                              # 버스
    "api_getWeather",
    "api_getScheduleByMonth",                                          # 학사일정
    "api_getDepartmentNotices", "api_getDepartmentNoticeDetail",
    "api_getCouncilNotices", "api_getCouncilNoticeDetail", "api_getNoticeDetail",
})

# 레시피에 남기는 search_notices 인자(경로 기억의 notice:boards|keywords 일반화와 같은 기준)
_NOTICE_KEEP = ("keywords", "boards", "read_top", "max_results")
_PLACEHOLDER_RE = re.compile(r"\{\{(today|yesterday|this_week|tomorrow)(?::(compact))?\}\}")


class RecipeStep(BaseModel):
    tool: str
    args: Dict[str, Any] = Field(default_factory=dict)


class RecipeCondition(BaseModel):
    type: Literal["always", "new_items", "nonempty", "llm_check"] = "new_items"
    key: str = "url"
    question: str = ""


class RecipeSummary(BaseModel):
    style: Literal["list", "text"] = "list"
    max_items: int = Field(default=3, ge=1, le=10)


class Recipe(BaseModel):
    version: int = RECIPE_VERSION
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
    return [s.tool for s in recipe.steps if s.tool not in JOB_SAFE_TOOLS]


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
    return RecipeStep(tool=tool, args=generalize_value(dict(args), today))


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
        if name not in JOB_SAFE_TOOLS:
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


def build_recipe(goal: str, steps: List[RecipeStep], condition: str = "new_items",
                 condition_question: str = "") -> Recipe:
    key = "url"
    cond = RecipeCondition(type=condition if condition in ("always", "new_items", "nonempty", "llm_check") else "new_items",
                           key=key, question=condition_question[:200])
    return validate_recipe(Recipe(goal=goal, steps=steps, condition=cond).model_dump())


def describe_condition(c: RecipeCondition) -> str:
    return {
        "always": "매번 알림",
        "new_items": "처음 보는 글이 있을 때만",
        "nonempty": "결과가 있을 때만",
        "llm_check": f"조건이 맞을 때만: {c.question}" if c.question else "조건이 맞을 때만",
    }[c.type]


def describe_steps(recipe: Recipe) -> str:
    labels = {
        "search_notices": "공지 검색",
        "search_knowledge": "학칙·학사 자료 검색",
        "campus_web_fetch": "학교 페이지 읽기",
        "api_getBusArrivals": "버스 도착 정보",
        "api_getWeather": "날씨",
        "api_getScheduleByMonth": "학사일정",
        "library_reading_rooms_status": "도서관 열람실",
    }
    parts = []
    for s in recipe.steps:
        label = labels.get(s.tool) or ("학식" if "enu" in s.tool else s.tool)
        kws = s.args.get("keywords") or s.args.get("queries")
        if isinstance(kws, list) and kws:
            label += f"({', '.join(map(str, kws[:4]))})"
        parts.append(label)
    return " → ".join(parts)
