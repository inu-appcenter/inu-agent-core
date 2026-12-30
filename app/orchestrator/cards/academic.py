"""
학적·성적·시간표·LMS·인증 SDUI 카드 빌더
"""
from datetime import datetime, timedelta, timezone
import html
import re
from typing import Any, List, Optional

from app.llm.schemas import (
    CardLink,
    ComponentCard,
    GenerativeCard,
    ListCard,
    ListItem,
)


def strip_html(value: Any) -> str:
    text = html.unescape(str(value or ""))
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def build_portal_auth_card() -> ComponentCard:
    """포털 계정 연동 안내 카드 - 포털, 이러닝(LMS), 도서관 공통 1회 연동"""
    return ComponentCard(
        type="PORTAL_AUTH_REQUIRED",
        title="포털 계정 연동이 필요해요",
        data={},
        link=CardLink(label="포털 계정 연동하기", route="/mypage"),
    )


def build_lms_auth_card() -> ComponentCard:
    """이러닝(LMS) 및 포털 공통 계정 연동 카드"""
    return build_portal_auth_card()


def build_academic_fetch_failed_card(data: Optional[Any] = None) -> ComponentCard:
    """연동된 포털 계정의 일시적 학적 조회 실패 카드"""
    msg = (data.get("message") if isinstance(data, dict) else str(data or "")) or "포털 또는 ERP 응답을 확인하지 못했습니다."
    return ComponentCard(
        type="ACADEMIC_FETCH_FAILED",
        title="연동된 포털에서 학적 정보를 가져오지 못했어요",
        data={"message": msg},
        link=CardLink(label="포털 상태 확인", route="/mypage"),
    )


def build_grade_card(data: Optional[Any] = None) -> Optional[ListCard]:
    if not data or not isinstance(data, dict):
        return None

    items: List[ListItem] = []
    target_yy = data.get("targetYear", "")
    target_tm = data.get("targetSemester", "")
    crs_grades = [c for c in (data.get("courseGrades") or []) if isinstance(c, dict)]
    sem_grades = data.get("semesterGrades") or []

    target_courses = [
        c for c in crs_grades
        if (not target_yy or c.get("year") == target_yy)
        and (not target_tm or c.get("semester") == target_tm)
    ]
    display_courses = target_courses or sorted(
        crs_grades,
        key=lambda c: (str(c.get("year") or ""), str(c.get("semester") or "")),
        reverse=True,
    )[:5]

    for cg in display_courses[:5]:
        if isinstance(cg, dict):
            c_name = cg.get("courseName") or "과목"
            sem_nm = cg.get("semesterName") or ""
            credits = cg.get("credits") or "0"
            grade = cg.get("grade") or "미공시"
            score = cg.get("score") or ""
            sub_parts = [p for p in (sem_nm, f"{credits}학점", f"평점 {score}" if score else "") if p]
            items.append(ListItem(title=str(c_name), subtitle=" · ".join(sub_parts), tag=str(grade)[:6]))

    if not items and sem_grades:
        for sg in reversed(sem_grades[-4:]):
            if isinstance(sg, dict):
                items.append(
                    ListItem(
                        title=str(sg.get("semesterName") or "학기 성적"),
                        subtitle=f"취득 {sg.get('acquiredCredits', '0')}학점 · 평점 {sg.get('averageScore', '-')}",
                        tag=str(sg.get("averageScore") or "-"),
                    )
                )

    if not items:
        return None
    return ListCard(
        title="📊 학기별·과목별 성적 조회 결과",
        items=items,
        footer_text="인천대학교 포털 종합정보시스템(ERP) 공식 성적 데이터입니다.",
    )


def build_timetable_card(data: Optional[Any] = None, is_app: bool = True) -> Optional[ListCard]:
    items: List[ListItem] = []
    raw_items = data if isinstance(data, list) else (
        (data.get("items") or data.get("todayClasses") or data.get("courses") or []) if isinstance(data, dict) else []
    )

    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        course = entry.get("course") if isinstance(entry.get("course"), dict) else None
        custom = entry.get("customSchedule") if isinstance(entry.get("customSchedule"), dict) else None
        if course:
            name = course.get("title") or course.get("courseName") or "강의"
            prof = course.get("professor") or ""
            time_list = []
            for m in course.get("meetings") or []:
                if isinstance(m, dict):
                    t_str = f"{m.get('dayOfWeek') or m.get('day') or ''} {m.get('startTime') or ''}~{m.get('endTime') or ''}".strip()
                    room = m.get("room") or m.get("place") or ""
                    if room:
                        t_str += f" ({room})"
                    time_list.append(t_str)
            subtitle = " / ".join(time_list) if time_list else prof
            items.append(ListItem(title=str(name), subtitle=subtitle or (f"교수: {prof}" if prof else "시간표 강의"), tag="강의", link="/timetable"))
        elif custom:
            items.append(ListItem(title=str(custom.get("title") or "커스텀 일정"), subtitle="개인 일정", tag="일정", link="/timetable"))
        else:
            name = entry.get("title") or entry.get("courseName") or entry.get("subject") or entry.get("name")
            if name:
                time_str = entry.get("time") or entry.get("classTime") or entry.get("timeStr") or ""
                room = entry.get("classroom") or entry.get("room") or entry.get("place") or ""
                sub = f"{time_str} ({room})".strip() if room else time_str
                items.append(ListItem(title=str(name), subtitle=sub or "시간표 강의", tag="강의", link="/timetable"))

    if not items:
        items.append(
            ListItem(
                title="등록된 수업이 없습니다",
                subtitle="포털에 등록된 이번 학기 수강신청 내역이 없습니다.",
                tag="안내",
                link=None,
            )
        )

    return ListCard(
        title="🗓️ 나의 수업 시간표",
        items=items[:5],
        footer_text="수강신청 내역은 학교 포털 종합정보시스템(ERP)에서 확인할 수 있습니다.",
    )


