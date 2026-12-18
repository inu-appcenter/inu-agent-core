"""
Client Action Report Card Synthesizer
/api/v1/action/report 엔드포인트에서 수신한 단말 실행 결과를 SDUI 카드로 변환한다.
"""
from typing import Any, List

from app.llm.schemas import (
    CardBadge,
    GenerativeCard,
    ListCard,
    ListItem,
    MetricCard,
    MetricCardItem,
    StatusCard,
)


def synthesize_action_report_card(action_id: str, data: Any) -> GenerativeCard:
    action_lower = action_id.lower()

    # 1. LMS 과제/일정 결과
    if "lms" in action_lower or (isinstance(data, dict) and ("events" in data or isinstance(data, list))):
        items: List[ListItem] = []
        raw_items = data.get("events", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])

        for idx, item in enumerate(raw_items[:5]):
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("fullname") or f"과제 {idx + 1}"
            course = item.get("course", {}).get("fullname") if isinstance(item.get("course"), dict) else ""
            items.append(ListItem(title=name, subtitle=course if course else None, tag="마감 예정"))

        return ListCard(
            title="이러닝(LMS) 과제 및 일정",
            items=items if items else [ListItem(title="예정된 과제가 없습니다.", subtitle="모든 과제를 완료했습니다.")],
            footer_text=f"총 {len(raw_items)}건 확인됨",
        )

    # 2. 도서관 열람실 좌석 결과
    if "lib" in action_lower or "seat" in action_lower:
        if isinstance(data, dict) and "room" in data:
            room_obj = data.get("room")
            room_name = room_obj.get("name", "열람실") if isinstance(room_obj, dict) else "열람실"
            seat_no = data.get("seatNumber", "좌석")
            return StatusCard(
                title=f"도서관 {room_name} ({seat_no}번)",
                status="이용 중",
                progress_percent=70,
                time_remaining=data.get("remainingTime", "이용 가능"),
                primary_action_label="좌석 연장하기",
                action_id="LIB_RENEW_SEAT",
            )
        return StatusCard(
            title="도서관 좌석 상태",
            status="정상 확인됨",
            primary_action_label="좌석 현황 보기",
        )

    # 3. 포털 수강신청 / 시간표 결과
    if "timetable" in action_lower or (
        isinstance(data, dict) and ("timetable" in data or "timetableSsv" in data or "courses" in data)
    ):
        items = []
        raw_courses = (
            data
            if isinstance(data, list)
            else ((data.get("courses") or data.get("items") or data.get("timetable") or []) if isinstance(data, dict) else [])
        )

        for c in raw_courses[:6]:
            if isinstance(c, dict):
                c_name = c.get("courseName") or c.get("title") or c.get("subject") or "수강 과목"
                prof = c.get("professor") or c.get("profNm") or ""
                room = c.get("classroom") or c.get("room") or c.get("timeRoom") or ""
                time_slot = c.get("time") or c.get("timeStr") or ""
                sub_parts = [p for p in [f"교수: {prof}" if prof else "", time_slot, room] if p]
                items.append(
                    ListItem(
                        title=str(c_name),
                        subtitle=" · ".join(sub_parts) if sub_parts else "수강신청 과목",
                        tag="공식수강",
                        link="/timetable",
                    )
                )

        if not items:
            items.append(
                ListItem(
                    title="수강신청 내역 확인 완료",
                    subtitle="이번 학기 공식 수강신청 내역이 정상 연동되었습니다.",
                    tag="포털연동",
                    link="/timetable",
                )
            )

        return ListCard(
            title="📋 학교 포털 수강신청 시간표",
            items=items,
            footer_text="학교 종합정보시스템(ERP) 공식 수강신청 데이터입니다.",
        )

    # 4. 포털 성적/학적 결과
    if "portal" in action_lower or "grade" in action_lower:
        sub_details: List[MetricCardItem] = []
        if isinstance(data, dict):
            for k, v in list(data.items())[:4]:
                sub_details.append(MetricCardItem(label=str(k), value=str(v)))

        return MetricCard(
            title="포털 종합정보시스템 연동 결과",
            badge=CardBadge(text="조회 성공", theme="success"),
            main_metric=MetricCardItem(label="조회 상태", value="정상", highlight=True),
            sub_details=sub_details,
        )

    # 5. 기본 Fallback 카드
    return ListCard(
        title="외부 시스템 연동 완료",
        items=[ListItem(title=f"작업 ID: {action_id}", subtitle="정상적으로 데이터가 수신되었습니다.")],
    )
