"""
Privacy & Anonymization Engine for INU Agent Core
Enforces 100% Zero-PII (Personally Identifiable Information) leakage.
Strips/masks student names, full student IDs, phone numbers, resident numbers, and emails before sending to LLMs or external RAG systems (INUChat).
"""
import re
from typing import Dict, Any, Optional


# 1. Regex patterns for PII detection
RE_FULL_STUDENT_ID = re.compile(r"\b(19\d{2}|20\d{2})\d{4,6}\b")  # 8~10 digit student IDs (e.g. 202101234)
RE_PHONE_NUMBER = re.compile(r"\b(01[016789]-?\d{3,4}-?\d{4}|01[016789]\d{7,8})\b")
RE_TEL_NUMBER = re.compile(r"\b(032-?\d{3,4}-?\d{4})\b")
RE_RRN = re.compile(r"\b\d{6}-[1-4]\d{6}\b")  # Resident Registration Number
RE_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b")
_PERSON_NAME_STOPWORDS = frozenset({
    "성명", "이름", "학번", "소속", "학과", "학부", "학년", "상태", "재학", "휴학", "수료", "졸업",
    "승인", "인증", "미인증", "관리자", "사용자", "교수", "학우", "선생", "조교", "담당", "담당자",
    "원장", "총장", "학장", "팀장", "상담", "학생", "부모", "보호자", "본인", "회원", "손님", "고객",
    "전공", "연락처", "이메일", "성별", "비고", "구분", "단과대학", "생년월일", "학부생", "대학원생",
    "신입생", "재학생", "휴학생", "졸업생", "수료생", "복학생", "편입생", "유학생", "캠퍼스", "컴퓨터",
    "정보통신", "공지사항", "안내사항", "유의사항", "참고사항", "접수번호", "신청번호", "문서번호",
    "학부모", "교직원", "연구원", "강사", "튜터", "멘토", "멘티", "선배", "후배", "동기", "동문",
    "대표", "회장", "부회장", "위원", "간사", "작성자", "신청자", "예약자", "이용자", "전화번호",
    "휴대폰", "주소", "우편번호", "계좌번호", "은행명", "예금주",
    "지원", "장학지원", "학생지원", "취업지원", "학습지원", "진로지원", "행정지원", "기술지원",
    "국적", "영문성명", "신청일",
})
_INST_SUFFIX_RE = re.compile(
    r"(?:사항|번호|학부|학과|대학|캠퍼스|센터|본부|관리|시스템|프로그램|교과목|위원회|장학금|기숙사|도서관|박물관|대학원|사무실|행정실|연구실)$"
)
RE_BRACKETED_WELCOME_NAME = re.compile(
    r"\[[ \t]{0,6}([가-힣]{2,5})(?:[ \t]{0,4}\([^)\]\r\n]{1,25}\))?[ \t]{0,6}\][ \t]{0,4}님(?=[ \t]{0,6}(?:환영|안녕|로그아웃|logout|마이페이지|\||$))",
    re.IGNORECASE,
)
RE_PLAIN_WELCOME_NAME = re.compile(
    r"([가-힣]{2,5})(?:[ \t]{0,4}\([ \t]{0,4}(?:19|20)\d{6,8}[ \t]{0,4}\))?[ \t]{0,4}님(?=[ \t]{0,6}(?:환영|안녕|로그아웃|logout|마이페이지|\|))",
    re.IGNORECASE,
)
RE_STUDENT_ID_PAIRED_NAME = re.compile(
    r"([가-힣]{2,5})([ \t]{0,4}\([ \t]{0,4}(?:19|20)\d{6,8}[ \t]{0,4}\))"
)
RE_LABEL_ADJACENT_NAME = re.compile(
    r"((?:성명|학생명|신청자명|이름)(?:[ \t]{0,4}\([ \t]{0,4}학번[ \t]{0,4}\))?[ \t]{0,4}[|:][ \t]{0,4})([가-힣]{2,5})(?=[ \t]{0,4}(?:\(|[|\r\n]|$))"
)


def _is_likely_person_name(candidate: str) -> bool:
    return bool(candidate) and candidate not in _PERSON_NAME_STOPWORDS and not _INST_SUFFIX_RE.search(candidate)


