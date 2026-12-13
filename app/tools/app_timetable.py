"""
앱 시간표 한 번에 조회: 시간표 목록 → 고를 시간표 → 상세(과목) 를 한 도구 호출로 끝낸다.

앱 API는 목록(/api/timetables)에 과목이 없고 상세(/api/timetables/{id})를 따로 불러야 한다.
모델에게 두 번 부르게 하면 대표 시간표(isPrimary)를 잘못 고르거나 상세 조회를 빼먹는다.
"""
from typing import Any, Dict, List, Optional

from app.tools.base import BaseTool

TERM_ORDER = {"FIRST": 1, "SUMMER": 2, "SECOND": 3, "WINTER": 4}
TERM_NAMES = {"FIRST": "1학기", "SUMMER": "여름학기", "SECOND": "2학기", "WINTER": "겨울학기"}
DAY_NAMES = {
    "MONDAY": "월", "TUESDAY": "화", "WEDNESDAY": "수", "THURSDAY": "목",
    "FRIDAY": "금", "SATURDAY": "토", "SUNDAY": "일",
}


def _unwrap(res: Any) -> Any:
    if isinstance(res, dict) and "data" in res and len(res) <= 3:
        return res["data"]
    return res


def _as_list(res: Any) -> List[Dict[str, Any]]:
    res = _unwrap(res)
    if isinstance(res, dict):
        for key in ("records", "items", "content", "contents"):
            if isinstance(res.get(key), list):
                res = res[key]
                break
    return [r for r in res if isinstance(r, dict)] if isinstance(res, list) else []


def _semester_key(t: Dict[str, Any]) -> tuple:
    try:
        year = int(t.get("year") or 0)
    except (TypeError, ValueError):
        year = 0
    return year, TERM_ORDER.get(str(t.get("term") or "").upper(), 0)


def pick_timetable(timetables: List[Dict[str, Any]], timetable_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """id가 주어지면 그것, 아니면 가장 최근 학기의 대표 시간표(없으면 그 학기 첫 시간표)."""
    if not timetables:
        return None
    if timetable_id is not None:
        for t in timetables:
            if str(t.get("id")) == str(timetable_id):
                return t
        return None
    latest = max(_semester_key(t) for t in timetables)
    same = [t for t in timetables if _semester_key(t) == latest]
    return next((t for t in same if t.get("isPrimary")), same[0])


def _meetings(meetings: Any) -> List[str]:
    out = []
    for m in meetings or []:
        if not isinstance(m, dict):
            continue
        day = DAY_NAMES.get(str(m.get("day") or "").upper(), m.get("day") or "")
        time = f"{m.get('startTime') or ''}-{m.get('endTime') or ''}".strip("-")
        where = m.get("location") or m.get("classroom") or ""
        out.append(" ".join(x for x in (day, time, where) if x))
    return out


def compact_detail(detail: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    courses, customs = [], []
    for item in _as_list(detail):
        memo = item.get("memo")
        course = item.get("course")
        custom = item.get("customSchedule")
        if isinstance(course, dict):
            row = {
                "title": course.get("title") or course.get("courseTitle"),
                "professor": course.get("professor"),
                "credit": course.get("credit"),
                "subjectNumber": course.get("subjectNumber"),
                "meetings": _meetings(course.get("meetings")),
                "memo": memo,
            }
            courses.append({k: v for k, v in row.items() if v not in (None, "", [])})
        elif isinstance(custom, dict):
            row = {"title": custom.get("title"), "meetings": _meetings(custom.get("meetings")), "memo": memo or custom.get("memo")}
            customs.append({k: v for k, v in row.items() if v not in (None, "", [])})
    return {"courses": courses, "customSchedules": customs}


class AppSemesterTimetableTool(BaseTool):
    """앱(인팁)에 저장된 학생 시간표의 과목 전체를 한 번에 가져온다."""

    name = "app_semester_timetable"
    description = (
        "학생이 앱(인팁)에 저장한 학기 시간표의 과목 전체(과목명·교수·학점·요일·시간·강의실)를 한 번에 조회합니다. "
        "year·term을 주면 그 학기, 비우면 가장 최근 학기의 대표 시간표를 씁니다. "
        "학기 전체 수강 과목·시간표 질문에 먼저 쓰세요(특정 날짜 수업만 물으면 api_timetable)."
    )

    def __init__(self, list_tool: BaseTool, detail_tool: BaseTool):
        self.list_tool = list_tool
        self.detail_tool = detail_tool
        self.category = getattr(list_tool, "category", "TIMETABLE") or "TIMETABLE"
        self.requires_auth = True
        self.parameters_schema = {
            "type": "object",
            "properties": {
                "year": {"type": "integer", "description": "학년도 (예: 2026). term과 함께 주거나 둘 다 비웁니다."},
                "term": {"type": "string", "enum": list(TERM_ORDER), "description": "학기: FIRST(1학기), SUMMER, SECOND(2학기), WINTER"},
                "timeTableId": {"type": "integer", "description": "특정 시간표 id(다른 시간표를 보고 싶을 때만)"},
            },
            "required": [],
        }

    @property
    def input_schema(self) -> Dict[str, Any]:
        return self.parameters_schema

    def get_schema(self) -> Dict[str, Any]:
        return {"type": "function", "function": {"name": self.name, "description": self.description, "parameters": self.parameters_schema}}

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Any:
        args = arguments or {}
        year, term = args.get("year"), str(args.get("term") or "").upper() or None
        list_args = {"year": year, "term": term} if year and term in TERM_ORDER else {}

        listed = await self.list_tool.execute(list_args, context)
        if isinstance(listed, dict) and "error" in listed:
            return listed
        timetables = _as_list(listed)
        chosen = pick_timetable(timetables, args.get("timeTableId"))
        if chosen is None:
            when = f"{year}년 {TERM_NAMES.get(term, term)} " if list_args else ""
            return {"totalCount": 0, "notice": f"결과 없음: 앱에 저장된 {when}시간표가 없습니다."}

        detail = await self.detail_tool.execute({"timeTableId": chosen.get("id")}, context)
        if isinstance(detail, dict) and "error" in detail:
            return detail
        body = compact_detail(detail)
        if not body["courses"] and not body["customSchedules"]:
            return {"totalCount": 0, "notice": f"결과 없음: 시간표 '{chosen.get('timeTableName')}'에 과목이 없습니다."}

        semester = f"{chosen.get('year')}년 {TERM_NAMES.get(str(chosen.get('term') or '').upper(), chosen.get('term'))}"
        others = [
            {"timeTableId": t.get("id"), "name": t.get("timeTableName"), "semester": f"{t.get('year')} {t.get('term')}"}
            for t in timetables if t is not chosen
        ]
        result = {
            "timetable": {
                "timeTableId": chosen.get("id"),
                "name": chosen.get("timeTableName"),
                "semester": semester,
                "isPrimary": bool(chosen.get("isPrimary")),
            },
            "courseCount": len(body["courses"]),
            "courses": body["courses"],
        }
        if body["customSchedules"]:
            result["customSchedules"] = body["customSchedules"]
        if others:
            result["otherTimetables"] = others[:10]
        return result
