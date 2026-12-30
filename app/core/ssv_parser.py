"""
Nexacro SSV Parser & Action Callback Normalizer
Parses raw Nexacro SSV payloads returned by Chrome Extension / Mobile ERP scrapers
into structured domain dictionaries while preserving backward compatibility for
already-parsed JSON objects.
"""
import json
import re
from typing import Any, Dict, List, Optional, Tuple

RECORD_SEPARATOR = "\x1e"
UNIT_SEPARATOR = "\x1f"
NULL_MARKER = "\x03"
ROW_TYPE = "_RowType_"

INU_DEPARTMENT_MAP: Dict[str, Dict[str, str]] = {
    # 인문대학
    "AIA1": {"departmentName": "국어국문학과", "collegeName": "인문대학"},
    "AIB1": {"departmentName": "영어영문학과", "collegeName": "인문대학"},
    "AIE1": {"departmentName": "독어독문학과", "collegeName": "인문대학"},
    "AIF1": {"departmentName": "불어불문학과", "collegeName": "인문대학"},
    "0000793": {"departmentName": "일본지역문화학과", "collegeName": "인문대학"},
    "AID1": {"departmentName": "중어중국학과", "collegeName": "인문대학"},
    # 자연과학대학
    "BKA1": {"departmentName": "수학과", "collegeName": "자연과학대학"},
    "BKB1": {"departmentName": "물리학과", "collegeName": "자연과학대학"},
    "BKC1": {"departmentName": "화학과", "collegeName": "자연과학대학"},
    "BLB1": {"departmentName": "패션산업학과", "collegeName": "자연과학대학"},
    "0000189": {"departmentName": "해양학과", "collegeName": "자연과학대학"},
    # 사회과학대학
    "0000144": {"departmentName": "사회복지학과", "collegeName": "사회과학대학"},
    "0000794": {"departmentName": "미디어커뮤니케이션학과", "collegeName": "사회과학대학"},
    "0000053": {"departmentName": "문헌정보학과", "collegeName": "사회과학대학"},
    "0000054": {"departmentName": "창의인재개발학과", "collegeName": "사회과학대학"},
    # 글로벌정경대학
    "0000698": {"departmentName": "행정학과", "collegeName": "글로벌정경대학"},
    "0000699": {"departmentName": "정치외교학과", "collegeName": "글로벌정경대학"},
    "0000700": {"departmentName": "경제학과", "collegeName": "글로벌정경대학"},
    "0000913": {"departmentName": "Global Trade & Service학부", "collegeName": "글로벌정경대학"},
    "0000704": {"departmentName": "소비자학과", "collegeName": "글로벌정경대학"},
    # 공과대학
    "0000055": {"departmentName": "에너지화학공학과", "collegeName": "공과대학"},
    "EPB1": {"departmentName": "전기공학과", "collegeName": "공과대학"},
    "0000813": {"departmentName": "전자공학부", "collegeName": "공과대학"},
    "EPC1": {"departmentName": "전자공학과", "collegeName": "공과대학"},
    "0000828": {"departmentName": "전자공학전공", "collegeName": "공과대학"},
    "EPG1": {"departmentName": "산업경영공학과", "collegeName": "공과대학"},
    "0000076": {"departmentName": "신소재공학과", "collegeName": "공과대학"},
    "0000459": {"departmentName": "기계공학과", "collegeName": "공과대학"},
    "0000814": {"departmentName": "바이오-로봇시스템공학과", "collegeName": "공과대학"},
    "0000075": {"departmentName": "안전공학과", "collegeName": "공과대학"},
    # 정보기술대학
    "0000077": {"departmentName": "컴퓨터공학부", "collegeName": "정보기술대학"},
    "IAB1": {"departmentName": "정보통신공학과", "collegeName": "정보기술대학"},
    "0000042": {"departmentName": "임베디드시스템공학과", "collegeName": "정보기술대학"},
    # 경영대학
    "JA01": {"departmentName": "경영학부", "collegeName": "경영대학"},
    "0000812": {"departmentName": "데이터과학과", "collegeName": "경영대학"},
    "0000057": {"departmentName": "세무회계학과", "collegeName": "경영대학"},
    # 예술체육대학
    "0000192": {"departmentName": "조형예술학부", "collegeName": "예술체육대학"},
    "0000193": {"departmentName": "한국화전공", "collegeName": "예술체육대학"},
    "0000194": {"departmentName": "서양화전공", "collegeName": "예술체육대학"},
    "0000195": {"departmentName": "디자인학부", "collegeName": "예술체육대학"},
    "0000196": {"departmentName": "공연예술학과", "collegeName": "예술체육대학"},
    "0000815": {"departmentName": "스포츠과학부", "collegeName": "예술체육대학"},
    "0000191": {"departmentName": "운동건강학부", "collegeName": "예술체육대학"},
    # 사범대학
    "0000064": {"departmentName": "국어교육과", "collegeName": "사범대학"},
    "0000065": {"departmentName": "영어교육과", "collegeName": "사범대학"},
    "0000066": {"departmentName": "일어교육과", "collegeName": "사범대학"},
    "0000067": {"departmentName": "수학교육과", "collegeName": "사범대학"},
    "0000068": {"departmentName": "체육교육과", "collegeName": "사범대학"},
    "0000069": {"departmentName": "유아교육과", "collegeName": "사범대학"},
    "0000070": {"departmentName": "역사교육과", "collegeName": "사범대학"},
    "0000071": {"departmentName": "윤리교육과", "collegeName": "사범대학"},
    # 도시과학대학
    "0000073": {"departmentName": "도시행정학과", "collegeName": "도시과학대학"},
    "0000156": {"departmentName": "건설환경공학전공", "collegeName": "도시과학대학"},
    "0000157": {"departmentName": "환경공학전공", "collegeName": "도시과학대학"},
    "0000463": {"departmentName": "도시공학과", "collegeName": "도시과학대학"},
    "0000038": {"departmentName": "도시건축학부", "collegeName": "도시과학대학"},
    "0000160": {"departmentName": "건축공학전공", "collegeName": "도시과학대학"},
    "0000464": {"departmentName": "도시건축학전공", "collegeName": "도시과학대학"},
    # 생명과학기술대학
    "0000184": {"departmentName": "생명과학전공", "collegeName": "생명과학기술대학"},
    "0000185": {"departmentName": "분자의생명전공", "collegeName": "생명과학기술대학"},
    "0000187": {"departmentName": "생명공학전공", "collegeName": "생명과학기술대학"},
    "0000833": {"departmentName": "나노바이오공학전공", "collegeName": "생명과학기술대학"},
    # 융합자유전공 / 동북아 / 법학부
    "0000838": {"departmentName": "자유전공학부", "collegeName": "융합자유전공대학"},
    "0000817": {"departmentName": "동북아국제통상전공", "collegeName": "동북아국제통상물류학부"},
    "0000818": {"departmentName": "스마트물류공학전공", "collegeName": "동북아국제통상물류학부"},
    "0000832": {"departmentName": "IBE전공", "collegeName": "동북아국제통상물류학부"},
    "0000707": {"departmentName": "법학부", "collegeName": "법학부"},
}

