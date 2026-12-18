"""
단말기 P2P 액션 콜백 및 백그라운드 웹 탐색 재개 핸들러
"""
import json
import re
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple
from uuid import uuid4

from app.core.anonymizer import (
    build_anonymized_academic_summary,
    sanitize_academic_record,
    sanitize_text,
)
from app.core.logging import logger
from app.core.ssv_parser import format_tm_gbn, normalize_action_callback_data
from app.llm.client import llm_client
from app.llm.schemas import AgentStreamEvent, ChatActionCallbackRequest
from app.orchestrator.card_synthesizer import CardSynthesizer
from app.orchestrator.prompts import get_system_prompt_for_client
from app.orchestrator.session_store import action_session_store
from app.orchestrator.shared import (
    append_history_messages,
    format_academic_context_suffix,
    is_contact_query,
    portal_auth_prompt_text,
    stream_llm_synthesis,
)
from app.orchestrator.tool_display import resolve_tool_display_name
from app.tools.campus_client_browse import CampusClientBrowseTool
from app.tools.registry import tool_registry

_REGULATION_KEYWORDS = (
    "졸업요건", "졸업 요건", "졸업기준", "졸업 기준", "졸업학점", "졸업 학점",
    "졸업 가능", "졸업가능", "졸업논문", "졸업시험", "조기졸업",
    "복수전공", "부전공", "연계전공", "전과", "학칙", "규정",
    "휴학", "복학", "제적", "학사경고", "재수강", "이수학점",
    "교양", "전공필수", "전필", "전선",
)


def format_browse_snapshot(raw_snapshot: Any) -> str:
    """BROWSER_SNAPSHOT 페이로드를 본문 우선 순서로 정제하고 PII를 마스킹한다."""
    if isinstance(raw_snapshot, dict) and ("text" in raw_snapshot or "links" in raw_snapshot):
        parts: List[str] = []
        url = str(raw_snapshot.get("url") or "").strip()
        title = str(raw_snapshot.get("title") or "").strip()
        if url:
            parts.append(f"URL: {url}")
        if title:
            parts.append(f"Title: {title}")

        body_text = str(raw_snapshot.get("text") or "").strip()
        if body_text:
            lines = [ln.strip() for ln in body_text.splitlines() if ln.strip()]
            parts.append("[페이지 본문]\n" + "\n".join(lines)[:4500])

        raw_links = raw_snapshot.get("links")
        if isinstance(raw_links, list) and raw_links:
            seen_urls = set()
            link_lines: List[str] = []
            for lk in raw_links:
                if not isinstance(lk, dict):
                    continue
                lk_url = str(lk.get("url") or "").strip()
                lk_text = str(lk.get("text") or "").strip()
                if not lk_url or lk_url in seen_urls:
                    continue
                seen_urls.add(lk_url)
                link_lines.append(f"- {lk_text or '(링크)'}: {lk_url}")
                if len(link_lines) >= 35:
                    break
            if link_lines:
                parts.append("[주요 링크]\n" + "\n".join(link_lines)[:2000])

        formatted = "\n\n".join(parts)
    elif isinstance(raw_snapshot, (dict, list)):
        formatted = json.dumps(raw_snapshot, ensure_ascii=False)[:6500]
    else:
        formatted = str(raw_snapshot)[:6500]

    sanitized = sanitize_text(formatted)
    sanitized = re.sub(r"\b(?:19|20)\d{7}\b", "[학번 마스킹]", sanitized)
    sanitized = re.sub(
        r"([가-힣]{2,4})\s*(?:\([^)]{1,15}\))?\s*님(?=\s*(?:환영|안녕|로그아웃|마이페이지|\||$))",
        "[사용자]님",
        sanitized,
    )
    return sanitized[:6500]


def _resolve_callback_domain(action_id_lower: str) -> str:
    if any(kw in action_id_lower for kw in ("timetable", "sreg", "tlsn")):
        return "TIMETABLE"
    if any(kw in action_id_lower for kw in ("grade", "mrks")):
        return "GRADE"
    if any(kw in action_id_lower for kw in ("lms", "assign", "course")):
        return "LMS"
    if any(kw in action_id_lower for kw in ("library", "lib", "seat")):
        return "LIBRARY"
    return "PORTAL"


