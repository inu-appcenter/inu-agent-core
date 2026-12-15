"""
Card Synthesizer Module
Synthesizes rich Universal SDUI Cards (ListCard, MetricCard, StatusCard, ActionCard)
based on executed tool data or domain intents.
"""
import html
import re
from typing import Optional, Dict, Any, List
from datetime import datetime, timezone, timedelta
from app.llm.schemas import (
    GenerativeCard,
    ListCard,
    ListItem,
    MetricCard,
    MetricCardItem,
    StatusCard,
    CardBadge,
    ComponentCard,
    CardLink,
)
from app.core.logging import logger


class CardSynthesizer:
    @classmethod
    def synthesize_for_domain(
        cls,
        domain: str,
        tool_name: str = "",
        data: Optional[Any] = None,
        query: str = "",
        is_app: bool = True,
    ) -> Optional[GenerativeCard]:
        """
        Synthesize an SDUI card based on tool execution data or domain context.
        """
        domain = domain.upper()

        # Handle MCP remote tools returning auth required components
        if isinstance(data, dict):
            ui_comp = data.get("uiComponent")
            if isinstance(ui_comp, dict):
                ui_type = ui_comp.get("type")
                if ui_type == "AUTH_REQUIRED":
                    link_obj = ui_comp.get("link") or {}
                    return ComponentCard(
                        type="AUTH_REQUIRED",
                        title=ui_comp.get("title") or "로그인이 필요한 서비스예요",
                        data=ui_comp.get("data") or {},
                        link=CardLink(
                            label=link_obj.get("label", "로그인하기"),
                            route=link_obj.get("route", "/login"),
                        ),
                    )
                elif ui_type == "PORTAL_AUTH_REQUIRED":
                    return cls._build_portal_auth_card()
                elif ui_type == "LMS_AUTH_REQUIRED":
                    return cls._build_lms_auth_card()

            # Universal HTTP 401 Unauthorized handling across all tools
            if data.get("status_code") == 401 or data.get("auth_required") or "401" in str(data.get("error", "")):
                is_intip = (
                    domain == "INTIP"
                    or data.get("auth_kind") == "intip"
                    or "INTIP" in str(data.get("error", ""))
                    or "인팁" in str(data.get("error", ""))
                )
                if is_intip:
                    return ComponentCard(
                        type="AUTH_REQUIRED",
                        title="인팁 계정 로그인이 필요해요",
                        data={
                            "message": (
                                "알림·예약·빈자리 감시 기능을 사용하려면 설정 › 연동에서 인팁 계정에 로그인해 주세요."
                                if not is_app
                                else "알림·예약·빈자리 감시 기능을 사용하려면 인팁 계정에 로그인해 주세요."
                            ),
                            "authKind": "intip",
                        },
                        link=CardLink(
                            label="인팁 로그인하기",
                            route="/settings" if not is_app else "/login",
                        ),
                    )
                return ComponentCard(
                    type="AUTH_REQUIRED",
                    title="로그인이 필요한 서비스예요",
                    data={"message": "해당 학사/강의 정보를 조회하려면 로그인이 필요합니다."},
                    link=CardLink(
                        label="로그인하기",
                        route="/login",
                    ),
                )

        # Handle universal AUTH_REQUIRED sentinel across all domains (including TIMETABLE, DORM, LIBRARY, STARINU, PORTAL, LMS)
        if data == "AUTH_REQUIRED" or (isinstance(data, dict) and data.get("auth_required")):
            if domain == "LMS":
                return cls._build_lms_auth_card()
            return cls._build_portal_auth_card()

        if domain == "BUS":
            return cls._build_bus_card(data)
        elif domain == "CAFETERIA":
            return cls._build_cafeteria_card(data, query=query)
        elif domain == "TIMETABLE":
            return cls._build_timetable_card(data, is_app=is_app)
        elif domain == "GRADE":
            return cls._build_grade_card(data)
        elif domain == "NOTICE":
            return cls._build_notice_card(data, query=query)
        elif domain == "SCHEDULE":
            return cls._build_schedule_card(data)
        elif domain == "LMS":
            if data == "AUTH_REQUIRED" or (isinstance(data, dict) and data.get("auth_required")):
                return cls._build_lms_auth_card()
            return cls._build_lms_card(data)
        elif domain == "DIRECTORY":
            return cls._build_directory_card(data)
        elif domain == "WEATHER":
            return cls._build_weather_card(data)
        elif domain == "LIBRARY":
            return cls._build_library_card(data)
        elif domain in ["PORTAL", "ACADEMIC"]:
            if data == "FETCH_FAILED" or (isinstance(data, dict) and data.get("status") == "FETCH_FAILED"):
                return cls._build_academic_fetch_failed_card(data)
            if data == "AUTH_REQUIRED" or (isinstance(data, dict) and data.get("auth_required")) or not data:
                return cls._build_portal_auth_card()
            return cls._build_academic_card(data)
        elif domain in ["CAMPUS_WATCH", "WATCH", "LOCAL_WATCH"]:
            return cls._build_campus_watch_card(data)
        elif domain in ["INU_AI_KNOWLEDGE", "INU_AI", "CITATION"]:
            return cls._build_inuchat_citation_card(data)
        elif domain in ["REMINDER", "NOTIFICATION"] or "reminder" in tool_name.lower():
            return cls._build_reminder_card(data)
        elif domain in ["DAILY_BRIEF", "BRIEF"] or "daily_brief" in tool_name.lower():
            return cls._build_daily_brief_card(data)
        elif domain in ["KEYWORD", "NOTICE_KEYWORD"] or "keyword" in tool_name.lower():
            return cls._build_keyword_card(data)
        elif domain in ["SETTINGS", "MY_SETTINGS"] or "settings" in tool_name.lower():
            return cls._build_settings_card(data)
        elif domain in ["SEARCH", "UNIFIED_SEARCH"] or "unifiedsearch" in tool_name.lower() or "search" in tool_name.lower():
            return cls._build_unified_search_card(data, query=query)
        elif domain in ["CLUB", "API_CLUB_LIST"] or "club" in tool_name.lower():
            return cls._build_club_card(data)
        elif domain in ["LOST_PROPERTY", "API_LOST_PROPERTY"] or "lost" in tool_name.lower():
            return cls._build_lost_property_card(data)

        return None

    @classmethod
    def _build_bus_card(cls, data: Optional[Any] = None) -> Optional[ListCard]:
        if not data:
            return None
        items: List[ListItem] = []

        arrivals = []
        valid_routes = []
        stop_name = "인천대입구역"

        if isinstance(data, dict):
            bus_raw = data.get("rawData") if isinstance(data.get("rawData"), dict) else (data.get("uiComponent", {}).get("data") if isinstance(data.get("uiComponent"), dict) else data)
            arrivals = data.get("arrivals") or bus_raw.get("arrivals") or []
            valid_routes = data.get("validRoutes") or bus_raw.get("validRoutes") or []
            stop_name = data.get("stopName") or data.get("tabName") or bus_raw.get("stopName") or bus_raw.get("tabName") or "버스 정류장"
        elif isinstance(data, list):
            arrivals = data

        if arrivals:
            for item in arrivals[:4]:
                if isinstance(item, dict):
                    route = item.get("routeNo") or item.get("routeName") or "버스"
                    route_display = f"{route}번 버스" if not str(route).endswith("번") and str(route).replace("순환", "").isdigit() else f"{route} 버스"
                    time_raw = item.get("arrivalEstimateTime") or item.get("time")
                    rest = item.get("restStopCount")
                    
                    mins = 0
                    try:
                        if time_raw and str(time_raw).isdigit():
                            mins = int(time_raw) // 60
                    except Exception:
                        pass

                    if mins > 0:
                        sub = f"약 {mins}분 후 도착" + (f" ({rest}개 정류소 전)" if rest else "")
                    elif rest:
                        sub = f"{rest}개 정류소 전 (곧 도착)"
                    else:
                        sub = "곧 도착 예정"

                    items.append(
                        ListItem(
                            title=route_display,
                            subtitle=sub,
                            tag="실시간 도착",
                            link="/bus",
                        )
                    )
        elif valid_routes:
            for r in valid_routes[:4]:
                r_display = f"{r}번 버스" if not str(r).endswith("번") and str(r).replace("순환", "").isdigit() else f"{r} 버스"
                items.append(
                    ListItem(
                        title=r_display,
                        subtitle="현재 운행 대기 또는 도착 정보 없음",
                        tag="운행 정보",
                        link="/bus",
                    )
                )

        if not items:
            return None

        footer = "인팁(INTIP) 공식 등하교 버스 노선 기준" if arrivals else "인팁(INTIP) 공식 등하교 버스 노선 기준 (현재 도착 예정 버스 없음)"
        return ListCard(
            title=f"🚌 {stop_name} 버스 도착 정보",
            items=items,
            footer_text=footer,
        )

    @classmethod
    def _build_inuchat_citation_card(cls, data: Optional[Any] = None) -> Optional[ListCard]:
        if not data:
            return None
        citations = []
        if isinstance(data, dict):
            citations = data.get("citations") or []

        if not citations:
            return None

        items: List[ListItem] = []
        tag_map = {
            "LAW": "공식학칙",
            "ADMIN": "공식FAQ",
            "STATIC": "학교안내",
        }
        for cit in citations[:4]:
            if isinstance(cit, dict):
                title = cit.get("title") or "인천대학교 공식 공지/학칙 원문"
                url = cit.get("url", "https://www.inu.ac.kr")
                cit_type = str(cit.get("type") or "").upper()
                tag = tag_map.get(cit_type, "공지출처")
                items.append(
                    ListItem(
                        title=title,
                        subtitle=url,
                        tag=tag,
                        link=url,
                    )
                )

        return ListCard(
            title="📜 INUChat 공식 출처 (학칙·공지·FAQ)",
            items=items,
            footer_text="인천대학교 공식 학칙·공지·FAQ 지식베이스 원문 기준",
        )

    @classmethod
    def _format_cafeteria_subtitle(cls, raw_text: str) -> str:
        """
        Format raw cafeteria menu lines into a clean, readable summary without raw pipe ('|') delimiters.
        Groups bracketed corner headers like '[1코너(백반)]' into '1코너(백반): 메뉴1, 메뉴2'.
        """
        if not raw_text:
            return ""

        lines = [line.strip() for line in str(raw_text).splitlines()]
        corners: List[tuple] = []
        current_corner: Optional[str] = None
        current_items: List[str] = []
        plain_items: List[str] = []
        has_corners = False

        for line in lines:
            if not line or line.startswith("*"):
                continue
            if re.match(r"^\d[\d,]*\s*(kcal|원)$", line, re.IGNORECASE):
                continue

            corner_match = re.match(r"^\[([^\]]+)\]$", line)
            if corner_match:
                has_corners = True
                if current_corner is not None:
                    corners.append((current_corner, current_items))
                current_corner = corner_match.group(1).strip()
                current_items = []
                continue

            if has_corners and current_corner is not None:
                current_items.append(line)
            else:
                plain_items.append(line)

        if has_corners and current_corner is not None:
            corners.append((current_corner, current_items))

        if corners:
            parts: List[str] = []
            for corner_name, c_items in corners[:3]:
                if c_items:
                    parts.append(f"{corner_name}: {', '.join(c_items[:2])}")
                else:
                    parts.append(corner_name)
            return " · ".join(parts)

        return ", ".join(plain_items[:4])

    @classmethod
    def _build_cafeteria_card(cls, data: Optional[Any] = None, query: Optional[str] = None) -> Optional[ListCard]:
        if not data:
            return None
        items: List[ListItem] = []

        raw_list = []
        if isinstance(data, list):
            raw_list = data
        elif isinstance(data, dict):
            raw_list = data.get("rawData") or data.get("data") or data.get("cafeterias") or data.get("menus") or data.get("items") or (data.get("uiComponent", {}).get("data") if isinstance(data.get("uiComponent"), dict) else []) or []
            if isinstance(raw_list, dict):
                raw_list = [raw_list]

        # Case A: List of strings [조식, 중식, 석식]
        if isinstance(raw_list, list) and raw_list and isinstance(raw_list[0], str):
            meal_names = ["조식", "중식", "석식"]
            for idx, menu_text in enumerate(raw_list):
                clean = str(menu_text).strip()
                if clean and clean != "-" and clean != "운영없음" and clean != "식단 없음":
                    label = meal_names[idx] if idx < len(meal_names) else f"식단 {idx+1}"
                    preview = cls._format_cafeteria_subtitle(clean)
                    if preview:
                        items.append(
                            ListItem(
                                title=f"{label} 식단",
                                subtitle=preview,
                                tag=label,
                                link="/home/menu",
                            )
                        )
        # Case B: List of dicts
        elif isinstance(raw_list, list):
            for m in raw_list[:5]:
                if isinstance(m, dict):
                    if "breakfast" in m or "lunch" in m or "dinner" in m:
                        caf = m.get("cafeteria", "식당")
                        for m_lbl, m_field in [("조식", "breakfast"), ("중식", "lunch"), ("석식", "dinner")]:
                            m_val = str(m.get(m_field) or "").strip()
                            if m_val and m_val != "-":
                                preview = cls._format_cafeteria_subtitle(m_val)
                                if preview:
                                    items.append(
                                        ListItem(
                                            title=f"{caf} {m_lbl}",
                                            subtitle=preview,
                                            tag=m_lbl,
                                            link="/home/menu",
                                        )
                                    )
                    else:
                        corner = m.get("name") or m.get("cornerName") or m.get("restaurant") or "식당"
                        menu_text = m.get("menu") or m.get("menuName") or ""
                        if menu_text and menu_text != "-":
                            preview = cls._format_cafeteria_subtitle(str(menu_text))
                            if preview:
                                items.append(
                                    ListItem(
                                        title=str(corner),
                                        subtitle=preview,
                                        tag=m.get("mealLabel", "식단"),
                                        link="/home/menu",
                                    )
                                )

        if not items:
            return None

        q_str = str(query or "")
        if "내일" in q_str:
            card_title = "🍲 내일의 학식 식단표"
        elif "모레" in q_str:
            card_title = "🍲 모레의 학식 식단표"
        else:
            card_title = "🍲 오늘의 학식 식단표"

        return ListCard(
            title=card_title,
            items=items,
            footer_text="식당 운영 상황에 따라 조기 품절될 수 있습니다.",
        )

    @classmethod
    def _build_grade_card(cls, data: Optional[Any] = None) -> Optional[ListCard]:
        if not data or not isinstance(data, dict):
            return None

        items: List[ListItem] = []
        target_yy = data.get("targetYear", "")
        target_tm = data.get("targetSemester", "")
        crs_grades = data.get("courseGrades") or []
        sem_grades = data.get("semesterGrades") or []

        target_courses = [
            c for c in crs_grades
            if (not target_yy or c.get("year") == target_yy)
            and (not target_tm or c.get("semester") == target_tm)
        ]
        if target_courses:
            display_courses = target_courses
        else:
            display_courses = sorted(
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
                items.append(
                    ListItem(
                        title=str(c_name),
                        subtitle=" · ".join(sub_parts),
                        tag=str(grade)[:6],
                    )
                )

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

    @classmethod
    def _build_timetable_card(cls, data: Optional[Any] = None, is_app: bool = True) -> Optional[ListCard]:
        items: List[ListItem] = []
        raw_items = []
        if isinstance(data, list):
            raw_items = data
        elif isinstance(data, dict):
            raw_items = data.get("items") or data.get("todayClasses") or data.get("courses") or []

        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            
            # Handle TimeTableDetailItemResponseDto with course / customSchedule
            course = entry.get("course") if isinstance(entry.get("course"), dict) else None
            custom = entry.get("customSchedule") if isinstance(entry.get("customSchedule"), dict) else None
            
            if course:
                name = course.get("title") or course.get("courseName") or "강의"
                prof = course.get("professor") or ""
                meetings = course.get("meetings") or []
                time_list = []
                for m in meetings:
                    if isinstance(m, dict):
                        day = m.get("dayOfWeek") or m.get("day") or ""
                        st = m.get("startTime") or ""
                        et = m.get("endTime") or ""
                        room = m.get("room") or m.get("place") or ""
                        time_str = f"{day} {st}~{et}".strip()
                        if room:
                            time_str += f" ({room})"
                        time_list.append(time_str)
                subtitle = " / ".join(time_list) if time_list else prof
                items.append(
                    ListItem(
                        title=str(name),
                        subtitle=subtitle or f"교수: {prof}".strip(),
                        tag="강의",
                        link="/timetable",
                    )
                )
            elif custom:
                name = custom.get("title") or "커스텀 일정"
                items.append(
                    ListItem(
                        title=str(name),
                        subtitle="개인 일정",
                        tag="일정",
                        link="/timetable",
                    )
                )
            else:
                name = entry.get("title") or entry.get("courseName") or entry.get("subject") or entry.get("name")
                if name:
                    time_str = entry.get("time") or entry.get("classTime") or entry.get("timeStr") or ""
                    room = entry.get("classroom") or entry.get("room") or entry.get("place") or ""
                    sub = f"{time_str} ({room})".strip() if room else time_str
                    items.append(
                        ListItem(
                            title=str(name),
                            subtitle=sub or "시간표 강의",
                            tag="강의",
                            link="/timetable",
                        )
                    )

        if not items:
            if is_app:
                items.append(
                    ListItem(
                        title="등록된 수업이 없습니다",
                        subtitle="인팁 [시간표] 탭에서 이번 학기 시간표를 추가해보세요.",
                        tag="안내",
                        link="/timetable",
                    )
                )
            else:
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
            footer_text=(
                "시간표 탭에서 전체 시간표를 확인하거나 수정할 수 있습니다."
                if is_app
                else "수강신청 내역은 학교 포털 종합정보시스템(ERP)에서 확인할 수 있습니다."
            ),
        )

    @classmethod
    def _build_notice_card(cls, data: Optional[Any] = None, query: Optional[str] = None) -> Optional[ListCard]:
        if not data:
            return None

        # [관련성 가드레일]: 질문이 주어졌을 때, 공지 의도가 없고 학칙/규정 등 다른 도메인 질의인 경우 무관한 공지 카드 노출 억제
        if query and query.strip():
            q_lower = query.lower().strip()
            explicit_notice_keywords = ["공지", "소식", "모집", "안내문", "선발", "대회", "신청", "새소식"]
            has_notice_query = any(k in q_lower for k in explicit_notice_keywords)

            # 만약 명시적 공지 질의가 아니라면, 반환된 공지 제목 중에 질문 핵심 단어가 포함되어 있는지 확인
            if not has_notice_query:
                q_words = [w for w in re.findall(r"[a-zA-Z0-9가-힣]+", q_lower) if len(w) >= 2 and w not in ["알려줘", "알려", "있어", "어때", "어디", "요건", "자세히", "부탁"]]
                notices_to_check = data if isinstance(data, list) else data.get("contents", data.get("notices", []))
                has_relevant_title = False
                for item in notices_to_check:
                    t = str(item.get("title", "")).lower() if isinstance(item, dict) else ""
                    if any(w in t for w in q_words):
                        has_relevant_title = True
                        break
                if not has_relevant_title:
                    return None

        items: List[ListItem] = []
        notices = data if isinstance(data, list) else (
            data.get("rawData")
            or (data.get("uiComponent", {}).get("data") if isinstance(data.get("uiComponent"), dict) else [])
            or data.get("contents")
            or data.get("notices")
            or data.get("items")
            or []
        )

        for n in notices[:4]:
            if isinstance(n, dict):
                title = n.get("title") or "공지사항"
                date_val = n.get("createDate") or n.get("date") or ""
                cat = n.get("category") or n.get("subCategory") or "공지"
                notice_id = n.get("id")
                # INTIP 내부 상세 페이지 경로 (/home/notice/{id}) 우선 연결하여 외부 브라우저 이탈 방지
                notice_url = f"/home/notice/{notice_id}" if notice_id else (n.get("url") or n.get("link"))

                items.append(
                    ListItem(
                        title=str(title),
                        subtitle=str(date_val),
                        tag=str(cat),
                        link=notice_url,
                    )
                )

        if not items:
            return None

        return ListCard(
            title="📢 인천대학교 최신 공지사항",
            items=items,
            footer_text="공지사항을 클릭하면 상세 내용으로 연결됩니다.",
        )

    @classmethod
    def _build_schedule_card(cls, data: Optional[Any] = None) -> Optional[ListCard]:
        if not data:
            return None
        items: List[ListItem] = []
        schedules = data if isinstance(data, list) else (
            data.get("rawData")
            or (data.get("uiComponent", {}).get("data") if isinstance(data.get("uiComponent"), dict) else [])
            or data.get("schedules")
            or data.get("items")
            or data.get("contents")
            or []
        )

        seen = set()
        for s in schedules:
            if isinstance(s, dict):
                title = s.get("title") or s.get("content") or "학사일정"
                start = s.get("start") or s.get("startDate") or ""
                end = s.get("end") or s.get("endDate") or ""
                dedup_key = (str(title).strip(), str(start).strip(), str(end).strip())
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)

                date_str = f"{start} ~ {end}" if end and end != start else str(start)
                cal_link = f"/home/calendar?date={start}" if start else "/home/calendar"
                items.append(
                    ListItem(
                        title=str(title),
                        subtitle=date_str,
                        tag="일정",
                        link=cal_link,
                    )
                )
                if len(items) >= 4:
                    break

        if not items:
            return None

        return ListCard(
            title="📅 인천대학교 주요 학사일정",
            items=items,
            footer_text="인팁 앱의 [학사일정]에서 전체 일정을 월별로 확인할 수 있습니다.",
            link=CardLink(label="학사일정 전체보기", route="/home/calendar"),
        )

    @staticmethod
    def _strip_html(value: Any) -> str:
        text = html.unescape(str(value or ""))
        text = re.sub(r"<[^>]+>", " ", text)
        return re.sub(r"\s+", " ", text).strip()

    @classmethod
    def _build_lms_card(cls, data: Optional[Any] = None) -> Optional[GenerativeCard]:
        if not data:
            return None

        # INTIP 웹 전용 고유 대화형 카드 (LmsAssignmentsCard) 우선 생성
        if isinstance(data, dict) and ("events" in data or "assignments" in data or "courses" in data):
            cleaned_data = dict(data)
            for key in ("events", "assignments"):
                if isinstance(cleaned_data.get(key), list):
                    sanitized_list = []
                    for ev in cleaned_data[key]:
                        if isinstance(ev, dict):
                            ev_copy = dict(ev)
                            if ev_copy.get("formattedtime"):
                                ev_copy["formattedtime"] = cls._strip_html(ev_copy["formattedtime"])
                            sanitized_list.append(ev_copy)
                        else:
                            sanitized_list.append(ev)
                    cleaned_data[key] = sanitized_list
            return ComponentCard(
                type="LMS_ASSIGNMENTS",
                data=cleaned_data,
                link=CardLink(label="이러닝(LMS) 바로가기", route="https://lms.inu.ac.kr"),
            )

        items: List[ListItem] = []
        events = []
        courses = []
        if isinstance(data, dict):
            events = data.get("events") or data.get("assignments") or []
            courses = data.get("courses") or []
        elif isinstance(data, list):
            if data and isinstance(data[0], dict) and ("fullname" in data[0] or "shortname" in data[0]) and "timesort" not in data[0]:
                courses = data
            else:
                events = data

        for ev in events[:5]:
            if isinstance(ev, dict):
                ev_name = ev.get("name") or ev.get("title") or "과제"
                course_info = ev.get("course")
                c_name = course_info.get("fullname") if isinstance(course_info, dict) else str(course_info or "")

                # 마감 일시 정밀 파싱 (formattedtime 우선, 그 다음 Unix timestamp)
                due = cls._strip_html(ev.get("formattedtime")) if ev.get("formattedtime") else ""
                if not due:
                    ts = ev.get("timesort") or ev.get("timestart")
                    if isinstance(ts, (int, float)) and ts > 0:
                        try:
                            kst = timezone(timedelta(hours=9))
                            due = datetime.fromtimestamp(ts, tz=kst).strftime("%m월 %d일 %H:%M")
                        except Exception:
                            due = str(ts)
                if not due:
                    due = cls._strip_html(ev.get("timedue") or ev.get("dueDate") or ev.get("date") or "마감 예정")

                sub = f"{c_name} · {due}" if c_name else str(due)
                direct_url = ev.get("url") or (ev.get("action") or {}).get("url") or "https://lms.inu.ac.kr"

                items.append(
                    ListItem(
                        title=str(ev_name),
                        subtitle=sub,
                        tag="과제",
                        link=str(direct_url),
                    )
                )

        if not items and courses:
            for c in courses[:5]:
                if isinstance(c, dict):
                    c_name = c.get("fullname") or c.get("name") or "수강 강좌"
                    c_id = c.get("id")
                    c_url = f"https://lms.inu.ac.kr/course/view.php?id={c_id}" if c_id else "https://lms.inu.ac.kr"
                    items.append(
                        ListItem(
                            title=str(c_name),
                            subtitle="현재 수강 중인 강좌",
                            tag="강좌",
                            link=c_url,
                        )
                    )

        if not items:
            return None

        return ListCard(
            title="📝 이러닝(LMS) 과제 및 일정",
            items=items,
            footer_text="과제 제출 및 온라인 강의 수강은 이러닝 시스템에서 진행할 수 있습니다.",
        )

    @classmethod
    def _build_directory_card(cls, data: Optional[Any] = None) -> Optional[ListCard]:
        if not data:
            return None
        items: List[ListItem] = []
        contacts = data if isinstance(data, list) else (
            data.get("rawData")
            or (data.get("uiComponent", {}).get("data") if isinstance(data.get("uiComponent"), dict) else [])
            or data.get("contents")
            or data.get("items")
            or data.get("contacts")
            or (data.get("data") if isinstance(data.get("data"), list) else [])
            or []
        )
        if isinstance(contacts, dict):
            contacts = [contacts]

        seen = set()
        for c in contacts:
            if isinstance(c, dict):
                # College office contact vs individual directory entry
                dept_name = c.get("departmentName") or c.get("deptName") or c.get("department")
                indiv_name = c.get("name") or c.get("korNm") or c.get("staffName")
                position = c.get("position") or c.get("role")
                detail_aff = c.get("detailAffiliation") or c.get("affiliation")
                is_office = bool(dept_name and not indiv_name and not position)
                name = dept_name if is_office else (indiv_name or position or detail_aff or dept_name or "교내 연락처")

                phone = c.get("officePhoneNumber") or c.get("phoneNumber") or c.get("phone") or c.get("tel") or ""
                dedup_key = (str(name).strip(), str(phone).strip())
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)

                location = c.get("officeLocation") or c.get("office") or c.get("location") or ""
                college = c.get("collegeName")
                position = c.get("position")
                detail_aff = c.get("detailAffiliation") or c.get("affiliation")

                tag = "학과사무실" if is_office else ((position or college or detail_aff or "교내연락처")[:8])
                sub_parts = []
                if phone:
                    sub_parts.append(f"📞 {phone}")
                if location:
                    sub_parts.append(f"🏢 {location}")
                if c.get("email"):
                    sub_parts.append(f"✉️ {c.get('email')}")

                sub = " · ".join(sub_parts) if sub_parts else "연락처 정보"
                link_target = f"tel:{phone}" if phone else c.get("homepageUrl")

                items.append(
                    ListItem(
                        title=str(name),
                        subtitle=sub,
                        tag=str(tag),
                        link=link_target,
                    )
                )
                if len(items) >= 4:
                    break

        if not items:
            return None

        return ListCard(
            title="📞 교내 전화번호부 및 연락처",
            items=items,
            footer_text="전화번호 및 위치 정보를 확인하세요.",
        )

    @classmethod
    def _build_weather_card(cls, data: Optional[Any] = None) -> Optional[MetricCard]:
        if not data or not isinstance(data, dict):
            return None
        w_data = data.get("rawData") if isinstance(data.get("rawData"), dict) else (data.get("uiComponent", {}).get("data") if isinstance(data.get("uiComponent"), dict) else data)
        temp = w_data.get("temp") or w_data.get("temperature") or "--°C"
        if temp and not str(temp).endswith("°C") and str(temp) != "--°C":
            temp = f"{temp}°C"
        sky = w_data.get("sky") or w_data.get("condition") or "맑음"
        pm10 = w_data.get("pm10Grade") or w_data.get("pm10") or w_data.get("airQuality") or "보통"
        rain = w_data.get("rain") or w_data.get("precipitation") or "0mm"

        return MetricCard(
            title="⛅ 송도 캠퍼스 실시간 날씨",
            main_metric=MetricCardItem(
                label="현재 기온",
                value=f"{temp}",
            ),
            sub_details=[
                MetricCardItem(label="하늘 상태", value=str(sky)),
                MetricCardItem(label="미세먼지", value=str(pm10)),
                MetricCardItem(label="강수량", value=str(rain)),
            ],
            footer_text="기상청 실시간 송도 캠퍼스 관측 데이터 기반",
        )

    @classmethod
    def _build_club_card(cls, data: Optional[Any] = None) -> Optional[ListCard]:
        if not data:
            return None
        c_raw = data.get("rawData") if isinstance(data.get("rawData"), dict) else (data.get("uiComponent", {}).get("data") if isinstance(data.get("uiComponent"), dict) else data)
        items_list = c_raw.get("items") or data.get("items") or (data if isinstance(data, list) else [])
        if not items_list:
            return None
        items = []
        for cl in items_list[:5]:
            if isinstance(cl, dict):
                c_name = cl.get("name") or "동아리"
                c_cat = cl.get("category") or "중앙동아리"
                c_room = cl.get("room") or ""
                sub = f"위치: {c_room}" if c_room else "인천대학교 중앙동아리"
                items.append(
                    ListItem(
                        title=str(c_name),
                        subtitle=sub,
                        tag=str(c_cat)[:6],
                        link="/home/club",
                    )
                )
        if not items:
            return None
        return ListCard(
            title="🎯 교내 동아리 목록",
            items=items,
            footer_text="동아리 가입 및 상세 활동 내역은 학생회관 동아리방을 방문해 보세요.",
        )

    @classmethod
    def _build_lost_property_card(cls, data: Optional[Any] = None) -> Optional[ListCard]:
        if not data:
            return None
        if isinstance(data, dict):
            lp_raw = data.get("rawData") if isinstance(data.get("rawData"), dict) else (data.get("uiComponent", {}).get("data") if isinstance(data.get("uiComponent"), dict) else data)
            items_list = lp_raw.get("items") or data.get("items") or []
        elif isinstance(data, list):
            items_list = data
        else:
            items_list = []
        if not items_list:
            return None
        items = []
        for lp in items_list[:5]:
            if isinstance(lp, dict):
                title = lp.get("title") or lp.get("name") or "습득물/분실물"
                loc = lp.get("location") or lp.get("place") or ""
                date = lp.get("date") or lp.get("createDate") or ""
                sub_parts = []
                if loc:
                    sub_parts.append(f"위치: {loc}")
                if date:
                    sub_parts.append(f"날짜: {date}")
                sub = " · ".join(sub_parts) if sub_parts else "학내 분실물 안내"
                items.append(
                    ListItem(
                        title=str(title),
                        subtitle=sub,
                        tag=str(lp.get("status", "보관중"))[:6],
                        link="/home/lost-property",
                    )
                )
        if not items:
            return None
        return ListCard(
            title="📦 학내 분실물 및 습득물 목록",
            items=items,
            footer_text="분실물 수령 및 문의는 학생지원과 또는 해당 보관 장소를 방문하세요.",
        )

    @classmethod
    def _build_library_card(cls, data: Optional[Any] = None) -> Optional[GenerativeCard]:
        if not data:
            return None

        # 1. INTIP 전용 대화형 컴포넌트 카드 (LIBRARY_SEAT_CONFIRM, LIBRARY_STUDY_ROOM_CONFIRM 등)
        if isinstance(data, dict):
            comp_type = data.get("component_type")
            if comp_type:
                comp_data = data.get("data") or {}
                link_info = data.get("link") or {"label": "학산도서관 좌석 배정", "route": "/services/library"}
                if comp_type == "LIBRARY_SEAT_CONFIRM":
                    card_title = "학산도서관 좌석 배정 신청 확인"
                elif comp_type == "LIBRARY_STUDY_ROOM_CONFIRM":
                    card_title = "학산도서관 스터디룸 예약 확인"
                elif comp_type == "LIBRARY_STUDY_ROOMS":
                    card_title = "학산도서관 스터디룸"
                else:
                    card_title = "학산도서관"

                return ComponentCard(
                    type=comp_type,
                    title=card_title,
                    data=comp_data,
                    link=CardLink(label=link_info.get("label", "도서관"), route=link_info.get("route", "/services/library")),
                )

        # 2. 스터디룸 시간대 타임라인 (timeLine 포함 시)
        if isinstance(data, dict) and isinstance(data.get("timeLine"), list):
            room_nm = data.get("name") or "스터디룸"
            raw_floor = data.get("floor")
            floor_lbl = raw_floor.get("label") or raw_floor.get("name") or "" if isinstance(raw_floor, dict) else str(raw_floor or "")
            raw_bldg = data.get("building")
            bldg_lbl = raw_bldg.get("name") or "" if isinstance(raw_bldg, dict) else str(raw_bldg or "")
            loc_sub = " · ".join(p for p in (room_nm, bldg_lbl, floor_lbl) if p)

            tl_items: List[ListItem] = []
            for slot in data["timeLine"]:
                if not isinstance(slot, dict):
                    continue
                if "hour" in slot and isinstance(slot.get("minutes"), list):
                    hr = int(slot["hour"])
                    mins = slot["minutes"]
                    avail = any(
                        isinstance(m, dict)
                        and m.get("selectable", True) is not False
                        and m.get("class") not in ("disabled", "occupied")
                        for m in mins
                    )
                    if not avail:
                        continue
                    tl_items.append(
                        ListItem(
                            title=f"{hr:02d}:00 ~ {hr + 1:02d}:00",
                            subtitle=loc_sub,
                            tag="예약 가능",
                            link="/services/library?tab=study",
                        )
                    )
                else:
                    st = slot.get("startTime") or slot.get("beginTime") or ""
                    et = slot.get("endTime") or ""
                    avail = slot.get("isAvailable", slot.get("available"))
                    tl_items.append(
                        ListItem(
                            title=f"{st} ~ {et}".strip(" ~") or "시간대",
                            subtitle=loc_sub,
                            tag="예약 가능" if avail else "예약 불가",
                            link="/services/library?tab=study",
                        )
                    )
            if tl_items:
                return ListCard(
                    title=f"📚 {room_nm} 예약 가능 시간대",
                    items=tl_items[:8],
                    footer_text="원하시는 시간대를 말씀해 주시면 예약을 진행해 드립니다.",
                )
            return None

        # 3. 열람실 잔여 좌석 목록 컴포넌트 카드 (LIBRARY_ROOMS) — 실제 열람실 좌석 객체일 때만 생성
        raw_rooms = []
        if isinstance(data, dict):
            lib_raw = data.get("rawData") if isinstance(data.get("rawData"), dict) else (data.get("uiComponent", {}).get("data") if isinstance(data.get("uiComponent"), dict) else data)
            raw_rooms = lib_raw.get("rooms") or lib_raw.get("list") or data.get("rooms") or []
        elif isinstance(data, list):
            raw_rooms = data

        if raw_rooms and isinstance(raw_rooms[0], dict) and any(
            k in raw_rooms[0] for k in ("seats", "available_seats", "total_seats")
        ):
            return ComponentCard(
                type="LIBRARY_ROOMS",
                title="학산도서관 실시간 열람실 좌석",
                data={"rooms": raw_rooms},
                link=CardLink(label="학산도서관 바로가기", route="/services/library"),
            )

        return None

    @classmethod
    def _build_academic_card(cls, data: Optional[Any] = None) -> Optional[GenerativeCard]:
        if not data or not isinstance(data, dict):
            return None

        # 프론트엔드/모바일/웹의 다양한 프로퍼티 명(카멜, 축약형 등)을 모두 지원하도록 정규화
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
            # 표준 카멜케이스
            "koreanName": name,
            "studentId": student_id,
            "departmentName": dept,
            "collegeName": college,
            "enrollmentStatus": status,
            "latestEnrollmentChange": change,
            "completedSemesterCount": semester,
            "acquiredCredits": credits,
            "gradeAverage": gpa,
            "advisorProfessorName": advisor,
            # 프론트엔드 축약형 호환
            "name": name,
            "department": dept,
            "status": status,
            "credits": credits,
            "totalCredits": credits,
            "grade": semester,
            "advisor": advisor,
        }

        # INTIP 전용 학적 카드 컴포넌트 (AcademicInfoCard) 생성
        return ComponentCard(
            type="ACADEMIC_INFO",
            title="학적 기본 정보",
            data=normalized_data,
            link=CardLink(label="학적 정보 상세보기", route="/mypage"),
        )

    @classmethod
    def _build_portal_auth_card(cls) -> ComponentCard:
        """포털 계정 연동 안내 카드 (PortalAuthRequiredCard) - 포털, 이러닝(LMS), 도서관 공통 1회 연동"""
        return ComponentCard(
            type="PORTAL_AUTH_REQUIRED",
            title="포털 계정 연동이 필요해요",
            data={},
            link=CardLink(label="포털 계정 연동하기", route="/mypage"),
        )

    @classmethod
    def _build_academic_fetch_failed_card(cls, data: Optional[Any] = None) -> ComponentCard:
        """연동된 포털 계정의 일시적 학적 조회 실패 카드 (AcademicFetchFailedCard)"""
        msg = (data.get("message") if isinstance(data, dict) else str(data or "")) or "포털 또는 ERP 응답을 확인하지 못했습니다."
        return ComponentCard(
            type="ACADEMIC_FETCH_FAILED",
            title="연동된 포털에서 학적 정보를 가져오지 못했어요",
            data={"message": msg},
            link=CardLink(label="포털 상태 확인", route="/mypage"),
        )

    @classmethod
    def _build_lms_auth_card(cls) -> ComponentCard:
        """이러닝(LMS) 및 포털 공통 계정 연동 카드"""
        return cls._build_portal_auth_card()

    @classmethod
    def _build_campus_watch_card(cls, data: Optional[Any] = None) -> Optional[ComponentCard]:
        """도서관 빈자리 감시/스나이퍼/목록 카드 합성"""
        if not data:
            return None

        comp_type = data.get("component_type") if isinstance(data, dict) else None
        inner_data = data.get("data") if (isinstance(data, dict) and "data" in data) else data

        if comp_type == "LOCAL_WATCH_ACTION":
            target_name = (inner_data or {}).get("targetName", "좌석")
            return ComponentCard(
                type="LOCAL_WATCH_ACTION",
                title=f"기기 내 빈자리 감시 ({target_name})",
                data=inner_data or {},
                link=CardLink(label="학산도서관 좌석", route="/services/library"),
            )
        elif comp_type == "CAMPUS_WATCH_LIST":
            return ComponentCard(
                type="CAMPUS_WATCH_LIST",
                title="실시간 빈자리 감시 목록",
                data=inner_data or {},
                link=CardLink(label="감시 목록 관리", route="/mypage/notification/smart-watch"),
            )

        # 기본 CAMPUS_WATCH_RESULT 카드
        target_name = (inner_data or {}).get("targetName", "힐링존")
        remaining = (inner_data or {}).get("remainingMinutes", 90)
        return ComponentCard(
            type="CAMPUS_WATCH_RESULT",
            title=f"실시간 빈자리 감시 시작 ({target_name})",
            data=inner_data or {"targetName": target_name, "remainingMinutes": remaining},
            link=CardLink(label="감시 현황 확인하기", route="/mypage/notification/smart-watch"),
        )

    @classmethod
    def _build_reminder_card(cls, data: Optional[Any] = None) -> Optional[ComponentCard]:
        if not data:
            return None
        return ComponentCard(
            type="AGENT_REMINDER_SETTING",
            title="⏰ AI 맞춤 알림 관리",
            data=data if isinstance(data, dict) else {"reminders": data},
            link=CardLink(label="맞춤 알림 관리", route="/mypage/notification/daily-brief?tab=agent"),
        )

    @classmethod
    def _build_daily_brief_card(cls, data: Optional[Any] = None) -> Optional[ComponentCard]:
        if not data:
            return None
        return ComponentCard(
            type="DAILY_BRIEF_SETTING",
            title="🌅 데일리 브리프 아침 알림",
            data=data if isinstance(data, dict) else {},
            link=CardLink(label="데일리 브리프 설정", route="/mypage/notification/daily-brief"),
        )

    @classmethod
    def _build_keyword_card(cls, data: Optional[Any] = None) -> Optional[ComponentCard]:
        if not data:
            return None
        return ComponentCard(
            type="KEYWORD_SETTING",
            title="🔔 공지사항 키워드 알림",
            data=data if isinstance(data, dict) else {"keywords": data},
            link=CardLink(label="키워드 알림 관리", route="/mypage/notification"),
        )

    @classmethod
    def _build_settings_card(cls, data: Optional[Any] = None) -> Optional[ComponentCard]:
        if not data:
            return None
        return ComponentCard(
            type="MY_SETTINGS_OVERVIEW",
            title="⚙️ 나의 맞춤 알림 종합 설정",
            data=data if isinstance(data, dict) else {},
            link=CardLink(label="전체 알림 설정", route="/mypage/notification"),
        )

    @classmethod
    def _build_unified_search_card(cls, data: Optional[Any] = None, query: Optional[str] = None) -> Optional[ListCard]:
        if not data or not isinstance(data, dict):
            return None

        if "error" in data:
            return None

        data_root = data.get("rawData") if isinstance(data.get("rawData"), dict) else (data.get("uiComponent", {}).get("data") if isinstance(data.get("uiComponent"), dict) else data)
        if isinstance(data_root, dict) and "items" in data_root and isinstance(data_root["items"], list) and data_root["items"]:
            first_item = data_root["items"][0]
            if isinstance(first_item, dict) and any(k in first_item for k in ["notices", "schedules", "directory", "departmentNotices"]):
                data_root = first_item

        q = data_root.get("query") or data_root.get("q") or query or ""
        total_count = data_root.get("totalCount", 0)
        items: List[ListItem] = []
        seen_search_items = set()

        def _append_search_item(item: ListItem) -> None:
            key = (item.title.strip(), (item.subtitle or "").strip())
            if key in seen_search_items:
                return
            seen_search_items.add(key)
            items.append(item)

        # 1. Directory (교직원 / 학과 연락처)
        dir_sec = data_root.get("directory")
        if isinstance(dir_sec, dict) and dir_sec.get("items"):
            for d in dir_sec["items"][:2]:
                name = d.get("name") or "교직원/학과"
                aff = d.get("detailAffiliation") or d.get("affiliation") or ""
                phone = d.get("phoneNumber") or ""
                pos = d.get("position") or d.get("duties") or ""
                sub = f"📞 {phone}  {pos}".strip() if phone else pos
                _append_search_item(
                    ListItem(
                        title=f"{name} ({aff})" if aff else name,
                        subtitle=sub or None,
                        tag="연락처",
                    )
                )

        # 2. Notices (학교 공지사항)
        notices_sec = data_root.get("notices")
        if isinstance(notices_sec, dict) and notices_sec.get("items"):
            for n in notices_sec["items"][:2]:
                title = n.get("title") or "공지사항"
                date_val = n.get("createDate") or ""
                writer = n.get("writer") or n.get("category") or "공지"
                notice_id = n.get("id")
                # INTIP 내부 상세 페이지 경로 (/home/notice/{id}) 우선 연결하여 외부 브라우저 이탈 방지
                notice_url = f"/home/notice/{notice_id}" if notice_id else (n.get("url") or "")
                _append_search_item(
                    ListItem(
                        title=str(title),
                        subtitle=f"{writer} · {date_val}" if date_val else writer,
                        tag="학교공지",
                        link=notice_url,
                    )
                )

        # 3. Department Notices (학과 공지)
        dept_sec = data_root.get("departmentNotices")
        if isinstance(dept_sec, dict) and dept_sec.get("items"):
            for dn in dept_sec["items"][:2]:
                title = dn.get("title") or "학과공지"
                dept = dn.get("department") or "학과"
                date_val = dn.get("createDate") or ""
                url = dn.get("url")
                _append_search_item(
                    ListItem(
                        title=str(title),
                        subtitle=f"{dept} · {date_val}" if date_val else dept,
                        tag="학과공지",
                        link=url,
                    )
                )

        # 4. Schedules (학사일정)
        sched_sec = data_root.get("schedules")
        if isinstance(sched_sec, dict) and sched_sec.get("items"):
            for s in sched_sec["items"][:2]:
                content = s.get("content") or "학사일정"
                start = s.get("startDate") or ""
                end = s.get("endDate") or ""
                date_str = f"{start} ~ {end}" if start and end else (start or end)
                _append_search_item(
                    ListItem(
                        title=str(content),
                        subtitle=f"📅 {date_str}" if date_str else None,
                        tag="학사일정",
                        link=f"/home/calendar?date={start}" if start else "/home/calendar",
                    )
                )

        # 5. Courses (개설 강의)
        course_sec = data_root.get("courses")
        if isinstance(course_sec, dict) and course_sec.get("items"):
            for c in course_sec["items"][:2]:
                c_name = c.get("courseName") or "강의"
                prof = c.get("professor") or ""
                room = c.get("timeRoom") or ""
                credit = c.get("credit")
                sub = f"{prof} 교수 · {room} ({credit}학점)" if prof else room
                _append_search_item(
                    ListItem(
                        title=str(c_name),
                        subtitle=sub.strip() if sub else None,
                        tag="개설강의",
                    )
                )

        # 6. Clubs (동아리)
        club_sec = data_root.get("clubs")
        if isinstance(club_sec, dict) and club_sec.get("items"):
            for cl in club_sec["items"][:2]:
                name = cl.get("name") or "동아리"
                cat = cl.get("category") or ""
                room = cl.get("room") or ""
                club_sub = " · ".join(p for p in (cat, room) if p) or None
                _append_search_item(
                    ListItem(
                        title=str(name),
                        subtitle=club_sub,
                        tag="동아리",
                    )
                )

        # 7. Posts (커뮤니티)
        post_sec = data_root.get("posts")
        if isinstance(post_sec, dict) and post_sec.get("items"):
            for p in post_sec["items"][:2]:
                title = p.get("title") or "게시글"
                board = p.get("board") or "커뮤니티"
                likes = p.get("likeCount", 0)
                comments = p.get("commentCount", 0)
                _append_search_item(
                    ListItem(
                        title=str(title),
                        subtitle=f"👍 {likes}  💬 {comments}",
                        tag=str(board),
                    )
                )

        if not items:
            return None

        title_text = f"🔍 '{q}' 통합 검색 결과" if q else "🔍 인천대 통합 검색 결과"
        if total_count > 0:
            title_text += f" (총 {total_count}건)"

        return ListCard(
            title=title_text,
            items=items[:6],
            footer_text="인천대학교 포털 고도화 통합 검색(Elasticsearch) 결과입니다.",
        )