SCHREG_MOD_MAP: Dict[str, str] = {
    "0101": "신입학",
    "0102": "편입학",
    "0201": "일반휴학",
    "0202": "군휴학",
    "0301": "일반복학",
    "0302": "제대복학",
    "0501": "자퇴",
    "0601": "제적",
    "0701": "졸업유예",
    "0702": "수료",
    "0801": "졸업",
}

_SSV_SKIP_PREFIXES = ("ErrorCode", "ErrorMsg", "_Const_", "ConstColumnInfo")


def _first_value(row: Dict[str, str], keys: List[str]) -> str:
    for key in keys:
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def parse_ssv_rows(response_body: str, dataset_name: str) -> List[Dict[str, str]]:
    """
    Parse rows from a specific Nexacro SSV Dataset block.
    Returns an empty list if the dataset is not found or has no rows.
    """
    if not response_body or not dataset_name:
        return []

    records = response_body.split(RECORD_SEPARATOR)
    target_header = f"Dataset:{dataset_name}"
    dataset_index = -1

    for i, rec in enumerate(records):
        if rec == target_header:
            dataset_index = i
            break

    if dataset_index < 0:
        return []

    rows: List[Dict[str, str]] = []
    column_names: Optional[List[str]] = None
    has_row_type = False

    for rec in records[dataset_index + 1 :]:
        if not rec:
            continue
        if rec.startswith("Dataset:"):
            break
        if rec.startswith(_SSV_SKIP_PREFIXES):
            continue

        if column_names is None:
            parts = rec.split(UNIT_SEPARATOR)
            parsed_cols: List[str] = []
            for part in parts:
                if not part:
                    continue
                parsed_cols.append(part.split(":")[0])
            if parsed_cols:
                has_row_type = parsed_cols[0] == ROW_TYPE
                column_names = parsed_cols[1:] if has_row_type else parsed_cols
                continue

        if not column_names:
            continue

        tokens = rec.split(UNIT_SEPARATOR)
        start_idx = 1 if (has_row_type or len(tokens) == len(column_names) + 1) else 0
        if len(tokens) < len(column_names) + start_idx:
            continue

        row: Dict[str, str] = {ROW_TYPE: tokens[0]}
        for col_idx, col_name in enumerate(column_names):
            raw_val = tokens[col_idx + start_idx]
            if raw_val in (NULL_MARKER, ""):
                row[col_name] = ""
            else:
                row[col_name] = raw_val
        rows.append(row)

    return rows


def _extract_ssv_envelope(data: Any) -> Tuple[Optional[str], str, Dict[str, str]]:
    """
    Extract (ssv_text, common_codes_ssv, departments_map) from raw SSV strings,
    JSON-encoded SSV envelopes, or dictionary envelopes.
    Returns (None, "", {}) when data is already a structured non-SSV object.
    """
    if isinstance(data, str):
        stripped = data.strip()
        if stripped.startswith("{"):
            try:
                parsed_json = json.loads(stripped)
                if isinstance(parsed_json, dict):
                    return _extract_ssv_envelope(parsed_json)
            except (json.JSONDecodeError, TypeError, ValueError):
                return (data, "", {}) if ("SSV:" in data or "Dataset:" in data) else (None, "", {})
        if "SSV:" in data or "Dataset:" in data:
            return data, "", {}
        return None, "", {}

    if isinstance(data, dict):
        for key in ("ssv", "rawSsv", "timetableSsv"):
            candidate = data.get(key)
            if isinstance(candidate, str):
                common_codes = data.get("commonCodes")
                departments = data.get("departments")
                return (
                    candidate,
                    common_codes if isinstance(common_codes, str) else "",
                    departments if isinstance(departments, dict) else {},
                )

    return None, "", {}