def sanitize_text(text: str, *, preserve_campus_email: bool = False) -> str:
    """
    Sanitize raw user text or prompt content by masking all personal identifiers.
    Converts full student IDs (e.g. 202101234) to matriculation year only (e.g. 2021학번).
    When preserve_campus_email=True (public campus web/directory snapshots), keeps @inu.ac.kr
    and @*.inu.ac.kr official contact addresses while still masking external personal emails.
    """
    if not text:
        return ""

    # Convert full student IDs to year format (e.g., 202101234 -> 2021학번)
    def _replace_student_id(match):
        full_id = match.group(0)
        year = full_id[:4]
        return f"{year}학번"

    def _replace_email(match):
        email = match.group(0)
        domain = email.rsplit("@", 1)[-1].lower()
        if preserve_campus_email and (domain == "inu.ac.kr" or domain.endswith(".inu.ac.kr")):
            return email
        return "[이메일]"

    def _replace_welcome_name(match):
        return "[사용자]님" if _is_likely_person_name(match.group(1)) else match.group(0)

    def _replace_paired_name(match):
        return f"[사용자]{match.group(2)}" if _is_likely_person_name(match.group(1)) else match.group(0)

    def _replace_label_name(match):
        return f"{match.group(1)}[사용자]" if _is_likely_person_name(match.group(2)) else match.group(0)

    # Mask name patterns paired with student IDs / banners before converting 9-digit student IDs
    sanitized = RE_BRACKETED_WELCOME_NAME.sub(_replace_welcome_name, text)
    sanitized = RE_PLAIN_WELCOME_NAME.sub(_replace_welcome_name, sanitized)
    sanitized = RE_STUDENT_ID_PAIRED_NAME.sub(_replace_paired_name, sanitized)
    sanitized = RE_LABEL_ADJACENT_NAME.sub(_replace_label_name, sanitized)
    sanitized = RE_FULL_STUDENT_ID.sub(_replace_student_id, sanitized)
    sanitized = RE_RRN.sub("[주민번호비식별화]", sanitized)
    sanitized = RE_PHONE_NUMBER.sub("[개인전화번호]", sanitized)
    sanitized = RE_EMAIL.sub(_replace_email, sanitized)

    return sanitized


def sanitize_academic_record(raw_record: Dict[str, Any]) -> Dict[str, Any]:
    """
    Extract only strictly non-identifiable academic metrics from raw portal ERP data.
    Strips real name, full student ID, phone number, email, and resident info.
    """
    if not isinstance(raw_record, dict):
        return {}

    # Extract entry year only (e.g. "2021" from studentId="202101234" or entryYear="2021")
    raw_id = str(raw_record.get("studentId") or raw_record.get("id") or raw_record.get("stdNo") or "").strip()
    raw_entry = str(raw_record.get("entryYear") or "").strip()

    entry_year = ""
    if raw_entry and raw_entry[:4].isdigit():
        entry_year = raw_entry[:4]
    elif raw_id and len(raw_id) >= 4 and raw_id[:4].isdigit():
        entry_year = raw_id[:4]

    dept = raw_record.get("departmentName") or raw_record.get("deptName") or raw_record.get("department") or ""
    college = raw_record.get("collegeName") or raw_record.get("colgNm") or ""
    status = raw_record.get("enrollmentStatus") or raw_record.get("status") or ""
    change = raw_record.get("latestEnrollmentChange") or ""
    sem = raw_record.get("completedSemesterCount") or raw_record.get("completedSemesterName") or ""
    credits = raw_record.get("acquiredCredits") or raw_record.get("totalCredits") or ""
    gpa = raw_record.get("gradeAverage") or raw_record.get("gpa") or ""
    advisor = raw_record.get("advisorProfessorName") or raw_record.get("profNm") or raw_record.get("advisor") or ""

    status_display = status
    if change and change != status:
        status_display = f"{status} ({change})"

    # Return pure non-PII record
    return {
        "departmentName": dept,
        "collegeName": college,
        "enrollmentStatus": status_display,
        "completedSemesterCount": sem,
        "acquiredCredits": credits,
        "gradeAverage": gpa,
        "entryYear": entry_year,
        "advisor": advisor,
    }


def build_anonymized_academic_summary(clean_record: Dict[str, Any]) -> str:
    """
    Builds LLM-safe academic grounding summary without any names, full student IDs, or personal phone numbers.
    """
    dept = clean_record.get("departmentName", "")
    colg = clean_record.get("collegeName", "")
    status_display = clean_record.get("enrollmentStatus", "")
    sem = clean_record.get("completedSemesterCount", "")
    credits = clean_record.get("acquiredCredits", "")
    gpa = clean_record.get("gradeAverage", "")
    entry = clean_record.get("entryYear", "")
    advisor = clean_record.get("advisor", "")

    advisor_hint = ""
    if advisor:
        advisor_hint = f"- 지도교수: {advisor} 교수님\n"

    dept_label = f"{colg} {dept}".strip() if colg else dept

    return (
        f"\n[포털 종합정보(ERP) 학생 학적 연동 데이터 (비식별화 완료)]:\n"
        f"- 소속: {dept_label}\n"
        f"- 학적 상태: {status_display}" + (f" (이수 학기: {sem})" if sem else "") + "\n"
        f"- 취득 학점: {credits}학점 (평점 평균: {gpa})\n"
        f"- 입학 정보: {entry}학번\n"
        + advisor_hint
        + "- [응답 지침]: 학생의 성명/이름이나 학번 등 개인 식별 정보는 일체 제공되지 않습니다. 특정 이름을 부르지 말고 질문에 대해 명확하고 정중하게 필요한 학사 정보를 바로 안내하세요.\n"
    )
