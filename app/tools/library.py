"""
Library Agent Tool for inu-agent-core
Handles real-time seat queries, on-device seat reservation cards (LIBRARY_SEAT_CONFIRM),
and study room reservation cards (LIBRARY_STUDY_ROOM_CONFIRM).
"""
from typing import Dict, Any, List, Optional
import httpx
import re

from app.tools.base import BaseTool
from app.core.logging import logger

ROOM_ID_MAP = {
    "1열람": 1,
    "제1열람": 1,
    "2열람": 2,
    "제2열람": 2,
    "3열람": 3,
    "제3열람": 3,
    "1노트북": 4,
    "제1노트북": 4,
    "3노트북": 124,
    "제3노트북": 124,
    "힐링": 107,
    "힐링존": 107,
}

STUDY_ROOM_CATALOG = [
    {"id": 9, "name": "205호", "location": "중앙관 2층", "quota": "4~8명", "tags": ["전자칠판", "화이트보드"]},
    {"id": 10, "name": "206호", "location": "중앙관 2층", "quota": "4~8명", "tags": ["전자칠판", "화이트보드"]},
    {"id": 11, "name": "207호", "location": "중앙관 2층", "quota": "2~4명", "tags": ["소형 스터디", "모니터"]},
    {"id": 12, "name": "208호", "location": "중앙관 2층", "quota": "2~4명", "tags": ["소형 스터디", "모니터"]},
    {"id": 13, "name": "209호", "location": "중앙관 2층", "quota": "4~8명", "tags": ["화이트보드"]},
    {"id": 14, "name": "305호", "location": "중앙관 3층", "quota": "7~14명", "tags": ["대형 세미나", "빔프로젝터"]},
    {"id": 15, "name": "306호", "location": "중앙관 3층", "quota": "7~14명", "tags": ["대형 세미나", "빔프로젝터"]},
    {"id": 41, "name": "스터디룸-1", "location": "이룸관 3층", "quota": "2~4명", "tags": ["화이트보드"]},
    {"id": 42, "name": "스터디룸-2", "location": "이룸관 3층", "quota": "2~4명", "tags": ["화이트보드"]},
    {"id": 45, "name": "스터디룸-5", "location": "이룸관 3층", "quota": "4~8명", "tags": ["전자칠판", "화이트보드"]},
]


