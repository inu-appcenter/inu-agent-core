"""
캠퍼스 생활(버스, 학식, 공지, 학사일정, 전화번호부, 날씨, 동아리, 분실물, 도서관, 빈자리 감시) SDUI 카드 빌더
"""
import re
from typing import Any, List, Optional

from app.llm.schemas import (
    CardLink,
    ComponentCard,
    GenerativeCard,
    ListCard,
    ListItem,
    MetricCard,
    MetricCardItem,
)


def _unwrap_data(data: dict) -> dict:
    if isinstance(data.get("rawData"), dict):
        return data["rawData"]
    if isinstance(data.get("uiComponent"), dict):
        return data["uiComponent"].get("data") or {}
    return data


def build_bus_card(data: Optional[Any] = None) -> Optional[ListCard]:
    if not data:
        return None
    items: List[ListItem] = []
    arrivals = []
    valid_routes = []
    stop_name = "인천대입구역"

    if isinstance(data, dict):
        bus_raw = _unwrap_data(data)
        arrivals = data.get("arrivals") or bus_raw.get("arrivals") or []
        valid_routes = data.get("validRoutes") or bus_raw.get("validRoutes") or []
        stop_name = data.get("stopName") or data.get("tabName") or bus_raw.get("stopName") or bus_raw.get("tabName") or "버스 정류장"
    elif isinstance(data, list):
        arrivals = data

    if arrivals:
        for item in arrivals[:4]:
            if not isinstance(item, dict):
                continue
            route = item.get("routeNo") or item.get("routeName") or "버스"
            route_display = f"{route}번 버스" if not str(route).endswith("번") and str(route).replace("순환", "").isdigit() else f"{route} 버스"
            time_raw = item.get("arrivalEstimateTime") or item.get("time")
            rest = item.get("restStopCount")

            mins = 0
            try:
                if time_raw and str(time_raw).isdigit():
                    mins = int(time_raw) // 60
            except (TypeError, ValueError):
                mins = 0

            if mins > 0:
                sub = f"약 {mins}분 후 도착" + (f" ({rest}개 정류소 전)" if rest else "")
            elif rest:
                sub = f"{rest}개 정류소 전 (곧 도착)"
            else:
                sub = "곧 도착 예정"
            items.append(ListItem(title=route_display, subtitle=sub, tag="실시간 도착", link="/bus"))
    elif valid_routes:
        for r in valid_routes[:4]:
            r_display = f"{r}번 버스" if not str(r).endswith("번") and str(r).replace("순환", "").isdigit() else f"{r} 버스"
            items.append(ListItem(title=r_display, subtitle="현재 운행 대기 또는 도착 정보 없음", tag="운행 정보", link="/bus"))

    if not items:
        return None
    footer = "인팁(INTIP) 공식 등하교 버스 노선 기준" if arrivals else "인팁(INTIP) 공식 등하교 버스 노선 기준 (현재 도착 예정 버스 없음)"
    return ListCard(title=f"🚌 {stop_name} 버스 도착 정보", items=items, footer_text=footer)


def format_cafeteria_subtitle(raw_text: str) -> str:
    """코너별 학식 메뉴 문자열을 가독성 있는 요약문으로 정리한다."""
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
        parts = [f"{cname}: {', '.join(citems[:2])}" if citems else cname for cname, citems in corners[:3]]
        return " · ".join(parts)
    return ", ".join(plain_items[:4])


