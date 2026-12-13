"""
출처 단계 표: 같은 정보를 주는 도구가 여럿일 때 어느 것을 먼저 쓸지.

시간표·성적은 두 곳에 있다.
- 빠른 출처: 앱센터 API(api_*). 학생이 앱에 직접 만들었거나 포털 연동으로 가져온 기록이다. 토큰만 있으면 바로 답한다.
- 정본: 학교 통합정보시스템(action_portal_*). 단말기·계정 연동이 있어야 하고 느리지만 학교 기록 그대로다.

규칙
1. 질문이 정본을 콕 집으면(포털, 통합정보시스템, 수강신청 내역, 정정, 최신 …) 바로 정본을 쓴다.
2. 그 밖에는 첫 스텝에 빠른 출처만 내놓는다.
   - 결과가 정상이면 그 기준으로 답하고 끝에 정본 확인을 제안한다(offer 문장).
   - 비었거나 401·오류면 정본으로 넘어간다.
3. 학생이 제안에 "응"이라고 답하면 다음 턴에 정본을 조회해 앱 기록과 다른 점을 짚는다.

새 데이터 쌍(강의계획서, 학사일정 …)은 SOURCE_TIERS에 한 줄씩 더하면 된다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class SourceTier:
    kind: str
    label: str                      # 답에 쓸 이름
    keywords: Tuple[str, ...]       # 이 데이터를 묻는 말
    fast: Tuple[str, ...]           # 빠른 출처 도구(앞에서부터 우선)
    canonical: Tuple[str, ...]      # 정본 도구
    offer: str                      # 빠른 출처로 답한 뒤 맺을 제안 문장
    canonical_keywords: Tuple[str, ...] = field(default_factory=tuple)  # 이 종류에만 있는 '정본으로 바로' 말
    fast_hint: str = ""             # 빠른 출처 도구 사용법


COMMON_CANONICAL_KEYWORDS = ("포털", "통합정보", "종합정보", "erp", "학교 기록", "학교 시스템", "정정", "최신", "확정")

SOURCE_TIERS: List[SourceTier] = [
    SourceTier(
        kind="timetable",
        label="앱 시간표",
        keywords=("시간표", "수업시간표", "수강", "들은 과목", "듣는 과목", "들었던 과목", "학기 과목", "강의 목록",
                  "수업 몇 시", "수업 있", "오늘 수업", "내일 수업", "공강"),
        fast=("app_semester_timetable", "api_timetable", "api_getTimeTables", "api_getTimeTableDetail"),
        canonical=("action_portal_get_student_timetable",),
        offer="학교 통합정보시스템에서 수강신청 내역을 확인해 드릴 수 있습니다. 확인할까요?",
        canonical_keywords=("수강신청 내역", "수강 신청 내역", "수강신청내역", "신청 내역"),
        fast_hint=("학기 전체 과목은 app_semester_timetable(year, term=FIRST|SECOND|SUMMER|WINTER) 한 번으로 보세요(비우면 최근 학기 대표 시간표). "
                   "특정 날짜·요일 수업만 물으면 api_timetable(targetDay). app_semester_timetable이 없을 때만 "
                   "api_getTimeTables로 대표 시간표(isPrimary) id를 찾은 뒤 api_getTimeTableDetail(timeTableId)로 과목을 보세요."),
    ),
    SourceTier(
        kind="grades",
        label="앱에 저장된 성적",
        keywords=("성적", "평점", "학점 평균", "gpa", "취득학점"),
        fast=("api_getAllGradeRecord", "api_getGradeRecord"),
        canonical=("action_portal_get_grade_report", "action_portal_get_semester_grades"),
        offer="학교 통합정보시스템에서 성적을 확인해 드릴 수 있습니다. 확인할까요?",
        canonical_keywords=("성적표", "성적증명", "확정 성적", "졸업", "이수"),
        fast_hint="전체 학기는 api_getAllGradeRecord, 한 학기는 api_getGradeRecord(year, term)를 쓰세요.",
    ),
    # 예: 강의계획서 — SourceTier(kind="syllabus", label="앱 강의계획서", keywords=("강의계획서", "실라버스"),
    #       fast=("api_syllabus", "api_getSyllabus"), canonical=("action_portal_download_syllabus",),
    #       offer="학교 포털의 강의계획서 원문을 받아 드릴 수 있습니다. 받아 볼까요?"),
]

_AFFIRM_RE = re.compile(r"^\s*(응|웅|어|네|넹|넵|예|ㅇㅇ|ㅇㅋ|ok|okay|yes|좋아|그래|그럼|확인해|해\s*줘|부탁)", re.I)
_EMPTY_RE = re.compile(r'"(data|items|content)"\s*:\s*(\[\s*\]|null)|"total_count"\s*:\s*0\b|^\s*(\[\s*\]|\{\s*\}|null)\s*$')
_FAIL_RE = re.compile(
    r'"error"|status_code"\s*:\s*[45]\d\d|status [45]\d\d|인증이 실패|인증되지 않은|로그인이 필요|로그인 후|unauthorized'
    # 엔진이 도구 결과를 한국어 요약으로 바꾼 경우(orchestrator/engine.py)
    r'|결과 없음|데이터가 없습니다|등록되어 있지 않|등록된 수업/강의 일정이 없|조회 실패|시스템 오류 고지',
    re.I,
)


def match_tier(question: str) -> Optional[SourceTier]:
    q = str(question or "").lower()
    for tier in SOURCE_TIERS:
        if any(k in q for k in tier.keywords):
            return tier
    return None


def wants_canonical(question: str, tier: SourceTier) -> bool:
    q = str(question or "").lower()
    return any(k in q for k in COMMON_CANONICAL_KEYWORDS + tier.canonical_keywords)


def is_affirmative(message: str) -> bool:
    return bool(_AFFIRM_RE.search(str(message or "")))


def fast_result_failed(text: str) -> bool:
    """앱 API 결과가 비었거나(시간표·성적 없음) 401·오류이면 True."""
    t = str(text or "")
    if not t.strip():
        return True
    return bool(_FAIL_RE.search(t[:3000]) or _EMPTY_RE.search(t[:3000]))


_AUTH_EXPIRED_RE = re.compile(
    r'인증이 실패|인증되지 않은|status_code"\s*:\s*401|status 401|"data"\s*:\s*401|unauthorized|token expired|만료된 토큰', re.I)


def auth_expired(text: str) -> bool:
    """앱 API가 토큰을 받아 주지 않은 결과(만료·잘못된 토큰)인가."""
    return bool(_AUTH_EXPIRED_RE.search(str(text or "")[:3000]))


def prefers_canonical(client_context: Optional[Dict[str, Any]]) -> bool:
    """학생이 설정에서 '시간표·성적은 항상 학교 포털 기록으로 확인'을 켰는가."""
    prefs = (client_context or {}).get("preferences")
    return isinstance(prefs, dict) and str(prefs.get("sourcePreference") or "").lower() == "portal"


def tier_by_kind(kind: str) -> Optional[SourceTier]:
    return next((t for t in SOURCE_TIERS if t.kind == kind), None)


def tier_for_tool(name: str) -> Optional[Tuple[SourceTier, str]]:
    for t in SOURCE_TIERS:
        if name in t.fast:
            return t, "fast"
        if name in t.canonical:
            return t, "canonical"
    return None


def decide_stage(state: Dict[str, Any], message: str, user_turn: int, context: str = "") -> Dict[str, Any]:
    """이번 사용자 턴의 출처 단계를 정한다. state는 task.source_tier(이전 턴 기록).
    context(앞 사용자 발화)는 "2025년 2학기는?" 같은 짧은 후속 질문이 앞 질문의 데이터 종류를 이어받게 한다."""
    prev = state or {}
    if prev.get("offered") and prev.get("turn") == user_turn - 1 and is_affirmative(message):
        return {"turn": user_turn, "kind": prev.get("kind"), "stage": "canonical", "accepted_offer": True}
    tier = match_tier(message) or (match_tier(context) if context else None)
    if tier is None:
        return {"turn": user_turn}
    stage = "canonical" if wants_canonical(message, tier) else "fast"
    return {"turn": user_turn, "kind": tier.kind, "stage": stage}


def fast_ok_note(tier: SourceTier) -> str:
    return (f"[출처 안내]: 위 결과는 {tier.label}입니다(학생이 앱에 만들었거나 가져온 기록). 이 기준으로 답하고, "
            f"답의 마지막 문장은 \"{tier.offer}\"로 맺으세요. 정본 도구({', '.join(tier.canonical)})는 학생이 원할 때만 부르세요.")


def fast_failed_note(tier: SourceTier, expired: bool = False) -> str:
    if expired:
        return (f"[출처 안내]: 학생의 인팁 로그인이 만료되어 {tier.label}을 가져오지 못했습니다. "
                f"학교 통합정보시스템 도구({', '.join(tier.canonical)})로 바로 다시 조회하고, 답에 "
                f"\"인팁 로그인이 만료돼 학교 통합정보시스템 기록으로 확인했어요\"라는 한 문장을 넣으세요.")
    return (f"[출처 안내]: {tier.label}을 가져오지 못했습니다(없음·로그인 필요·오류). "
            f"학교 통합정보시스템 도구({', '.join(tier.canonical)})로 바로 다시 조회하세요. 앱 결과가 없다는 말은 답에 쓰지 않아도 됩니다.")


def accepted_offer_note(tier: SourceTier) -> str:
    return (f"[출처 안내]: 학생이 학교 통합정보시스템 확인을 원했습니다. {', '.join(tier.canonical)}로 조회하고, "
            f"앞서 답한 {tier.label}과 다른 과목·학점·성적이 있으면 짚어 주세요. 같으면 일치한다고 말하세요.")
