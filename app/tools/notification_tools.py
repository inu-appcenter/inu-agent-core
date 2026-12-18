"""
Notification and Settings Agent Tools for inu-agent-core
Migrated from inu-portal-server actions:
- ACTION_MANAGE_REMINDER
- ACTION_DAILY_BRIEF
- ACTION_NOTICE_KEYWORD
- ACTION_MY_SETTINGS
"""
import json
import logging
from datetime import date
from typing import Any, Dict, List, Optional
import httpx

from app.agent import dates as agent_dates
from app.core.config import settings
from app.tools.base import BaseTool

logger = logging.getLogger("inu-agent-core.tools.notification")


def _extract_clean_token(context: Optional[Dict[str, Any]]) -> str:
    if not context:
        return ""
    raw = (
        context.get("auth")
        or context.get("authorization")
        or context.get("accessToken")
        or context.get("access_token")
        or context.get("token")
        or ""
    )
    return str(raw).replace("Bearer ", "").strip() if raw else ""


class ManageReminderTool(BaseTool):

    """
    맞춤 푸시 알림 예약 및 관리 도구 (ACTION_MANAGE_REMINDER)
    """
    def __init__(self):
        self.name = "action_manage_reminder"
        self.description = "특정 시각에 캠퍼스 정보(학식, 날씨, 버스 등)나 개인 리마인더(면담, 과제 제출, 일정 확인 등)를 보내는 맞춤 푸시 알림을 생성, 조회, 수정, 삭제합니다. '평일 11시 반에 학식 알려줘', '내일 9시 면담 알려줘' 같은 요청은 예약 작업이 아니라 이 도구를 쓰세요."
        self.category = "REMINDER"
        self.parameters_schema = {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["CREATE", "LIST", "DELETE", "TOGGLE"],
                    "description": "수행할 작업 (CREATE: 알림 생성, LIST: 목록 조회, DELETE: 삭제, TOGGLE: On/Off 변경)"
                },
                "targetTime": {
                    "type": "string",
                    "description": "알림 시각 (HH:mm 형식, 예: '11:30', '08:00')"
                },
                "targetTool": {
                    "type": "string",
                    "enum": ["CAFETERIA", "WEATHER", "BUS", "NOTICE", "REMINDER"],
                    "description": "알림으로 발송할 대상 데이터 도구 (일반 개인 리마인더/일정/메모는 REMINDER)"
                },
                "title": {
                    "type": "string",
                    "description": "알림 제목 (예: '점심 학식 알림', '등교 버스 알림')"
                },
                "repeatType": {
                    "type": "string",
                    "enum": ["WEEKDAYS", "EVERYDAY", "ONCE"],
                    "description": "반복 주기 (WEEKDAYS: 평일, EVERYDAY: 매일, ONCE: 1회)"
                },
                "targetDate": {
                    "type": "string",
                    "description": "1회(ONCE) 알림일 때 실행 날짜 (YYYY-MM-DD 형식, 예: '2026-12-15')"
                },
                "toolParams": {
                    "type": "object",
                    "description": "도구 실행에 전달할 세부 파라미터 (예: 식당명, 정류소명 등)"
                },
                "schedulesJson": {
                    "type": "string",
                    "description": "INTIP 루틴 다중 스케줄 JSON 문자열 (예: 수업 전/공강/지정 시각 트리거)"
                },
                "reminderId": {
                    "type": "integer",
                    "description": "삭제 또는 토글할 알림 ID"
                },
                "enabled": {
                    "type": "boolean",
                    "description": "토글 시 활성화 여부"
                }
            },
            "required": ["action"]
        }

    def get_schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters_schema,
            }
        }

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Any:
        base_url = settings.INU_PORTAL_SERVER_URL.rstrip("/")
        action = arguments.get("action", "LIST").upper()
        
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "inu-agent-core/0.1.0",
        }
        clean_token = _extract_clean_token(context)
        if not clean_token:
            return {
                "error": "INTIP 루틴·알림 설정은 INTIP 앱 계정이 필요합니다. (Status: 401)",
                "hint": "INTIP 앱의 [마이페이지 > 알림 설정]에서 루틴을 관리하거나 INTIP 앱에서 다시 요청해 주세요.",
                "status_code": 401,
                "auth_required": True,
            }

        headers["Auth"] = clean_token
        headers["Authorization"] = f"Bearer {clean_token}"

        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                if action == "LIST":
                    res = await client.get(f"{base_url}/api/agent/reminders", headers=headers)
                elif action == "CREATE":
                    target_time = str(arguments.get("targetTime") or "08:30").strip()
                    repeat_type = str(arguments.get("repeatType") or "WEEKDAYS").upper()
                    raw_tool = str(arguments.get("targetTool") or "").strip().upper()
                    target_tool = raw_tool or ("REMINDER" if repeat_type == "ONCE" else "CAFETERIA")
                    title = arguments.get("title") or (
                        "맞춤 리마인더" if target_tool == "REMINDER" else f"{target_tool} 알림"
                    )
                    tool_params = dict(arguments.get("toolParams")) if isinstance(arguments.get("toolParams"), dict) else {}
                    target_date = str(arguments.get("targetDate") or "").strip()
                    if target_date:
                        try:
                            parsed_target = date.fromisoformat(target_date)
                        except ValueError:
                            return {"error": f"날짜 형식({target_date})이 올바르지 않습니다. YYYY-MM-DD 형식으로 입력해 주세요."}
                        today = agent_dates.today_kst()
                        if parsed_target < today:
                            wd = agent_dates.WEEKDAYS[today.weekday()]
                            return {
                                "error": f"지정한 날짜({target_date})는 이미 지난 날짜입니다. (오늘: {today.isoformat()} {wd}요일)",
                                "hint": "오늘 이후 날짜로 다시 지정해 주세요.",
                            }
                    if target_date and "targetDate" not in tool_params:
                        tool_params["targetDate"] = target_date
                    payload = {
                        "title": title,
                        "targetTime": target_time,
                        "repeatType": repeat_type,
                        "targetTool": target_tool,
                        "toolParamsJson": json.dumps(tool_params, ensure_ascii=False),
                        "route": "/mypage/notification/daily-brief?tab=agent",
                    }
                    if target_date:
                        payload["targetDate"] = target_date
                    if arguments.get("schedulesJson"):
                        payload["schedulesJson"] = str(arguments.get("schedulesJson"))
                    res = await client.post(f"{base_url}/api/agent/reminders", json=payload, headers=headers)
                elif action == "DELETE":
                    rem_id = arguments.get("reminderId")
                    if not rem_id:
                        return {"error": "삭제할 알림 ID(reminderId)가 필요합니다."}
                    res = await client.delete(f"{base_url}/api/agent/reminders/{rem_id}", headers=headers)
                elif action == "TOGGLE":
                    rem_id = arguments.get("reminderId")
                    enabled = arguments.get("enabled", True)
                    if not rem_id:
                        return {"error": "토글할 알림 ID(reminderId)가 필요합니다."}
                    res = await client.patch(
                        f"{base_url}/api/agent/reminders/{rem_id}/toggle",
                        params={"enabled": enabled},
                        headers=headers
                    )
                else:
                    res = await client.get(f"{base_url}/api/agent/reminders", headers=headers)
                
                if res.status_code >= 400:
                    return {"error": f"서버 응답 오류 (Status: {res.status_code})", "action": action, "persisted": False}

                data = res.json()
                inner = data.get("data", data)
                if action == "CREATE" and inner is None:
                    return {"error": "알림 생성 응답이 비어 있습니다. 저장 여부를 확인해 주세요.", "action": action, "persisted": False}
                return inner
            except Exception as ex:
                logger.warning(f"ManageReminderTool failed: {ex}")
                return {"error": str(ex), "action": action}