def build_cafeteria_card(data: Optional[Any] = None, query: Optional[str] = None) -> Optional[ListCard]:
    if not data:
        return None
    items: List[ListItem] = []
    raw_list: Any = []
    if isinstance(data, list):
        raw_list = data
    elif isinstance(data, dict):
        raw_list = (
            data.get("rawData")
            or data.get("data")
            or data.get("cafeterias")
            or data.get("menus")
            or data.get("items")
            or (data.get("uiComponent", {}).get("data") if isinstance(data.get("uiComponent"), dict) else [])
            or []
        )
        if isinstance(raw_list, dict):
            raw_list = [raw_list]

    if isinstance(raw_list, list) and raw_list and isinstance(raw_list[0], str):
        meal_names = ["조식", "중식", "석식"]
        for idx, menu_text in enumerate(raw_list):
            clean = str(menu_text).strip()
            if clean and clean not in ("-", "운영없음", "식단 없음"):
                label = meal_names[idx] if idx < len(meal_names) else f"식단 {idx + 1}"
                preview = format_cafeteria_subtitle(clean)
                if preview:
                    items.append(ListItem(title=f"{label} 식단", subtitle=preview, tag=label, link="/home/menu"))
    elif isinstance(raw_list, list):
        for m in raw_list[:5]:
            if not isinstance(m, dict):
                continue
            if "breakfast" in m or "lunch" in m or "dinner" in m:
                caf = m.get("cafeteria", "식당")
                for m_lbl, m_field in (("조식", "breakfast"), ("중식", "lunch"), ("석식", "dinner")):
                    m_val = str(m.get(m_field) or "").strip()
                    if m_val and m_val != "-":
                        preview = format_cafeteria_subtitle(m_val)
                        if preview:
                            items.append(ListItem(title=f"{caf} {m_lbl}", subtitle=preview, tag=m_lbl, link="/home/menu"))
            else:
                corner = m.get("name") or m.get("cornerName") or m.get("restaurant") or "식당"
                menu_text = m.get("menu") or m.get("menuName") or ""
                if menu_text and menu_text != "-":
                    preview = format_cafeteria_subtitle(str(menu_text))
                    if preview:
                        items.append(ListItem(title=str(corner), subtitle=preview, tag=m.get("mealLabel", "식단"), link="/home/menu"))

    if not items:
        return None
    q_str = str(query or "")
    card_title = "🍲 내일의 학식 식단표" if "내일" in q_str else ("🍲 모레의 학식 식단표" if "모레" in q_str else "🍲 오늘의 학식 식단표")
    return ListCard(title=card_title, items=items, footer_text="식당 운영 상황에 따라 조기 품절될 수 있습니다.")


def build_notice_card(data: Optional[Any] = None, query: Optional[str] = None) -> Optional[ListCard]:
    if not data:
        return None
    if isinstance(data, list):
        notices = data
    elif isinstance(data, dict):
        ui_comp = data.get("uiComponent")
        ui_data = ui_comp.get("data") if isinstance(ui_comp, dict) else None
        raw = (
            data.get("rawData")
            or ui_data
            or data.get("contents")
            or data.get("notices")
            or data.get("items")
            or []
        )
        notices = raw if isinstance(raw, list) else []
    else:
        return None

    if query and query.strip():
        q_lower = query.lower().strip()
        if not any(k in q_lower for k in ("공지", "소식", "모집", "안내문", "선발", "대회", "신청", "새소식")):
            q_words = [w for w in re.findall(r"[a-zA-Z0-9가-힣]+", q_lower) if len(w) >= 2 and w not in ("알려줘", "알려", "있어", "어때", "어디", "요건", "자세히", "부탁")]
            if not any(any(w in str(it.get("title", "")).lower() for w in q_words) for it in notices if isinstance(it, dict)):
                return None
    items: List[ListItem] = []
    for n in notices[:4]:
        if isinstance(n, dict):
            notice_id = n.get("id")
            items.append(
                ListItem(
                    title=str(n.get("title") or "공지사항"),
                    subtitle=str(n.get("createDate") or n.get("date") or ""),
                    tag=str(n.get("category") or n.get("subCategory") or "공지"),
                    link=f"/home/notice/{notice_id}" if notice_id else (n.get("url") or n.get("link")),
                )
            )
    if not items:
        return None
    return ListCard(title="📢 인천대학교 최신 공지사항", items=items, footer_text="공지사항을 클릭하면 상세 내용으로 연결됩니다.")


def build_schedule_card(data: Optional[Any] = None) -> Optional[ListCard]:
    if not data:
        return None
    schedules = data if isinstance(data, list) else (
        data.get("rawData")
        or (data.get("uiComponent", {}).get("data") if isinstance(data.get("uiComponent"), dict) else [])
        or data.get("schedules")
        or data.get("items")
        or data.get("contents")
        or []
    )
    items: List[ListItem] = []
    seen = set()
    for s in schedules:
        if not isinstance(s, dict):
            continue
        title = s.get("title") or s.get("content") or "학사일정"
        start = s.get("start") or s.get("startDate") or ""
        end = s.get("end") or s.get("endDate") or ""
        dedup_key = (str(title).strip(), str(start).strip(), str(end).strip())
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        date_str = f"{start} ~ {end}" if end and end != start else str(start)
        items.append(ListItem(title=str(title), subtitle=date_str, tag="일정", link=f"/home/calendar?date={start}" if start else "/home/calendar"))
        if len(items) >= 4:
            break
    if not items:
        return None
    return ListCard(
        title="📅 인천대학교 주요 학사일정",
        items=items,
        footer_text="인천대학교 학사일정 안내 페이지에서 전체 일정을 월별로 확인할 수 있습니다.",
        link=CardLink(label="학사일정 전체보기", route="/home/calendar"),
    )