def _lookup_common_code(common_codes: str, dataset_name: str, code_val: str) -> str:
    if not common_codes or not code_val:
        return ""
    target = code_val.strip()
    for item in parse_ssv_rows(common_codes, dataset_name):
        if item.get("code", "").strip() == target:
            label = _first_value(item, ["chnlCdNm", "fullNm", "korCdNm", "codeNm", "remark"])
            if label:
                return label
    return ""


def parse_academic_basic_info(data: Any) -> Optional[Dict[str, Any]]:
    """
    Parse DS_SREG101 academic record from an SSV envelope.
    Excludes raw SSV blobs and sensitive fields (rrn, phone, birthDate).
    """
    ssv, common_codes, departments = _extract_ssv_envelope(data)
    if not ssv or "ErrorCode:int=0" not in ssv:
        return None

    rows = parse_ssv_rows(ssv, "DS_SREG101")
    if not rows:
        return None

    row = rows[0]
    student_id = row.get("stuno", "").strip()
    entry_year = student_id[:4] if len(student_id) >= 4 and student_id[:4].isdigit() else ""

    dept_code = _first_value(row, ["hgCd", "deptCd", "dptCd", "sustCd", "dpmjCd"])
    dept_mapped = INU_DEPARTMENT_MAP.get(dept_code, {}) if dept_code else {}
    dept_from_dict = str(departments.get(dept_code, "")).strip() if dept_code and departments else ""

    department_name = (
        _first_value(row, ["hgNm", "deptNm", "dptNm", "sustNm", "dpmjNm", "dpmjKorNm", "deptKorNm"])
        or dept_from_dict
        or dept_mapped.get("departmentName", "")
    )
    college_name = row.get("colgNm", "").strip() or dept_mapped.get("collegeName", "")

    raw_status = row.get("schregStGbn", "").strip()
    mod_gbn = row.get("flSchregModGbn", "").strip()

    status_from_code = _lookup_common_code(common_codes or ssv, "DS_SCHREG_ST_GBN", raw_status)
    if status_from_code:
        enrollment_status = status_from_code
    elif raw_status in ("10", "1"):
        enrollment_status = "재학"
    elif raw_status in ("20", "2"):
        enrollment_status = "휴학"
    elif raw_status in ("30", "3"):
        enrollment_status = "졸업"
    elif raw_status == "70":
        enrollment_status = "졸업유예" if mod_gbn in ("0701", "07") else "수료"
    else:
        enrollment_status = raw_status

    latest_change = (
        _lookup_common_code(common_codes or ssv, "DS_SCHREG_MOD_GBN", mod_gbn)
        or SCHREG_MOD_MAP.get(mod_gbn, "")
        or mod_gbn
    )

    sem_cnt_raw = row.get("mrksCptnTmCnt", "").strip()
    completed_semester_count = f"{sem_cnt_raw}학기" if sem_cnt_raw else ""

    return {
        "studentId": student_id,
        "entryYear": entry_year,
        "departmentCode": dept_code,
        "departmentName": department_name,
        "collegeName": college_name,
        "enrollmentStatus": enrollment_status,
        "latestEnrollmentChange": latest_change,
        "completedSemesterCount": completed_semester_count,
        "completedSemesterName": row.get("cptnTmNm", "").strip(),
        "acquiredCredits": row.get("acqHp", "").strip(),
        "gradeAverage": row.get("mrksAvg", "").strip(),
        "advisorProfessorName": _first_value(
            row, ["profNm", "profName", "profKorNm", "advProfNm", "advisorNm", "tutProfNm"]
        ),
    }


def _format_timetable_slots(time_info_raw: str) -> Tuple[str, str]:
    """
    Split bracketed Nexacro timeInfo (e.g. '[04-104:월(7-8A)]') into
    human-readable (time_str, classroom_str).
    """
    if not time_info_raw or not time_info_raw.strip():
        return "", ""

    text = time_info_raw.strip()
    bracket_matches = re.findall(r"\[([^\]]+)\]", text)
    if not bracket_matches:
        return text, ""

    time_parts: List[str] = []
    room_parts: List[str] = []
    for inner in bracket_matches:
        inner = inner.strip()
        if ":" in inner:
            loc_part, time_part = inner.split(":", 1)
            time_parts.append(time_part.strip())
            loc_part = loc_part.strip()
            if "-" in loc_part:
                bldg, room = loc_part.split("-", 1)
                bldg_num = bldg.lstrip("0") or bldg
                room_parts.append(f"{bldg_num}호관 {room}호")
            elif loc_part:
                room_parts.append(loc_part)
        else:
            time_parts.append(inner)

    dedup_rooms = list(dict.fromkeys(r for r in room_parts if r))
    return ", ".join(t for t in time_parts if t), ", ".join(dedup_rooms)


def format_tm_gbn(tm_gbn: str) -> str:
    return {
        "10": "1학기",
        "20": "2학기",
        "30": "여름학기",
        "40": "겨울학기",
    }.get(str(tm_gbn or "").strip(), f"{tm_gbn}학기" if tm_gbn else "")