def _is_empty_domain_data(domain: str, data: Any) -> bool:
    if domain == "TIMETABLE":
        raw = data if isinstance(data, list) else (
            data.get("courses") or data.get("items") or data.get("timetable") or []
        ) if isinstance(data, dict) else []
        return not raw
    if domain == "GRADE":
        sem = data.get("semesterGrades", []) if isinstance(data, dict) else []
        crs = data.get("courseGrades", []) if isinstance(data, dict) else []
        return not sem and not crs
    if domain == "LMS":
        events = data.get("events", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        return not events
    return not data


def _build_grade_summary_lines(data: Dict[str, Any]) -> List[str]:
    lines = ["\n[학교 종합정보시스템(ERP) 성적 공식 조회 데이터]:"]
    target_yy = data.get("targetYear", "")
    target_tm = data.get("targetSemester", "")
    sem_grades = data.get("semesterGrades") or []
    crs_grades = data.get("courseGrades") or []
    credit_sum = data.get("creditSummary") or {}

    target_courses = [
        c for c in crs_grades
        if (not target_yy or c.get("year") == target_yy)
        and (not target_tm or c.get("semester") == target_tm)
    ]
    if target_yy and target_tm:
        term_label = f"{target_yy}년 {format_tm_gbn(target_tm)}"
        if target_courses:
            lines.append(f"- {term_label} 성적 공시 여부: 공시됨 ({len(target_courses)}과목)")
        else:
            lines.append(f"- {term_label} 성적 공시 여부: 아직 {term_label} 성적이 공시되지 않았습니다 (0과목).")
    if credit_sum:
        lines.append(
            f"- 누적 취득학점 요약: 총 {credit_sum.get('totalCredits', '0')}학점 "
            f"(전공 {credit_sum.get('majorCredits', '0')}학점, 교양 {credit_sum.get('generalCredits', '0')}학점)"
        )
    if sem_grades:
        lines.append("- 최근 학기별 성적:")
        for sg in sem_grades[-4:]:
            lines.append(
                f"  • {sg.get('semesterName')}: 신청 {sg.get('appliedCredits')}학점 / 취득 {sg.get('acquiredCredits')}학점, "
                f"평점평균 {sg.get('averageScore')} (누적 평점 {sg.get('cumulativeAverageScore')})"
            )
    display_courses = target_courses if target_courses else crs_grades[-10:]
    if display_courses:
        lines.append("- 과목별 성적 내역:")
        for cg in display_courses[:10]:
            lines.append(
                f"  • [{cg.get('semesterName')}] {cg.get('courseName')} ({cg.get('credits')}학점): "
                f"등급 {cg.get('grade') or '-'} (평점 {cg.get('score') or '-'})"
            )
    lines.append(
        "- [응답 지침]: 위 공식 성적 조회 데이터를 바탕으로 이번 학기 성적 공시 여부와 성적 내역을 직접 안내하세요. "
        "절대로 '성적 조회를 지원하지 않습니다'라고 답하지 마세요."
    )
    return lines


def _build_domain_grounding_summary(
    domain: str,
    data: Any,
) -> Tuple[List[str], Optional[str], Optional[Dict[str, Any]]]:
    lines: List[str] = []
    advisor_name: Optional[str] = None
    clean_record: Optional[Dict[str, Any]] = None

    if domain == "TIMETABLE":
        lines.append("\n[학교 포털 수강신청 시간표 공식 데이터]:")
        raw_courses = data if isinstance(data, list) else (
            data.get("courses") or data.get("items") or data.get("timetable") or []
        ) if isinstance(data, dict) else []
        if raw_courses:
            for c in raw_courses:
                if isinstance(c, dict):
                    c_name = c.get("courseName") or c.get("title") or c.get("subject") or "과목"
                    prof = c.get("professor") or c.get("profNm") or "미지정"
                    time_str = c.get("time") or c.get("classTime") or c.get("timeStr") or "시간미정"
                    room = c.get("classroom") or c.get("room") or c.get("timeRoom") or "강의실미정"
                    lines.append(f"- {c_name}: 담당교수={prof}, 시간={time_str}, 강의실={room}")
        else:
            lines.append("- 이번 학기 등록된 수강신청 내역이 없습니다.")
    elif domain == "GRADE" and isinstance(data, dict):
        lines.extend(_build_grade_summary_lines(data))
    elif domain == "PORTAL":
        if isinstance(data, dict):
            clean_record = sanitize_academic_record(data)
            advisor_name = (
                clean_record.get("advisor")
                or data.get("advisorProfessorName")
                or data.get("advisor")
                or data.get("profNm")
            )
            lines.append(build_anonymized_academic_summary(clean_record))
        else:
            lines.append("\n[학교 종합정보시스템(ERP) 학적 기본 데이터]:")
            lines.append(f"- 데이터: {sanitize_text(str(data))}")
    elif domain == "LMS":
        lines.append("\n[이러닝(LMS) 과제 및 강의 데이터]:")
        events = data.get("events", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        for ev in events[:5]:
            if isinstance(ev, dict):
                ev_name = ev.get("name") or ev.get("fullname") or "과제"
                lines.append(f"- 과제/일정: {ev_name}")

    return lines, advisor_name, clean_record


async def _stream_failure_and_done(
    domain: str,
    domain_display_name: str,
    orig_query: str,
    err_msg: str,
    err_code: str,
    client_ctx: Dict[str, Any],
) -> AsyncGenerator[AgentStreamEvent, None]:
    err_code_upper = str(err_code or "").upper()
    if err_code_upper in ("AUTH_REQUIRED", "NO_CREDENTIALS") or "로그인이 필요" in err_msg:
        yield AgentStreamEvent(
            event_type="STATUS", status_id=f"tool_{domain.lower()}",
            status_title=f"{domain_display_name} 연동 필요", status_category=domain, status_state="completed",
        )
        auth_card = CardSynthesizer.synthesize_for_domain(domain=domain, data="AUTH_REQUIRED", query=orig_query)
        if auth_card:
            yield AgentStreamEvent(event_type="CARD", card=auth_card)
        yield AgentStreamEvent(
            event_type="TOKEN",
            content=portal_auth_prompt_text(bool(client_ctx.get("isApp", False))),
        )
        yield AgentStreamEvent(event_type="DONE")
        return

    yield AgentStreamEvent(
        event_type="STATUS", status_id=f"tool_{domain.lower()}",
        status_title=f"{domain_display_name} 조회 실패", status_category=domain, status_state="failed",
    )
    fail_card = CardSynthesizer.synthesize_for_domain(
        domain=domain, data={"status": "FETCH_FAILED", "message": err_msg}, query=orig_query
    )
    if fail_card:
        yield AgentStreamEvent(event_type="CARD", card=fail_card)
    yield AgentStreamEvent(
        event_type="TOKEN",
        content=f"학교 시스템(ERP/포털) 연동 중 오류가 발생했습니다: {err_msg}\n잠시 후 다시 시도해 주세요.",
    )
    yield AgentStreamEvent(event_type="DONE")


async def _chain_regulation_rag(
    clean_record: Dict[str, Any],
    orig_query: str,
) -> AsyncGenerator[Tuple[AgentStreamEvent, bool], None]:
    inuchat_tool = tool_registry.get_tool("inuai_knowledge_search")
    if not inuchat_tool or not hasattr(inuchat_tool, "stream_execute"):
        return

    inu_question = sanitize_text(orig_query) + format_academic_context_suffix(clean_record)
    dept_label = clean_record.get("departmentName") or "소속 학과"
    entry_label = f"{clean_record['entryYear']}학번" if clean_record.get("entryYear") else ""
    status_prefix = f"{dept_label} {entry_label}".strip()

    logger.info(f"[MULTI_HOP_CHAIN] Chaining PORTAL -> inuai_knowledge_search ({status_prefix})")
    yield (
        AgentStreamEvent(
            event_type="STATUS", status_id="inuchat_chain_search",
            status_title=f"{status_prefix} 학칙·졸업요건 지식베이스 검색 중...",
            status_category="INU_AI_KNOWLEDGE", status_state="running",
        ),
        False,
    )

    tokens_emitted = 0
    try:
        async for token, is_done, full_acc, citations in inuchat_tool.stream_execute({"question": inu_question}):
            if token:
                tokens_emitted += 1
                yield (AgentStreamEvent(event_type="TOKEN", content=token), False)
            if is_done:
                yield (
                    AgentStreamEvent(
                        event_type="STATUS", status_id="inuchat_chain_search",
                        status_title=f"{status_prefix} 학칙·졸업요건 지식베이스 확인 완료",
                        status_category="INU_AI_KNOWLEDGE", status_state="completed",
                    ),
                    False,
                )
                if citations:
                    cit_card = CardSynthesizer.synthesize_for_domain(
                        domain="INU_AI_KNOWLEDGE",
                        data={"citations": citations, "rag_answer": full_acc},
                        query=orig_query,
                    )
                    if cit_card:
                        yield (AgentStreamEvent(event_type="CARD", card=cit_card), False)
        if tokens_emitted > 0:
            yield (AgentStreamEvent(event_type="DONE"), True)
    except Exception as ex:
        logger.warning(f"Error chaining PORTAL -> inuai_knowledge_search: {ex}")
        yield (
            AgentStreamEvent(
                event_type="STATUS", status_id="inuchat_chain_search",
                status_title="학칙·졸업요건 지식베이스 조회 실패",
                status_category="INU_AI_KNOWLEDGE", status_state="failed",
            ),
            False,
        )


def _extract_contacts_list(dir_res: Any) -> List[Dict[str, Any]]:
    if isinstance(dir_res, dict) and "error" not in dir_res:
        return (
            dir_res.get("contents")
            or dir_res.get("items")
            or dir_res.get("contacts")
            or (dir_res.get("data", {}).get("contents") if isinstance(dir_res.get("data"), dict) else [])
            or (dir_res.get("data") if isinstance(dir_res.get("data"), list) else [])
            or []
        )
    return dir_res if isinstance(dir_res, list) else []


async def _chain_advisor_contact(
    advisor_name: str,
    orig_query: str,
    client_name: str,
    tool_summary_lines: List[str],
) -> AsyncGenerator[AgentStreamEvent, None]:
    logger.info(f"[MULTI_HOP_CHAIN] Chaining to api_directory for advisor '{advisor_name}'")
    yield AgentStreamEvent(
        event_type="STATUS", status_id="contact_chain_search",
        status_title=f"{advisor_name} 교수님 교내 연락처 및 연구실 조회 중...",
        status_category="DIRECTORY", status_state="running",
    )

    dir_tool = (
        tool_registry.get_tool("api_searchDirectory")
        or tool_registry.get_tool("api_getDirectory")
        or tool_registry.get_tool("api_directory")
    )
    contacts: List[Dict[str, Any]] = []
    if dir_tool:
        try:
            dir_res = await dir_tool.execute(
                {"query": advisor_name},
                {"client": client_name, "auth": "", "authorization": "", "query": advisor_name},
            )
            dir_card = CardSynthesizer.synthesize_for_domain(
                domain="DIRECTORY", tool_name=dir_tool.name, data=dir_res, query=orig_query
            )
            if dir_card:
                yield AgentStreamEvent(event_type="CARD", card=dir_card)
            contacts = _extract_contacts_list(dir_res)
            tool_summary_lines.append(f"\n[교내 전화번호부 {advisor_name} 교수님 연락처 검색 결과]:")
            if contacts:
                for c in contacts[:3]:
                    if isinstance(c, dict):
                        c_name = c.get("name") or advisor_name
                        c_dept = c.get("detailAffiliation") or c.get("affiliation") or c.get("dept") or c.get("department") or ""
                        c_tel = c.get("phoneNumber") or c.get("officePhoneNumber") or c.get("telephone") or c.get("phone") or c.get("tel") or "전화번호 미등록"
                        c_email = c.get("email") or ""
                        c_pos = c.get("position") or "교수"
                        c_duties = c.get("duties") or ""
                        c_loc = c.get("officeLocation") or c.get("location") or c.get("room") or ""
                        line = f"- {c_name} {c_pos} ({c_dept}): 📞 {c_tel}" + (f", ✉️ {c_email}" if c_email else "") + (f", 위치: {c_loc}" if c_loc else "")
                        if c_duties:
                            line += f" ({c_duties.split(chr(10))[0]})"
                        tool_summary_lines.append(line)
                chain_title, chain_state = f"{advisor_name} 교수님 연락처 확인 완료", "completed"
            else:
                tool_summary_lines.append(f"- {advisor_name} 교수님의 공식 등록 연락처가 교내 전화번호부 DB에 확인되지 않았습니다.")
                chain_title, chain_state = f"{advisor_name} 교수님 연락처 결과 없음", "empty"
            yield AgentStreamEvent(
                event_type="STATUS", status_id="contact_chain_search",
                status_title=chain_title, status_category="DIRECTORY", status_state=chain_state,
            )
        except Exception as ex:
            logger.warning(f"Error running chained api_directory: {ex}")
            yield AgentStreamEvent(
                event_type="STATUS", status_id="contact_chain_search",
                status_title=f"{advisor_name} 교수님 전화번호부 조회 실패",
                status_category="DIRECTORY", status_state="failed",
            )

    if not contacts:
        search_tool = (
            tool_registry.get_tool("api_unifiedSearch")
            or tool_registry.get_tool("api_search")
            or tool_registry.get_tool("unifiedSearch")
        )
        if search_tool:
            yield AgentStreamEvent(
                event_type="STATUS", status_id="contact_chain_unified",
                status_title=f"전화번호부 미등록으로 전 도메인 통합 검색({advisor_name}) 대체 탐색 중...",
                status_category="SEARCH", status_state="running",
            )
            try:
                s_res = await search_tool.execute(
                    {"q": advisor_name, "query": advisor_name},
                    {"client": client_name, "auth": "", "authorization": ""},
                )
                if isinstance(s_res, dict) and "error" not in s_res and s_res:
                    tool_summary_lines.append(f"\n[인천대학교 전 도메인 통합 검색 대체 결과 ({advisor_name})]:")
                    s_summary = s_res.get("summary") or ""
                    tool_summary_lines.append(s_summary or json.dumps(s_res.get("data") or s_res, ensure_ascii=False)[:1000])
                    yield AgentStreamEvent(
                        event_type="STATUS", status_id="contact_chain_unified",
                        status_title=f"전 도메인 통합 검색({advisor_name}) 확인 완료",
                        status_category="SEARCH", status_state="completed",
                    )
                else:
                    yield AgentStreamEvent(
                        event_type="STATUS", status_id="contact_chain_unified",
                        status_title=f"전 도메인 통합 검색({advisor_name}) 결과 없음",
                        status_category="SEARCH", status_state="empty",
                    )
            except Exception as s_ex:
                logger.warning(f"Error running chained unified search: {s_ex}")
                yield AgentStreamEvent(
                    event_type="STATUS", status_id="contact_chain_unified",
                    status_title=f"전 도메인 통합 검색({advisor_name}) 조회 실패",
                    status_category="SEARCH", status_state="failed",
                )


async def resume_stream_with_action_result(
    callback: ChatActionCallbackRequest,
) -> AsyncGenerator[AgentStreamEvent, None]:
    """단말기 P2P 액션 결과를 정규화·카드화하고 필요 시 후속 조회를 연결해 최종 답변을 스트리밍한다."""
    logger.info(
        f"[ACTION_RESUME_START] action_id={callback.action_id} "
        f"success={callback.success} session_id={callback.session_id} "
        f"query='{(callback.original_message or '')[:40]}'"
    )

    act_id_lower = callback.action_id.lower()
    if act_id_lower.startswith("act_browse_") or "starinu" in act_id_lower:
        async for ev in resume_browse_action(callback):
            yield ev
        return

    domain = _resolve_callback_domain(act_id_lower)
    domain_display_name = resolve_tool_display_name(domain, callback.action_id)
    orig_query = callback.original_message or ""

    if not callback.success:
        err_msg = callback.error_message or "학교 공식 시스템 연동 중 일시적인 오류가 발생했습니다."
        logger.warning(f"[ACTION_RESUME_FAILED] action_id={callback.action_id} error={err_msg}")
        async for ev in _stream_failure_and_done(
            domain, domain_display_name, orig_query, err_msg, callback.error_code or "", callback.client_context or {}
        ):
            yield ev
        return

    data, parse_error = normalize_action_callback_data(domain, callback.data or {})
    if parse_error:
        logger.warning(f"[ACTION_RESUME_PARSE_FAILED] action_id={callback.action_id} domain={domain} error={parse_error}")
        yield AgentStreamEvent(
            event_type="STATUS", status_id=f"tool_{domain.lower()}",
            status_title=f"{domain_display_name} 조회 실패", status_category=domain, status_state="failed",
        )
        fail_card = CardSynthesizer.synthesize_for_domain(
            domain=domain, data={"status": "FETCH_FAILED", "message": parse_error}, query=orig_query
        )
        if fail_card:
            yield AgentStreamEvent(event_type="CARD", card=fail_card)
        yield AgentStreamEvent(event_type="TOKEN", content=f"{parse_error}\n포털 계정 연동 상태를 확인한 뒤 다시 시도해 주세요.")
        yield AgentStreamEvent(event_type="DONE")
        return

    is_empty_data = _is_empty_domain_data(domain, data)
    yield AgentStreamEvent(
        event_type="STATUS", status_id=f"tool_{domain.lower()}",
        status_title=f"{domain_display_name} 결과 없음" if is_empty_data else f"{domain_display_name} 확인 완료",
        status_category=domain, status_state="completed",
    )

    cb_is_app = bool((callback.client_context or {}).get("isApp", False))
    card = CardSynthesizer.synthesize_for_domain(domain=domain, data=data, query=orig_query, is_app=cb_is_app)
    if card:
        yield AgentStreamEvent(event_type="CARD", card=card)

    tool_summary_lines, advisor_name, clean_record = _build_domain_grounding_summary(domain, data)

    if domain == "PORTAL" and any(kw in orig_query for kw in _REGULATION_KEYWORDS) and clean_record:
        finished = False
        async for ev, is_done in _chain_regulation_rag(clean_record, orig_query):
            yield ev
            if is_done:
                finished = True
        if finished:
            return

    if is_contact_query(orig_query) and advisor_name:
        async for ev in _chain_advisor_contact(advisor_name, orig_query, callback.client, tool_summary_lines):
            yield ev

    system_prompt = get_system_prompt_for_client(
        callback.client, tool_summary="\n".join(tool_summary_lines), is_app=cb_is_app
    )
    synthesis_messages: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    append_history_messages(synthesis_messages, callback.history)
    synthesis_messages.append({"role": "user", "content": orig_query or "학교 시스템에서 조회된 내역을 친절하게 안내해줘."})

    async for ev in stream_llm_synthesis(
        synthesis_messages,
        empty_fallback_text="학교 시스템 데이터 조회를 완료하였습니다.",
        error_log_prefix="[ACTION_RESUME_ERROR]",
    ):
        yield ev


def _pick_starinu_hop2_url(raw_snapshot: Dict[str, Any], orig_query: str, visited_urls: List[str]) -> Optional[str]:
    snap_url = str(raw_snapshot.get("url") or "").lower()
    snap_links = raw_snapshot.get("links") or []
    if "starinu.inu.ac.kr/index.do" not in snap_url or not isinstance(snap_links, list):
        return None
    q_low = orig_query.lower()
    if "자율" in q_low:
        preferred = ["outsi", "자율비교과"]
    elif "소그룹" in q_low or "스터디" in q_low:
        preferred = ["strcri", "소그룹"]
    elif "동아리" in q_low:
        preferred = ["club", "동아리"]
    elif "마일리지" in q_low or "유니포인트" in q_low:
        preferred = ["mileage", "point", "마일리지", "유니포인트", "imng"]
    else:
        preferred = ["icmpnsbjt", "비교과신청", "nsbjtpgm", "findicmp", "aply", "list", "board", "교내비교과", "imng"]

    for allow_static_html in (False, True):
        for tok in preferred:
            for lk in snap_links:
                if not isinstance(lk, dict):
                    continue
                lk_url = str(lk.get("url") or "")
                lk_text = str(lk.get("text") or "").lower()
                if not lk_url or lk_url in visited_urls:
                    continue
                if not allow_static_html and "/ptfol/html/" in lk_url.lower():
                    continue
                if tok in lk_url.lower() or tok in lk_text:
                    return lk_url
    return None


async def _handle_browse_failure(callback: ChatActionCallbackRequest) -> AsyncGenerator[AgentStreamEvent, None]:
    status_id = "tool_campus_browse"
    err_msg = callback.error_message or "학교 웹사이트 백그라운드 탐색 중 오류가 발생했습니다."
    err_code_upper = str(callback.error_code or "").upper()
    if err_code_upper in ("AUTH_REQUIRED", "NO_CREDENTIALS") or "로그인이 필요" in err_msg or "연동이 필요" in err_msg:
        yield AgentStreamEvent(
            event_type="STATUS", status_id=status_id, status_title="인천대학교 통합 로그인 필요",
            status_category="CAMPUS_BROWSE", status_state="completed",
        )
        auth_card = CardSynthesizer.synthesize_for_domain(
            domain="PORTAL", data="AUTH_REQUIRED", query=callback.original_message or ""
        )
        if auth_card:
            yield AgentStreamEvent(event_type="CARD", card=auth_card)
        yield AgentStreamEvent(
            event_type="TOKEN",
            content=portal_auth_prompt_text(bool((callback.client_context or {}).get("isApp", False))),
        )
        yield AgentStreamEvent(event_type="DONE")
        return

    yield AgentStreamEvent(
        event_type="STATUS", status_id=status_id, status_title="사이트 백그라운드 탐색 실패",
        status_category="CAMPUS_BROWSE", status_state="failed",
    )
    yield AgentStreamEvent(event_type="TOKEN", content=f"웹페이지 탐색 중 오류가 발생했습니다: {err_msg}")
    yield AgentStreamEvent(event_type="DONE")


async def _continue_browse_hops(
    callback: ChatActionCallbackRequest,
    saved_state: Dict[str, Any],
    raw_snapshot: Any,
    sanitized_snapshot: str,
    orig_query: str,
    accumulated_summary: str,
) -> AsyncGenerator[Tuple[Optional[AgentStreamEvent], str, bool], None]:
    """스냅샷 수신 후 최대 3홉까지 추가 탐색 여부를 LLM으로 판단하고 다음 액션을 발송한다."""
    visited_urls: List[str] = list(saved_state.get("visited_urls") or [])
    current_hop: int = int(saved_state.get("hop") or 1)
    messages: List[Dict[str, Any]] = list(saved_state["messages"])

    last_tc_id = next(
        (m["tool_calls"][-1].get("id") for m in reversed(messages) if isinstance(m, dict) and m.get("role") == "assistant" and m.get("tool_calls")),
        None,
    )
    if last_tc_id:
        messages.append({"role": "tool", "tool_call_id": last_tc_id, "name": "campus_client_browse", "content": sanitized_snapshot})
    else:
        messages.append({"role": "user", "content": f"[단말기 탐색 결과]:\n{sanitized_snapshot}"})
    messages.append({
        "role": "system",
        "content": "현재 스냅샷이 메인 화면/메뉴 목록이고 실제 개별 프로그램이나 게시글 데이터가 아직 없다면, 링크 목록(links)만 안내하고 멈추지 말고 가장 관련 있는 세부 페이지 URL을 골라 `campus_client_browse`를 한 번 더 호출하세요.",
    })

    browse_tools = [
        t for t in (
            tool_registry.get_tool("lookup_campus_sites"),
            tool_registry.get_tool("campus_web_fetch"),
            tool_registry.get_tool("campus_client_browse"),
        ) if t is not None
    ]
    openai_tools = [t.get_schema() for t in browse_tools]

    for step in range(3 - current_hop):
        try:
            response = await llm_client.chat_with_tools(messages=messages, tools=openai_tools, tool_choice="auto", temperature=0.1)
        except Exception as ex:
            logger.warning(f"[BROWSE_RESUME] chat_with_tools failed at step {step}: {ex}")
            break
        if not response:
            break
        if response.get("thought"):
            yield AgentStreamEvent(event_type="THINKING", thinking=response["thought"]), accumulated_summary, False

        tool_calls = response.get("tool_calls") or []
        if not tool_calls and step == 0 and current_hop == 1 and isinstance(raw_snapshot, dict):
            hop2_url = _pick_starinu_hop2_url(raw_snapshot, orig_query, visited_urls)
            if hop2_url:
                yield (
                    AgentStreamEvent(
                        event_type="THINKING",
                        thinking="STARinU 메인 화면에서 실제 비교과 프로그램 목록 페이지로 한 단계 더 진입합니다.",
                    ),
                    accumulated_summary,
                    False,
                )
                tool_calls = [{
                    "id": f"call_auto_starinu_hop2_{uuid4().hex[:6]}",
                    "type": "function",
                    "function": {"name": "campus_client_browse", "arguments": {"url": hop2_url, "goal": orig_query}},
                }]
        if not tool_calls:
            break

        messages.append(response.get("raw_message") or {
            "role": "assistant", "content": response.get("content") or "", "tool_calls": tool_calls
        })

        for tc in tool_calls:
            tc_id = tc.get("id")
            fn = tc.get("function", {})
            fn_name = fn.get("name", "")
            fn_args = fn.get("arguments", {})
            if isinstance(fn_args, str):
                try:
                    fn_args = json.loads(fn_args)
                except json.JSONDecodeError as dec_err:
                    logger.debug(f"[BROWSE_RESUME] Invalid JSON arguments for {fn_name}: {dec_err}")
                    fn_args = {}

            target_tool = tool_registry.get_tool(fn_name)
            if not target_tool:
                messages.append({"role": "tool", "tool_call_id": tc_id, "name": fn_name, "content": json.dumps({"error": f"Tool {fn_name} not found"}, ensure_ascii=False)})
                continue

            if isinstance(target_tool, CampusClientBrowseTool):
                next_url = str((fn_args or {}).get("url") or "").strip()
                next_goal = str((fn_args or {}).get("goal") or "세부 페이지 확인").strip()
                instr = await target_tool.execute({"url": next_url, "goal": next_goal}, {"client": callback.client})
                if isinstance(instr, dict) and "error" in instr:
                    messages.append({"role": "tool", "tool_call_id": tc_id, "name": fn_name, "content": json.dumps(instr, ensure_ascii=False)})
                    continue
                next_session_id = callback.session_id or f"sess_{uuid4().hex[:8]}"
                instr.session_id = next_session_id
                if next_url:
                    visited_urls.append(next_url)
                if callback.session_id:
                    await action_session_store.delete(callback.session_id, callback.action_id)
                await action_session_store.save(
                    session_id=next_session_id,
                    action_id=instr.action_id,
                    state={
                        "original_message": orig_query,
                        "messages": messages,
                        "hop": current_hop + step + 1,
                        "visited_urls": visited_urls,
                        "tool_summary_text": accumulated_summary,
                        "client": callback.client,
                        "client_context": saved_state.get("client_context") or {},
                    },
                )
                yield AgentStreamEvent(event_type="ACTION_REQUIRED", action=instr), accumulated_summary, True
                yield AgentStreamEvent(event_type="DONE"), accumulated_summary, True
                return

            res = await target_tool.execute(fn_args or {}, {"client": callback.client})
            res_str = json.dumps(res, ensure_ascii=False)[:3500]
            accumulated_summary += f"\n[{target_tool.name} 결과]:\n{res_str}\n"
            messages.append({"role": "tool", "tool_call_id": tc_id, "name": fn_name, "content": res_str})

    yield None, accumulated_summary, False


async def resume_browse_action(
    callback: ChatActionCallbackRequest,
) -> AsyncGenerator[AgentStreamEvent, None]:
    """단말기가 반환한 BROWSER_SNAPSHOT을 받아 추가 탐색 홉 또는 최종 요약 답변을 진행한다."""
    if not callback.success:
        async for ev in _handle_browse_failure(callback):
            yield ev
        return

    yield AgentStreamEvent(
        event_type="STATUS", status_id="tool_campus_browse",
        status_title="백그라운드 페이지 스냅샷 수신 완료",
        status_category="CAMPUS_BROWSE", status_state="completed",
    )

    raw_snapshot = callback.data if callback.data is not None else {}
    sanitized_snapshot = format_browse_snapshot(raw_snapshot)
    saved_state = await action_session_store.load(callback.session_id, callback.action_id) if callback.session_id else None

    orig_query = (saved_state or {}).get("original_message") or callback.original_message or "수집된 학교 웹페이지 정보를 요약해줘."
    prior_summary_raw = str((saved_state or {}).get("tool_summary_text") or "")
    prior_summary = "\n".join(line for line in prior_summary_raw.splitlines() if "[CAMPUS_BROWSE_DISPATCHED]" not in line).strip()
    accumulated_summary = f"{prior_summary}\n[단말기 백그라운드 탐색 스냅샷]:\n{sanitized_snapshot}\n"

    if saved_state and isinstance(saved_state.get("messages"), list) and int(saved_state.get("hop") or 1) < 3:
        async for ev, updated_summary, dispatched_next in _continue_browse_hops(
            callback, saved_state, raw_snapshot, sanitized_snapshot, orig_query, accumulated_summary
        ):
            accumulated_summary = updated_summary
            if ev:
                yield ev
            if dispatched_next:
                return

    if saved_state and callback.session_id:
        await action_session_store.delete(callback.session_id, callback.action_id)

    cb_is_app = bool((callback.client_context or (saved_state or {}).get("client_context") or {}).get("isApp", False))
    accumulated_summary += (
        "\n⚠️ 최종 답변 지침: 백그라운드 탐색은 이미 완료되었습니다. "
        "'확인 중입니다', '잠시만 기다려 주세요' 같은 진행형 문구를 절대 출력하지 말고, "
        "수집된 스냅샷의 실제 데이터와 링크를 바탕으로 바로 답변하세요.\n"
    )
    system_prompt = get_system_prompt_for_client(callback.client, tool_summary=accumulated_summary, is_app=cb_is_app)
    synthesis_messages: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    append_history_messages(synthesis_messages, callback.history)
    synthesis_messages.append({"role": "user", "content": orig_query})

    async for ev in stream_llm_synthesis(
        synthesis_messages,
        empty_fallback_text="수집된 페이지 정보를 바탕으로 안내를 완료했습니다.",
        error_log_prefix="[BROWSE_RESUME_ERROR]",
    ):
        yield ev