def build_lms_card(data: Optional[Any] = None) -> Optional[GenerativeCard]:
    if not data:
        return None
    if isinstance(data, dict) and ("events" in data or "assignments" in data or "courses" in data):
        cleaned_data = dict(data)
        for key in ("events", "assignments"):
            if isinstance(cleaned_data.get(key), list):
                cleaned_data[key] = [
                    {**ev, "formattedtime": strip_html(ev["formattedtime"])} if isinstance(ev, dict) and ev.get("formattedtime") else ev
                    for ev in cleaned_data[key]
                ]
        return ComponentCard(
            type="LMS_ASSIGNMENTS",
            data=cleaned_data,
            link=CardLink(label="이러닝(LMS) 바로가기", route="https://lms.inu.ac.kr"),
        )

    items: List[ListItem] = []
    events: List[Any] = []
    courses: List[Any] = []
    if isinstance(data, list):
        if data and isinstance(data[0], dict) and ("fullname" in data[0] or "shortname" in data[0]) and "timesort" not in data[0]:
            courses = data
        else:
            events = data

    for ev in events[:5]:
        if not isinstance(ev, dict):
            continue
        ev_name = ev.get("name") or ev.get("title") or "과제"
        c_info = ev.get("course")
        c_name = c_info.get("fullname") if isinstance(c_info, dict) else str(c_info or "")
        due = strip_html(ev.get("formattedtime")) if ev.get("formattedtime") else ""
        if not due:
            ts = ev.get("timesort") or ev.get("timestart")
            if isinstance(ts, (int, float)) and ts > 0:
                try:
                    due = datetime.fromtimestamp(ts, tz=timezone(timedelta(hours=9))).strftime("%m월 %d일 %H:%M")
                except (TypeError, ValueError, OverflowError, OSError):
                    due = str(ts)
        if not due:
            due = strip_html(ev.get("timedue") or ev.get("dueDate") or ev.get("date") or "마감 예정")
        sub = f"{c_name} · {due}" if c_name else str(due)
        direct_url = ev.get("url") or (ev.get("action") or {}).get("url") or "https://lms.inu.ac.kr"
        items.append(ListItem(title=str(ev_name), subtitle=sub, tag="과제", link=str(direct_url)))

    if not items and courses:
        for c in courses[:5]:
            if isinstance(c, dict):
                c_id = c.get("id")
                items.append(
                    ListItem(
                        title=str(c.get("fullname") or c.get("name") or "수강 강좌"),
                        subtitle="현재 수강 중인 강좌",
                        tag="강좌",
                        link=f"https://lms.inu.ac.kr/course/view.php?id={c_id}" if c_id else "https://lms.inu.ac.kr",
                    )
                )

    if not items:
        return None
    return ListCard(
        title="📝 이러닝(LMS) 과제 및 일정",
        items=items,
        footer_text="과제 제출 및 온라인 강의 수강은 이러닝 시스템에서 진행할 수 있습니다.",
    )


_ACADEMIC_RECORD_KEYS = (
    "koreanName", "name", "studentName", "korNm",
    "studentId", "stdNo", "entryYear",
    "departmentName", "department", "dept", "major", "deptName",
    "collegeName", "colgNm",
    "acquiredCredits", "totalCredits", "credits",
    "gradeAverage", "gpa", "mrksAvg",
    "enrollmentStatus", "academicStatus",
    "latestEnrollmentChange", "flSchregModGbn",
    "completedSemesterCount", "completedSemesterName", "grade",
    "advisorProfessorName", "advisor", "profNm",
)


def build_academic_card(data: Optional[Any] = None) -> Optional[GenerativeCard]:
    if not data or not isinstance(data, dict):
        return None
    if not any(data.get(k) not in (None, "") for k in _ACADEMIC_RECORD_KEYS):
        return None
    name = data.get("koreanName") or data.get("name") or data.get("studentName") or data.get("korNm") or "학우님"
    student_id = data.get("studentId") or data.get("id") or data.get("stdNo") or (f"{data.get('entryYear')}학번" if data.get("entryYear") else "")
    dept = data.get("departmentName") or data.get("department") or data.get("dept") or data.get("major") or data.get("deptName") or ""
    college = data.get("collegeName") or data.get("colgNm") or ""
    status = data.get("enrollmentStatus") or data.get("status") or data.get("academicStatus") or "재학"
    change = data.get("latestEnrollmentChange") or data.get("flSchregModGbn") or ""
    if change and change in status:
        change = ""
    semester = data.get("completedSemesterCount") or data.get("completedSemesterName") or (f"{data.get('grade')}학년" if data.get("grade") else "")
    credits = data.get("acquiredCredits") or data.get("totalCredits") or data.get("credits") or ""
    gpa = data.get("gradeAverage") or data.get("gpa") or data.get("mrksAvg") or ""
    advisor = data.get("advisorProfessorName") or data.get("advisor") or data.get("profNm") or ""

    normalized_data = {
        **data,
        "koreanName": name, "studentId": student_id, "departmentName": dept, "collegeName": college,
        "enrollmentStatus": status, "latestEnrollmentChange": change, "completedSemesterCount": semester,
        "acquiredCredits": credits, "gradeAverage": gpa, "advisorProfessorName": advisor,
        "name": name, "department": dept, "status": status, "credits": credits,
        "totalCredits": credits, "grade": semester, "advisor": advisor,
    }
    return ComponentCard(
        type="ACADEMIC_INFO",
        title="학적 기본 정보",
        data=normalized_data,
        link=CardLink(label="학적 정보 상세보기", route="/mypage"),
    )