def build_directory_card(data: Optional[Any] = None) -> Optional[ListCard]:
    if not data:
        return None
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

    items: List[ListItem] = []
    seen = set()
    for c in contacts:
        if not isinstance(c, dict):
            continue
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
        tag = "학과사무실" if is_office else ((c.get("position") or college or detail_aff or "교내연락처")[:8])
        sub_parts = [p for p in (f"📞 {phone}" if phone else "", f"🏢 {location}" if location else "", f"✉️ {c.get('email')}" if c.get("email") else "") if p]
        items.append(ListItem(title=str(name), subtitle=" · ".join(sub_parts) or "연락처 정보", tag=str(tag), link=f"tel:{phone}" if phone else c.get("homepageUrl")))
        if len(items) >= 4:
            break

    if not items:
        return None
    return ListCard(title="📞 교내 전화번호부 및 연락처", items=items, footer_text="전화번호 및 위치 정보를 확인하세요.")


def build_weather_card(data: Optional[Any] = None) -> Optional[MetricCard]:
    if not data or not isinstance(data, dict):
        return None
    w_data = _unwrap_data(data)
    temp = w_data.get("temp") or w_data.get("temperature") or "--°C"
    if temp and not str(temp).endswith("°C") and str(temp) != "--°C":
        temp = f"{temp}°C"
    sky = w_data.get("sky") or w_data.get("condition") or "맑음"
    pm10 = w_data.get("pm10Grade") or w_data.get("pm10") or w_data.get("airQuality") or "보통"
    rain = w_data.get("rain") or w_data.get("precipitation") or "0mm"
    return MetricCard(
        title="⛅ 송도 캠퍼스 실시간 날씨",
        main_metric=MetricCardItem(label="현재 기온", value=f"{temp}"),
        sub_details=[
            MetricCardItem(label="하늘 상태", value=str(sky)),
            MetricCardItem(label="미세먼지", value=str(pm10)),
            MetricCardItem(label="강수량", value=str(rain)),
        ],
        footer_text="기상청 실시간 송도 캠퍼스 관측 데이터 기반",
    )


def build_club_card(data: Optional[Any] = None) -> Optional[ListCard]:
    if not data:
        return None
    c_raw = _unwrap_data(data) if isinstance(data, dict) else {}
    items_list = c_raw.get("items") or (data.get("items") if isinstance(data, dict) else None) or (data if isinstance(data, list) else [])
    if not items_list:
        return None
    items = [
        ListItem(
            title=str(cl.get("name") or "동아리"),
            subtitle=f"위치: {cl.get('room')}" if cl.get("room") else "인천대학교 중앙동아리",
            tag=str(cl.get("category") or "중앙동아리")[:6],
            link="/home/club",
        )
        for cl in items_list[:5]
        if isinstance(cl, dict)
    ]
    if not items:
        return None
    return ListCard(title="🎯 교내 동아리 목록", items=items, footer_text="동아리 가입 및 상세 활동 내역은 학생회관 동아리방을 방문해 보세요.")


def build_lost_property_card(data: Optional[Any] = None) -> Optional[ListCard]:
    if not data:
        return None
    if isinstance(data, dict):
        lp_raw = _unwrap_data(data)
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
            loc = lp.get("location") or lp.get("place") or ""
            date = lp.get("date") or lp.get("createDate") or ""
            sub_parts = [p for p in (f"위치: {loc}" if loc else "", f"날짜: {date}" if date else "") if p]
            items.append(
                ListItem(
                    title=str(lp.get("title") or lp.get("name") or "습득물/분실물"),
                    subtitle=" · ".join(sub_parts) or "학내 분실물 안내",
                    tag=str(lp.get("status", "보관중"))[:6],
                    link="/home/lost-property",
                )
            )
    if not items:
        return None
    return ListCard(title="📦 학내 분실물 및 습득물 목록", items=items, footer_text="분실물 수령 및 문의는 학생지원과 또는 해당 보관 장소를 방문하세요.")