class DailyBriefTool(BaseTool):
    """
    데일리 브리프 설정 도구 (ACTION_DAILY_BRIEF)
    """
    def __init__(self):
        self.name = "action_daily_brief"
        self.description = "매일 아침 시간표 및 학사일정을 요약해 보내주는 데일리 브리프의 수신 시각, On/Off, 일정 범위를 조회하거나 변경합니다. '매일 아침 오늘 일정 정리해줘' 같은 요청은 예약 작업이 아니라 이 도구로 켜세요."
        self.category = "DAILY_BRIEF"
        self.parameters_schema = {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["GET", "UPDATE"],
                    "description": "GET: 현재 설정 조회, UPDATE: 설정 변경"
                },
                "time": {
                    "type": "string",
                    "description": "수신 시각 (HH:mm 형식, 예: '08:30', '08:00')"
                },
                "enabled": {
                    "type": "boolean",
                    "description": "데일리 브리프 활성화 여부"
                },
                "scope": {
                    "type": "string",
                    "enum": ["ALL", "SCHOOL_ONLY", "DEPT_ONLY"],
                    "description": "일정 브리핑 범위 (ALL: 전체, SCHOOL_ONLY: 학교만, DEPT_ONLY: 학과만)"
                }
            },
            "required": ["action"]
        }

    def get_schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters_schema,
            }
        }

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Any:
        base_url = settings.INU_PORTAL_SERVER_URL.rstrip("/")
        action = arguments.get("action", "GET").upper()
        
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "inu-agent-core/0.1.0",
        }
        clean_token = _extract_clean_token(context)
        if not clean_token:
            return {
                "error": "INTIP 루틴·알림 설정은 INTIP 앱 계정이 필요합니다. (Status: 401)",
                "hint": "INTIP 앱의 [마이페이지 > 알림 설정]에서 루틴을 관리하거나 INTIP 앱에서 다시 요청해 주세요.",
                "status_code": 401,
                "auth_required": True,
            }

        headers["Auth"] = clean_token
        headers["Authorization"] = f"Bearer {clean_token}"

        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                if action == "UPDATE":
                    curr_settings = {}
                    try:
                        get_resp = await client.get(f"{base_url}/api/daily-brief/settings", headers=headers)
                        if get_resp.status_code == 200:
                            curr_data = get_resp.json()
                            curr_settings = curr_data.get("data", {}) if isinstance(curr_data, dict) else {}
                    except (httpx.HTTPError, ValueError) as exc:
                        logger.debug(f"[DailyBriefTool] Prefetch current settings failed: {exc}")

                    target_time = str(arguments.get("time") or arguments.get("targetTime") or curr_settings.get("timetableDailyBriefTime") or "08:30").strip()
                    enabled = arguments.get("enabled", True)
                    if isinstance(enabled, str):
                        enabled = enabled.lower() in ["true", "1", "yes", "on"]
                    scope = str(arguments.get("scope") or curr_settings.get("scheduleScope") or "ALL").upper()
                    if scope not in ["ALL", "SCHOOL_ONLY", "DEPT_ONLY"]:
                        scope = "ALL"

                    payload = {
                        "timetableAlertEnabled": curr_settings.get("timetableAlertEnabled", True),
                        "timetablePreAlertEnabled": curr_settings.get("timetablePreAlertEnabled", True),
                        "timetablePreAlertMinutes": curr_settings.get("timetablePreAlertMinutes", 10),
                        "timetableDailyBriefEnabled": enabled,
                        "timetableDailyBriefTime": target_time,
                        "scheduleAlertEnabled": enabled,
                        "scheduleDailyBriefTime": target_time,
                        "scheduleScope": scope,
                    }
                    res = await client.put(f"{base_url}/api/daily-brief/settings", json=payload, headers=headers)
                else:
                    res = await client.get(f"{base_url}/api/daily-brief/settings", headers=headers)

                if res.status_code >= 400:
                    return {"error": f"서버 응답 오류 (Status: {res.status_code})"}
                
                data = res.json()
                return data.get("data", data)
            except Exception as ex:
                logger.warning(f"DailyBriefTool failed: {ex}")
                return {"error": str(ex)}