class LibrarySeatTool(BaseTool):
    def __init__(self):
        self.name = "library_reading_rooms_status"
        self.description = (
            "인천대학교 학산도서관 열람실 실시간 잔여 좌석 현황 및 스터디룸 목록/ID를 조회합니다. "
            "실제 좌석 배정이나 스터디룸 예약 실행은 action_lib_* 도구를 사용하세요."
        )
        self.category = "LIBRARY"
        self.api_url = "https://lib.inu.ac.kr/pyxis-api/1/seat-rooms"

    def get_schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "enum": ["SEATS", "STUDY_ROOMS"],
                            "description": "수행 작업: 'SEATS'(열람실 잔여 좌석 조회), 'STUDY_ROOMS'(스터디룸 목록 조회)",
                        },
                        "room_name": {
                            "type": "string",
                            "description": "열람실 또는 스터디룸 명칭 (예: '제1열람실', '제1노트북실', '205호')",
                        },
                        "seat_no": {
                            "type": "string",
                            "description": "배정 희망 좌석 번호 (예: '25', '30', 'A12')",
                        },
                        "room_id": {
                            "type": "integer",
                            "description": "열람실 또는 스터디룸 ID (선택사항)",
                        },
                        "date": {
                            "type": "string",
                            "description": "스터디룸 이용 날짜 (YYYY-MM-DD)",
                        },
                        "begin_time": {
                            "type": "string",
                            "description": "시작 시간 (HH:mm)",
                        },
                        "end_time": {
                            "type": "string",
                            "description": "종료 시간 (HH:mm)",
                        },
                        "only_available": {
                            "type": "boolean",
                            "description": "빈자리가 1석 이상 있는 열람실만 반환할지 여부 (빈자리 감시용)",
                        },
                    },
                    "required": [],
                },
            },
        }

    def _resolve_room_id(self, room_name: str) -> Optional[int]:
        if not room_name:
            return None
        clean = room_name.replace(" ", "")
        for key, val in ROOM_ID_MAP.items():
            if key in clean:
                return val
        return None

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        query = (context.get("query") or arguments.get("query") or "").strip()
        target = (arguments.get("target") or "").upper()
        room_name = (arguments.get("room_name") or "").strip()
        seat_no = (arguments.get("seat_no") or "").strip()
        room_id = arguments.get("room_id")

        # 0. 쿼리 또는 파라미터에서 스터디룸 의도 자동 보정
        is_study_intent = "스터디" in query or "스터디" in room_name or target in ["STUDY_ROOMS", "STUDY_ROOM", "RESERVE_STUDY_ROOM"]

        # 1. 스터디룸 목록 조회 (STUDY_ROOMS)
        # Pyxis /pyxis-api/1/api/rooms는 인증 토큰이 필요하므로 정적 목록을 실시간 데이터처럼 반환하지 않는다.
        if target in ["STUDY_ROOMS", "STUDY_ROOM"] or is_study_intent:
            return {
                "ok": False,
                "executed": False,
                "error": "AUTH_REQUIRED_OR_BROWSER",
                "mode": "STUDY_ROOMS",
                "link": {"label": "학산도서관 스터디룸", "route": "/services/library?tab=study"},
                "message": (
                    "스터디룸 실시간 목록·예약 가능 시간·정원·동반자 등록 조건은 도서관 로그인이 필요합니다. "
                    "단말기 계정 연동이 되어 있으면 action_lib_get_study_rooms로 실시간 목록을 조회하거나 "
                    "browser_open('https://lib.inu.ac.kr')으로 예약 화면을 직접 열어 확인하세요. "
                    "스터디룸 예약 신청은 방별 최소 정원과 동반자 학번 검증이 필요하므로 정형 예약 API 대신 브라우저 화면에서 진행하세요."
                ),
            }

        # 4. 기본: 실시간 열람실 좌석 현황 조회 (SEATS)
        params = {"branchGroupId": 1, "smufMethodCode": "PC"}
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) INTIP-Agent/1.0",
            "Accept": "application/json",
        }

        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(self.api_url, params=params, headers=headers)
                if resp.status_code != 200:
                    return {"error": f"도서관 좌석 서버 응답 오류 (HTTP {resp.status_code})"}

                data = resp.json()
                raw_list = data.get("data", {}).get("list", []) or []

                rooms: List[Dict[str, Any]] = []
                for item in raw_list:
                    r_name = item.get("name", "")
                    if room_name and room_name not in r_name:
                        continue

                    seats = item.get("seats") or {}
                    total = seats.get("total", 0)
                    occupied = seats.get("occupied", 0)
                    available = seats.get("available", 0)
                    if bool(arguments.get("only_available")) and available <= 0:
                        continue

                    rooms.append({
                        "id": item.get("id"),
                        "name": r_name,
                        "title": f"{r_name} (잔여 {available}/{total}석)",
                        "url": "https://lib.inu.ac.kr",
                        "branch": (item.get("branch") or {}).get("name", "학산도서관"),
                        "isChargeable": item.get("isChargeable", True),
                        "total_seats": total,
                        "occupied_seats": occupied,
                        "available_seats": available,
                        "seats": {
                            "total": total,
                            "occupied": occupied,
                            "available": available,
                        },
                    })

                logger.info(f"[LibrarySeatTool] Successfully queried {len(rooms)} reading rooms.")
                return {
                    "mode": "SEATS",
                    "component_type": "LIBRARY_ROOMS",
                    "total_count": len(rooms),
                    "rooms": rooms,
                    "data": {"rooms": rooms},
                    "link": {"label": "학산도서관 바로가기", "route": "/services/library"},
                    "notice": "학산도서관 실시간 좌석 현황 데이터입니다.",
                    "instruction": (
                        "실시간 열람실 좌석 현황입니다. 특정 좌석 배정을 원하면 action_lib_get_room_seats(roomId)로 빈 좌석 seatId를 조회한 뒤 사용자 승인을 받아 action_lib_reserve_seat를 호출할 수 있습니다."
                    ),
                }
        except Exception as e:
            logger.error(f"Failed to query library seat rooms: {e}", exc_info=True)
            return {"error": f"도서관 실시간 좌석 정보를 조회하는 중 오류가 발생했습니다: {str(e)}"}