def build_library_card(data: Optional[Any] = None) -> Optional[GenerativeCard]:
    if not data:
        return None
    if isinstance(data, dict) and data.get("component_type"):
        comp_type = data["component_type"]
        link_info = data.get("link") or {"label": "학산도서관 좌석 배정", "route": "/services/library"}
        title_map = {
            "LIBRARY_SEAT_CONFIRM": "학산도서관 좌석 배정 신청 확인",
            "LIBRARY_STUDY_ROOM_CONFIRM": "학산도서관 스터디룸 예약 확인",
            "LIBRARY_STUDY_ROOMS": "학산도서관 스터디룸",
        }
        return ComponentCard(
            type=comp_type,
            title=title_map.get(comp_type, "학산도서관"),
            data=data.get("data") or {},
            link=CardLink(label=link_info.get("label", "도서관"), route=link_info.get("route", "/services/library")),
        )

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
                avail = any(
                    isinstance(m, dict) and m.get("selectable", True) is not False and m.get("class") not in ("disabled", "occupied")
                    for m in slot["minutes"]
                )
                if avail:
                    tl_items.append(ListItem(title=f"{hr:02d}:00 ~ {hr + 1:02d}:00", subtitle=loc_sub, tag="예약 가능", link="/services/library?tab=study"))
            else:
                st = slot.get("startTime") or slot.get("beginTime") or ""
                et = slot.get("endTime") or ""
                avail = slot.get("isAvailable", slot.get("available"))
                tl_items.append(ListItem(title=f"{st} ~ {et}".strip(" ~") or "시간대", subtitle=loc_sub, tag="예약 가능" if avail else "예약 불가", link="/services/library?tab=study"))
        if tl_items:
            return ListCard(title=f"📚 {room_nm} 예약 가능 시간대", items=tl_items[:8], footer_text="원하시는 시간대를 말씀해 주시면 예약을 진행해 드립니다.")
        return None

    raw_rooms = []
    if isinstance(data, dict):
        lib_raw = _unwrap_data(data)
        raw_rooms = lib_raw.get("rooms") or lib_raw.get("list") or data.get("rooms") or []
    elif isinstance(data, list):
        raw_rooms = data

    if raw_rooms and isinstance(raw_rooms[0], dict) and any(k in raw_rooms[0] for k in ("seats", "available_seats", "total_seats")):
        return ComponentCard(
            type="LIBRARY_ROOMS",
            title="학산도서관 실시간 열람실 좌석",
            data={"rooms": raw_rooms},
            link=CardLink(label="학산도서관 바로가기", route="/services/library"),
        )
    return None


def build_campus_watch_card(data: Optional[Any] = None) -> Optional[ComponentCard]:
    if not data:
        return None
    comp_type = data.get("component_type") if isinstance(data, dict) else None
    inner_data = data.get("data") if (isinstance(data, dict) and "data" in data) else data
    inner_dict = inner_data if isinstance(inner_data, dict) else {}
    if comp_type == "LOCAL_WATCH_ACTION":
        target_name = inner_dict.get("targetName", "좌석")
        return ComponentCard(type="LOCAL_WATCH_ACTION", title=f"기기 내 빈자리 감시 ({target_name})", data=inner_dict, link=CardLink(label="학산도서관 좌석", route="/services/library"))
    if comp_type == "CAMPUS_WATCH_LIST":
        return ComponentCard(type="CAMPUS_WATCH_LIST", title="실시간 빈자리 감시 목록", data=inner_dict, link=CardLink(label="감시 목록 관리", route="/mypage/notification/smart-watch"))
    target_name = inner_dict.get("targetName", "힐링존")
    remaining = inner_dict.get("remainingMinutes", 90)
    return ComponentCard(
        type="CAMPUS_WATCH_RESULT",
        title=f"실시간 빈자리 감시 시작 ({target_name})",
        data=inner_dict or {"targetName": target_name, "remainingMinutes": remaining},
        link=CardLink(label="감시 현황 확인하기", route="/mypage/notification/smart-watch"),
    )