def parse_timetable_courses(data: Any) -> Optional[List[Dict[str, Any]]]:
    """
    Parse DS_COUR760V2 or DS_LIST timetable rows from an SSV envelope.
    Excludes cancelled/deleted enrollments.
    """
    ssv, _, _ = _extract_ssv_envelope(data)
    if not ssv or "ErrorCode:int=0" not in ssv:
        return None

    rows = parse_ssv_rows(ssv, "DS_COUR760V2")
    if not rows:
        rows = parse_ssv_rows(ssv, "DS_LIST")
    courses: List[Dict[str, Any]] = []
    for row in rows:
        status = row.get("delGbn", "신청").strip() or "신청"
        if status in ("취소", "삭제", "C", "Y") or "취소" in status or "삭제" in status:
            continue

        course_name = row.get("scNm", "").strip()
        if not course_name:
            continue

        prof_name = _first_value(row, ["profEmpNm", "profNm"])
        time_info_raw = _first_value(row, ["suupTime", "timeInfo"])
        formatted_time, formatted_room = _format_timetable_slots(time_info_raw)

        courses.append(
            {
                "courseName": course_name,
                "courseCode": row.get("haksuNo", "").strip(),
                "credits": row.get("hp", "0").strip(),
                "professor": prof_name,
                "professorName": prof_name,
                "time": formatted_time or time_info_raw,
                "classroom": formatted_room,
                "timeInfoRaw": time_info_raw,
            }
        )

    return courses