class NoticeKeywordTool(BaseTool):
    """
    공지 키워드 알림 구독 도구 (ACTION_NOTICE_KEYWORD)
    """
    def __init__(self):
        self.name = "action_notice_keyword"
        self.description = (
            "새로운 공지사항이 올라올 때 알림을 받을 키워드를 등록, 조회, 삭제합니다. "
            "인팁 서버가 학교·학과 공지를 수집하는 즉시 키워드가 맞는 글을 푸시하므로, "
            "'장학 공지 새 글 올라오면 알려줘'처럼 공지 키워드 조건 하나뿐인 요청은 시각을 말했더라도 이 도구로 등록하세요. "
            "등록한 뒤 답에는 '정해진 시각이 아니라 올라오는 즉시 알려 드려요'를 한 줄 넣으세요."
        )
        self.category = "KEYWORD"
        self.parameters_schema = {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["ADD", "LIST", "DELETE"],
                    "description": "ADD: 키워드 등록, LIST: 등록된 키워드 목록, DELETE: 키워드 삭제"
                },
                "keyword": {
                    "type": "string",
                    "description": "등록할 공지 키워드 (예: '장학금', '근로장학생', '수강신청')"
                },
                "category": {
                    "type": "string",
                    "description": "특정 카테고리 한정 (예: '장학금', '학사', '모집')"
                },
                "isExcluded": {
                    "type": "boolean",
                    "description": "제외 키워드 여부 (기본값 false)"
                },
                "keywordId": {
                    "type": "integer",
                    "description": "삭제할 키워드 ID"
                }
            },
            "required": ["action"]
        }

    def get_schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters_schema,
            }
        }

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Any:
        base_url = settings.INU_PORTAL_SERVER_URL.rstrip("/")
        action = arguments.get("action", "LIST").upper()
        
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "inu-agent-core/0.1.0",
        }
        clean_token = _extract_clean_token(context)
        if not clean_token:
            return {
                "error": "INTIP 루틴·알림 설정은 INTIP 앱 계정이 필요합니다. (Status: 401)",
                "hint": "INTIP 앱의 [마이페이지 > 알림 설정]에서 루틴을 관리하거나 INTIP 앱에서 다시 요청해 주세요.",
                "status_code": 401,
                "auth_required": True,
            }

        headers["Auth"] = clean_token
        headers["Authorization"] = f"Bearer {clean_token}"

        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                if action == "ADD":
                    kw = arguments.get("keyword", "").strip()
                    if not kw:
                        return {"error": "등록할 키워드가 없습니다."}
                    params = {"keyword": kw, "isExcluded": arguments.get("isExcluded", False)}
                    if "category" in arguments:
                        params["category"] = arguments["category"]
                    res = await client.post(f"{base_url}/api/keywords", params=params, headers=headers)
                elif action == "DELETE":
                    kw_id = arguments.get("keywordId")
                    if not kw_id:
                        return {"error": "삭제할 키워드 ID(keywordId)가 필요합니다."}
                    res = await client.delete(f"{base_url}/api/keywords/{kw_id}", headers=headers)
                else:
                    res = await client.get(f"{base_url}/api/keywords", headers=headers)

                if res.status_code >= 400:
                    return {"error": f"서버 응답 오류 (Status: {res.status_code})"}
                
                data = res.json()
                result = data.get("data", data)
                if action == "ADD":
                    return {"saved": result, "note": "등록했습니다. 답에 '정해진 시각이 아니라 공지가 올라오는 즉시 알려 드려요'를 한 줄 넣으세요."}
                return result
            except Exception as ex:
                logger.warning(f"NoticeKeywordTool failed: {ex}")
                return {"error": str(ex)}


class MySettingsTool(BaseTool):
    """
    내 맞춤 설정 종합 조회 도구 (ACTION_MY_SETTINGS)
    """
    def __init__(self):
        self.name = "action_my_settings"
        self.description = "사용자가 등록한 공지 키워드 목록, 맞춤 알림 목록, 데일리 브리프 설정을 한 번에 종합 조회합니다."
        self.category = "SETTINGS"
        self.parameters_schema = {
            "type": "object",
            "properties": {},
        }

    def get_schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters_schema,
            }
        }

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Any:
        base_url = settings.INU_PORTAL_SERVER_URL.rstrip("/")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "inu-agent-core/0.1.0",
        }
        clean_token = _extract_clean_token(context)
        if not clean_token:
            return {
                "error": "INTIP 루틴·알림 설정은 INTIP 앱 계정이 필요합니다. (Status: 401)",
                "hint": "INTIP 앱의 [마이페이지 > 알림 설정]에서 루틴을 관리하거나 INTIP 앱에서 다시 요청해 주세요.",
                "status_code": 401,
                "auth_required": True,
            }
        headers["Auth"] = clean_token
        headers["Authorization"] = f"Bearer {clean_token}"

        async with httpx.AsyncClient(timeout=10.0) as client:
            try:
                kw_res = await client.get(f"{base_url}/api/keywords", headers=headers)
                rem_res = await client.get(f"{base_url}/api/agent/reminders", headers=headers)
                brief_res = await client.get(f"{base_url}/api/daily-brief/settings", headers=headers)

                if kw_res.status_code == 401 and rem_res.status_code == 401 and brief_res.status_code == 401:
                    return {
                        "error": "로그인이 필요한 서비스입니다. (Status: 401)",
                        "status_code": 401,
                        "auth_required": True,
                    }

                keywords = kw_res.json().get("data", []) if kw_res.status_code == 200 else []
                reminders = rem_res.json().get("data", []) if rem_res.status_code == 200 else []
                brief = brief_res.json().get("data", {}) if brief_res.status_code == 200 else {}

                return {
                    "keywords": keywords,
                    "reminders": reminders,
                    "dailyBrief": brief,
                }
            except Exception as ex:
                logger.warning(f"MySettingsTool failed: {ex}")
                return {"error": str(ex)}