def _parse_credit_number(raw: Any) -> Optional[float]:
    """Parse a credit string into float, returning None if empty or non-numeric."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _format_credit_sum(total: float) -> Any:
    """Format summed credits as int when whole, otherwise rounded float."""
    rounded = round(total, 2)
    return int(rounded) if rounded.is_integer() else rounded


def parse_grade_report(data: Any) -> Optional[Dict[str, Any]]:
    """
    Parse semesterGradesSsv (DS_SCOR400V), courseGradesSsv (DS_SCOR300V1),
    and creditSummarySsv (DS_SCOR300V2) from an ERP batch envelope.
    """
    if isinstance(data, str) and data.strip().startswith("{"):
        try:
            data = json.loads(data.strip())
        except Exception:
            return None
    if not isinstance(data, dict):
        return None

    sem_ssv = data.get("semesterGradesSsv") if isinstance(data.get("semesterGradesSsv"), str) else ""
    crs_ssv = data.get("courseGradesSsv") if isinstance(data.get("courseGradesSsv"), str) else ""
    credit_ssv = data.get("creditSummarySsv") if isinstance(data.get("creditSummarySsv"), str) else ""

    has_valid_sem = bool(sem_ssv and "ErrorCode:int=0" in sem_ssv)
    has_valid_crs = bool(crs_ssv and "ErrorCode:int=0" in crs_ssv)
    if not has_valid_sem and not has_valid_crs:
        return None

    semester_grades: List[Dict[str, Any]] = []
    if has_valid_sem:
        for r in parse_ssv_rows(sem_ssv, "DS_SCOR400V"):
            yy = r.get("yy", "").strip()
            tm = r.get("tmGbn", "").strip()
            semester_grades.append(
                {
                    "year": yy,
                    "semester": tm,
                    "semesterName": f"{yy}년 {format_tm_gbn(tm)}".strip(),
                    "appliedCredits": r.get("aplyHp", "0").strip(),
                    "acquiredCredits": r.get("acqHp", "0").strip(),
                    "averageScore": r.get("avgMrks", "0.0").strip(),
                    "cumulativeAverageScore": r.get("sumMrksAvg", "0.0").strip(),
                    "rank": r.get("totRank", "").strip(),
                }
            )

    course_grades: List[Dict[str, Any]] = []
    if has_valid_crs:
        for r in parse_ssv_rows(crs_ssv, "DS_SCOR300V1"):
            yy = r.get("yy", "").strip()
            tm = r.get("tmGbn", "").strip()
            course_name = r.get("scNm", "").strip()
            if not course_name:
                continue
            course_grades.append(
                {
                    "year": yy,
                    "semester": tm,
                    "semesterName": f"{yy}년 {format_tm_gbn(tm)}".strip(),
                    "courseCode": r.get("scCd", "").strip(),
                    "courseName": course_name,
                    "credits": r.get("hp", "0").strip(),
                    "grade": r.get("mrksGrdGbn", "").strip(),
                    "score": r.get("mrks", "").replace(NULL_MARKER, "").strip(),
                    "isExcluded": r.get("mrksDipsYn", "").strip() == "1",
                }
            )

    credit_summary: Dict[str, str] = {}
    if credit_ssv and "ErrorCode:int=0" in credit_ssv:
        c_rows = parse_ssv_rows(credit_ssv, "DS_SCOR300V2")
        if not c_rows:
            # DS_SCOR300V2 외 다른 데이터셋 이름 fallback
            for rec in credit_ssv.split(RECORD_SEPARATOR):
                if rec.startswith("Dataset:"):
                    ds_name = rec[len("Dataset:"):].strip()
                    if ds_name:
                        c_rows = parse_ssv_rows(credit_ssv, ds_name)
                        if c_rows:
                            break
        if c_rows:
            cr = c_rows[0]
            credit_summary = {
                "totalCredits": _first_value(cr, ["scoTot", "hpTot", "totAcqHp"]) or "0",
                "majorCredits": _first_value(cr, ["scoMj", "mjAcqHp"]) or "0",
                "generalCredits": _first_value(cr, ["scoCul", "culAcqHp"]) or "0",
            }
            for k, v in cr.items():
                if k in ("_RowType_", "stuno", "korNm", "rrn") or not v or not v.strip():
                    continue
                if k not in credit_summary:
                    credit_summary[k] = v.strip()

    grad_ssv = data.get("graduationSsv") if isinstance(data.get("graduationSsv"), str) else ""
    graduation_requirements: List[Dict[str, str]] = []
    if grad_ssv and "ErrorCode:int=0" in grad_ssv:
        for rec in grad_ssv.split(RECORD_SEPARATOR):
            if rec.startswith("Dataset:"):
                ds_name = rec[len("Dataset:"):].strip()
                if ds_name:
                    for row in parse_ssv_rows(grad_ssv, ds_name):
                        clean_row = {
                            k: v.strip()
                            for k, v in row.items()
                            if k not in ("_RowType_", "stuno", "korNm", "rrn", "tel", "hpNo", "email", "addr")
                            and v and v.strip()
                        }
                        if clean_row:
                            graduation_requirements.append(clean_row)
                    if graduation_requirements:
                        break

    counted_semesters = [
        r for r in semester_grades
        if r.get("year") and r.get("semester")
    ]
    sem_acquired_vals = [
        v for v in (_parse_credit_number(r.get("acquiredCredits")) for r in counted_semesters)
        if v is not None
    ]
    sem_applied_vals = [
        v for v in (_parse_credit_number(r.get("appliedCredits")) for r in counted_semesters)
        if v is not None
    ]
    computed_totals: Dict[str, Any] = {
        "semesterCount": len(counted_semesters),
        "totalAcquiredCreditsFromSemesters": _format_credit_sum(sum(sem_acquired_vals)),
        "totalAppliedCreditsFromSemesters": _format_credit_sum(sum(sem_applied_vals)),
        "courseCount": len(course_grades),
    }

    return {
        "reportType": "GRADE_REPORT",
        "targetYear": str(data.get("yy") or "").strip(),
        "targetSemester": str(data.get("tmGbn") or "").strip(),
        "computedTotals": computed_totals,
        "creditSummary": credit_summary,
        "graduationRequirements": graduation_requirements,
        "semesterGrades": semester_grades,
        "courseGrades": course_grades,
    }


def parse_scholarship_records(data: Any) -> Optional[Dict[str, Any]]:
    """Parse Nexacro SSV scholarship payload into structured JSON."""
    if isinstance(data, str):
        stripped = data.strip()
        if stripped.startswith("{"):
            try:
                data = json.loads(stripped)
            except (json.JSONDecodeError, TypeError, ValueError):
                return None
    ssv = ""
    if isinstance(data, dict):
        ssv = (
            data.get("scholarshipSsv")
            or data.get("ssv")
            or data.get("rawSsv")
            or ""
        )
    elif isinstance(data, str):
        ssv = data

    if not isinstance(ssv, str) or "ErrorCode:int=0" not in ssv:
        return None

    rows: List[Dict[str, str]] = []
    for rec in ssv.split(RECORD_SEPARATOR):
        if rec.startswith("Dataset:"):
            ds_name = rec[len("Dataset:"):].strip()
            if ds_name:
                rows = parse_ssv_rows(ssv, ds_name)
                if rows:
                    break

    scholarships: List[Dict[str, str]] = []
    for r in rows:
        clean_row = {
            k: v.strip()
            for k, v in r.items()
            if k not in ("_RowType_", "stuno", "korNm", "rrn", "tel", "hpNo", "email", "addr")
            and v and v.strip()
        }
        if clean_row:
            scholarships.append(clean_row)

    return {
        "reportType": "SCHOLARSHIP",
        "scholarships": scholarships,
        "count": len(scholarships),
        "message": (
            f"장학금 수혜 내역 {len(scholarships)}건이 조회되었습니다."
            if scholarships
            else "조회된 장학금 수혜 내역이 없습니다."
        ),
    }


def parse_tuition_records(data: Any) -> Optional[Dict[str, Any]]:
    """Parse Nexacro SSV tuition payload into structured JSON."""
    if isinstance(data, str):
        stripped = data.strip()
        if stripped.startswith("{"):
            try:
                data = json.loads(stripped)
            except (json.JSONDecodeError, TypeError, ValueError):
                return None
    ssv = ""
    if isinstance(data, dict):
        ssv = (
            data.get("tuitionSsv")
            or data.get("ssv")
            or data.get("rawSsv")
            or ""
        )
    elif isinstance(data, str):
        ssv = data

    if not isinstance(ssv, str) or "ErrorCode:int=0" not in ssv:
        return None

    rows: List[Dict[str, str]] = []
    for rec in ssv.split(RECORD_SEPARATOR):
        if rec.startswith("Dataset:"):
            ds_name = rec[len("Dataset:"):].strip()
            if ds_name:
                rows = parse_ssv_rows(ssv, ds_name)
                if rows:
                    break

    tuitions: List[Dict[str, str]] = []
    sem_labels = {"10": "1학기", "20": "2학기", "30": "여름계절", "40": "겨울계절"}
    for r in rows:
        yy = (r.get("yy") or "").strip()
        tm = (r.get("tmGbn") or "").strip()
        raw_dt = (r.get("flRecivDt") or "").strip()
        paid_date = f"{raw_dt[:4]}-{raw_dt[4:6]}-{raw_dt[6:8]}" if len(raw_dt) >= 8 and raw_dt[:8].isdigit() else raw_dt
        item: Dict[str, str] = {}
        if yy:
            item["year"] = yy
            item["semesterName"] = f"{yy}년 {sem_labels.get(tm, tm)}".strip()
        if r.get("receiveNm"):
            item["status"] = r["receiveNm"].strip()
        if paid_date:
            item["paidDate"] = paid_date
        if r.get("tuitAmtTot") or r.get("tuitAmt"):
            item["tuitionAmount"] = (r.get("tuitAmtTot") or r.get("tuitAmt") or "").strip()
        if r.get("payLessonTotAmt"):
            item["paidAmount"] = r["payLessonTotAmt"].strip()
        if r.get("sch1TotAmt") and r["sch1TotAmt"].strip() != "0":
            item["scholarshipReduction"] = r["sch1TotAmt"].strip()
        if r.get("sch2TotAmt") and r["sch2TotAmt"].strip() != "0":
            item["otherReduction"] = r["sch2TotAmt"].strip()
        if not item:
            item = {
                k: v.strip()
                for k, v in r.items()
                if k not in ("_RowType_", "stuno", "korNm", "rrn", "tel", "hpNo", "email", "addr")
                and v and v.strip()
            }
        if item:
            tuitions.append(item)

    return {
        "reportType": "TUITION",
        "tuitions": tuitions,
        "count": len(tuitions),
        "message": (
            f"등록금 고지 및 납부 내역 {len(tuitions)}건이 조회되었습니다."
            if tuitions
            else "조회된 등록금 내역이 없습니다."
        ),
    }


_PII_FIELDS = frozenset({
    "_RowType_", "stuno", "stdNo", "studentId", "korNm", "rrn", "resNo", "resno", "jumin",
    "tel", "telNo", "hpNo", "handpNo", "mobile", "moblphon", "cellNo", "phone", "email", "addr",
    "birthDate", "birthDt",
})
_PII_FIELDS_LOWER = frozenset(k.lower() for k in _PII_FIELDS)
_ERROR_CODE_REC_RE = re.compile(r"^ErrorCode(?::[^=]+)?=(.*)$")
_ERROR_MSG_REC_RE = re.compile(r"^ErrorMsg(?::[^=]+)?=([\s\S]*)$")


def is_internal_do_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    trimmed = value.strip()
    return bool(
        re.match(r"^/(?!/).*\.do(?:\?|#|$)", trimmed, re.I)
        or re.match(r"^https?://erp\.inu\.ac\.kr(?::\d+)?/.*\.do(?:\?|#|$)", trimmed, re.I)
    )


_PERSON_CONTAINER_KEYS_LOWER = frozenset({"patron", "companions", "companionpatrons"})
_PERSON_NON_PII_SUBCONTAINERS_LOWER = frozenset({"branch", "branchgroup", "patrontype"})
_PERSON_PII_KEYS_LOWER = frozenset({
    "name", "loginid", "printmemberno", "handphone", "phone", "telno", "email", "memberno",
})


def _strip_person_container_pii(
    value: Any,
    inside_person: bool = False,
    seen_outside: Optional[Dict[int, Any]] = None,
    seen_inside: Optional[Dict[int, Any]] = None,
) -> Any:
    if seen_outside is None:
        seen_outside = {}
    if seen_inside is None:
        seen_inside = {}
    if isinstance(value, (dict, list)):
        active_map = seen_inside if inside_person else seen_outside
        obj_id = id(value)
        if obj_id in active_map:
            return active_map[obj_id]
        if isinstance(value, list):
            out_list: List[Any] = []
            active_map[obj_id] = out_list
            for item in value:
                out_list.append(
                    _strip_person_container_pii(item, inside_person, seen_outside, seen_inside)
                )
            return out_list
        out_dict: Dict[str, Any] = {}
        active_map[obj_id] = out_dict
        for k, v in value.items():
            lk = str(k).lower()
            if inside_person and lk in _PERSON_PII_KEYS_LOWER:
                continue
            if lk in _PERSON_CONTAINER_KEYS_LOWER:
                next_inside = True
            elif lk in _PERSON_NON_PII_SUBCONTAINERS_LOWER:
                next_inside = False
            else:
                next_inside = inside_person
            out_dict[k] = _strip_person_container_pii(v, next_inside, seen_outside, seen_inside)
        return out_dict
    return value


def strip_internal_do_url(data: Any) -> Any:
    seen_outside: Dict[int, Any] = {}
    seen_inside: Dict[int, Any] = {}
    if isinstance(data, dict):
        cleaned: Dict[str, Any] = {}
        seen_outside[id(data)] = cleaned
        for k, v in data.items():
            if k == "url" and is_internal_do_url(v):
                continue
            if k == "failedEndpoints" and isinstance(v, list):
                ep_out: List[Any] = []
                seen_outside[id(v)] = ep_out
                for item in v:
                    if isinstance(item, dict):
                        ep_item = {
                            ek: ev
                            for ek, ev in item.items()
                            if not (ek == "url" and is_internal_do_url(ev))
                        }
                        ep_out.append(
                            _strip_person_container_pii(ep_item, False, seen_outside, seen_inside)
                        )
                    else:
                        ep_out.append(
                            _strip_person_container_pii(item, False, seen_outside, seen_inside)
                        )
                cleaned[k] = ep_out
                continue
            lk = str(k).lower()
            next_inside = lk in _PERSON_CONTAINER_KEYS_LOWER
            cleaned[k] = _strip_person_container_pii(v, next_inside, seen_outside, seen_inside)
        return cleaned
    return _strip_person_container_pii(data, False, seen_outside, seen_inside)


def parse_graduation_progress(data: Any) -> Optional[Dict[str, Any]]:
    """Parse Nexacro SSV graduation progress payload into structured JSON."""
    if isinstance(data, str):
        stripped = data.strip()
        if stripped.startswith("{"):
            try:
                data = json.loads(stripped)
            except (json.JSONDecodeError, TypeError, ValueError):
                return None
    ssv = ""
    if isinstance(data, dict):
        ssv = (
            data.get("graduationSsv")
            or data.get("ssv")
            or data.get("rawSsv")
            or ""
        )
    elif isinstance(data, str):
        ssv = data

    if not isinstance(ssv, str) or "ErrorCode:int=0" not in ssv:
        return None

    datasets: Dict[str, List[Dict[str, str]]] = {}
    seen_ds: set[str] = set()
    for rec in ssv.split(RECORD_SEPARATOR):
        if not rec.startswith("Dataset:"):
            continue
        ds_name = rec[len("Dataset:"):].strip()
        if not ds_name or ds_name in seen_ds:
            continue
        seen_ds.add(ds_name)
        cleaned_rows: List[Dict[str, str]] = []
        for row in parse_ssv_rows(ssv, ds_name):
            clean_row = {
                k: v.strip()
                for k, v in row.items()
                if k not in _PII_FIELDS and v and v.strip()
            }
            if clean_row:
                cleaned_rows.append(clean_row)
        if cleaned_rows:
            datasets[ds_name] = cleaned_rows

    primary_rows: List[Dict[str, str]] = next(iter(datasets.values()), [])
    return {
        "reportType": "GRADUATION_PROGRESS",
        "records": primary_rows,
        "datasets": datasets,
        "count": len(primary_rows),
        "message": (
            f"졸업사정 진행 현황 {len(primary_rows)}건이 조회되었습니다."
            if primary_rows
            else "조회된 졸업사정 진행 현황이 없습니다."
        ),
    }


def _has_ssv_payload(data: Any) -> bool:
    if isinstance(data, str):
        stripped = data.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return _has_ssv_payload(parsed)
            except (json.JSONDecodeError, TypeError, ValueError):
                return True
        return True
    if isinstance(data, dict):
        return any(
            key in data
            for key in (
                "ssv",
                "rawSsv",
                "timetableSsv",
                "semesterGradesSsv",
                "courseGradesSsv",
                "creditSummarySsv",
                "scholarshipSsv",
                "tuitionSsv",
                "graduationSsv",
            )
        )
    return False


def parse_ssv_envelope_generic(data: Any) -> Optional[Dict[str, Any]]:
    """
    Generic Nexacro SSV parser for rule-based PORTAL/DORM actions without a
    dedicated domain schema (e.g. dormitory student info, sleepover apply).
    Returns {"errorCode", "errorMsg", "datasets": {name: [rows...]}}.
    """
    ssv, _common_codes, _departments = _extract_ssv_envelope(data)
    if not ssv or ("SSV:" not in ssv and "Dataset:" not in ssv and "ErrorCode" not in ssv):
        return None

    has_error_code = False
    error_code = ""
    error_msg = ""
    dataset_names: List[str] = []
    in_dataset = False
    for rec in ssv.split(RECORD_SEPARATOR):
        if rec.startswith("Dataset:"):
            in_dataset = True
            ds_name = rec[len("Dataset:") :].strip()
            if ds_name and ds_name not in dataset_names:
                dataset_names.append(ds_name)
            continue
        if in_dataset:
            continue
        code_m = _ERROR_CODE_REC_RE.match(rec)
        if code_m:
            has_error_code = True
            error_code = code_m.group(1).strip()
            continue
        msg_m = _ERROR_MSG_REC_RE.match(rec)
        if msg_m:
            error_msg = msg_m.group(1).strip()

    if not has_error_code and not dataset_names:
        return None
    if has_error_code and not error_code:
        return None

    datasets: Dict[str, List[Dict[str, str]]] = {}
    for name in dataset_names:
        cleaned_rows: List[Dict[str, str]] = []
        for row in parse_ssv_rows(ssv, name):
            clean_row = {
                k: v.strip()
                for k, v in row.items()
                if k.lower() not in _PII_FIELDS_LOWER and v and v.strip()
            }
            if clean_row:
                cleaned_rows.append(clean_row)
        datasets[name] = cleaned_rows
    return {
        "errorCode": error_code,
        "errorMsg": error_msg,
        "datasets": datasets,
    }


def normalize_action_callback_data(
    domain: str,
    data: Any,
    *,
    action_id: Optional[str] = None,
) -> Tuple[Any, Optional[str]]:
    """
    Tolerant Reader for action callback payloads.
    - Passes through already-parsed structured JSON objects untouched (stripping internal relative .do URLs).
    - Parses raw Nexacro SSV strings or SSV envelopes for PORTAL, DORM, GRADE, and TIMETABLE.
    - Returns (normalized_data, error_message_if_invalid).
    """
    if not _has_ssv_payload(data):
        return strip_internal_do_url(data), None

    if domain in ("PORTAL", "DORM"):
        resolved_action_id = str(
            action_id or (data.get("actionId") if isinstance(data, dict) else "") or ""
        ).upper()
        if "GRADUATION" in resolved_action_id or (
            isinstance(data, dict) and "graduationSsv" in data and "DS_SREG101" not in str(data.get("ssv") or "")
        ):
            parsed_grad = parse_graduation_progress(data)
            if parsed_grad is None:
                return (
                    None,
                    "포털 ERP 세션이 만료되었거나 졸업사정 진행 현황 데이터를 불러오지 못했습니다. 포털 연동을 다시 확인하거나 통합정보시스템에서 직접 확인해 주세요.",
                )
            return parsed_grad, None
        if "SCHOLARSHIP" in resolved_action_id or (isinstance(data, dict) and "scholarshipSsv" in data and "DS_SREG101" not in str(data.get("ssv") or "")):
            parsed_sch = parse_scholarship_records(data)
            if parsed_sch is None:
                return (
                    None,
                    "포털 ERP 세션이 만료되었거나 장학금 데이터를 불러오지 못했습니다. 포털 연동을 다시 확인해 주세요.",
                )
            return parsed_sch, None
        if "TUITION" in resolved_action_id or (isinstance(data, dict) and "tuitionSsv" in data):
            parsed_tui = parse_tuition_records(data)
            if parsed_tui is None:
                return (
                    None,
                    "포털 ERP 세션이 만료되었거나 등록금 데이터를 불러오지 못했습니다. 포털 연동을 다시 확인해 주세요.",
                )
            return parsed_tui, None
        raw_ssv_str = str(data.get("ssv") if isinstance(data, dict) else data or "")
        if "ACADEMIC_RECORD" in resolved_action_id or "DS_SREG101" in raw_ssv_str:
            parsed = parse_academic_basic_info(data)
            if parsed is None:
                return (
                    None,
                    "포털 ERP 세션이 만료되었거나 학적 데이터를 불러오지 못했습니다. 포털 연동을 다시 확인해 주세요.",
                )
            return parsed, None
        generic = parse_ssv_envelope_generic(data)
        if generic is None:
            return (
                None,
                "포털 ERP 응답 데이터를 해석하지 못했습니다. 잠시 후 다시 시도해 주세요.",
            )
        err_code = str(generic.get("errorCode") or "").strip()
        if err_code and err_code not in ("0", "00"):
            return (
                None,
                generic.get("errorMsg") or f"포털 ERP 요청 처리에 실패했습니다. (ErrorCode: {err_code})",
            )
        datasets = generic.get("datasets") or {}
        row_count = sum(len(rows) for rows in datasets.values() if isinstance(rows, list))
        result_payload: Dict[str, Any] = {
            "actionId": resolved_action_id,
            "errorCode": err_code or "0",
            "errorMsg": generic.get("errorMsg") or "",
            "datasets": datasets,
            "rowCount": row_count,
            "empty": row_count == 0,
        }
        if row_count == 0:
            if resolved_action_id in (
                "PORTAL_GET_PROVISIONAL_GRADES",
                "PORTAL_GET_COURSE_EVAL_STATUS",
                "PORTAL_GET_ATTENDANCE_APPEALS",
            ):
                fallback_extra = (
                    "나 action_portal_get_grade_report"
                    if resolved_action_id != "PORTAL_GET_ATTENDANCE_APPEALS"
                    else ""
                )
                result_payload["note"] = (
                    "학교 통합정보시스템 조회는 정상 완료됐지만 해당 조건(학기)으로 조회된 데이터가 0건입니다. "
                    "현재 계절학기(tmGbn='30' 또는 '40')로 조회했고 학생이 계절학기를 특정하지 않았다면 "
                    f"직전 정규학기(tmGbn='20' 또는 '10'){fallback_extra}도 이어서 조회해 확인한 뒤 안내하세요."
                )
            else:
                result_payload["note"] = (
                    "학교 통합정보시스템 조회는 정상 완료됐지만 해당 조건으로 조회된 데이터가 없습니다. "
                    "사용자에게 조회된 내역이 없다는 사실을 먼저 명확히 안내하세요."
                )
        return result_payload, None

    if domain == "GRADE":
        parsed = parse_grade_report(data)
        if parsed is None:
            generic = parse_ssv_envelope_generic(data)
            if generic is not None:
                err_code = str(generic.get("errorCode") or "").strip()
                if not err_code or err_code in ("0", "00"):
                    datasets = generic.get("datasets") or {}
                    row_count = sum(len(rows) for rows in datasets.values() if isinstance(rows, list))
                    resolved_grade_action_id = str(action_id or (data.get("actionId") if isinstance(data, dict) else "") or "").upper()
                    result_payload = {
                        "actionId": resolved_grade_action_id,
                        "errorCode": err_code or "0",
                        "errorMsg": generic.get("errorMsg") or "",
                        "datasets": datasets,
                        "rowCount": row_count,
                        "empty": row_count == 0,
                    }
                    if row_count == 0:
                        if resolved_grade_action_id in (
                            "PORTAL_GET_PROVISIONAL_GRADES",
                            "PORTAL_GET_COURSE_EVAL_STATUS",
                        ):
                            result_payload["note"] = (
                                "학교 통합정보시스템 조회는 정상 완료됐지만 해당 조건(학기)으로 조회된 데이터가 0건입니다. "
                                "현재 계절학기(tmGbn='30' 또는 '40')로 조회했고 학생이 계절학기를 특정하지 않았다면 "
                                "직전 정규학기(tmGbn='20' 또는 '10')나 action_portal_get_grade_report도 이어서 조회해 확인한 뒤 안내하세요."
                            )
                        else:
                            result_payload["note"] = (
                                "학교 통합정보시스템 조회는 정상 완료됐지만 해당 조건으로 조회된 데이터가 없습니다. "
                                "사용자에게 조회된 내역이 없다는 사실을 먼저 명확히 안내하세요."
                            )
                    return result_payload, None
                return (
                    None,
                    generic.get("errorMsg") or f"포털 ERP 요청 처리에 실패했습니다. (ErrorCode: {err_code})",
                )
            return (
                None,
                "포털 ERP 세션이 만료되었거나 성적 데이터를 불러오지 못했습니다. 포털 연동을 다시 확인해 주세요.",
            )
        return parsed, None

    if domain == "TIMETABLE":
        courses = parse_timetable_courses(data)
        if courses is None:
            return (
                None,
                "포털 ERP 세션이 만료되었거나 시간표 데이터를 불러오지 못했습니다. 포털 연동을 다시 확인해 주세요.",
            )
        return {"courses": courses}, None

    return data, None
