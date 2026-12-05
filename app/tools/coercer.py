"""
Schema Coercer Module
Generic, schema-driven parameter validation, type coercion, and semantic synonym resolution
for MCP and native tools, eliminating brittle domain-specific hardcodings in the orchestrator.
"""
import re
from typing import Dict, Any, Optional
from datetime import datetime, timezone, timedelta
from app.core.logging import logger

# Semantic synonym mappings for common campus enum values
CAMPUS_SYNONYMS: Dict[str, list[str]] = {
    # Meal types
    "LUNCH": ["점심", "중식", "점심식사", "런치", "점심메뉴", "중식메뉴"],
    "BREAKFAST": ["아침", "조식", "아침식사", "모닝", "아침메뉴", "조식메뉴"],
    "DINNER": ["저녁", "석식", "저녁식사", "디너", "저녁메뉴", "석식메뉴"],
    "AUTO": ["전체", "자동", "all", "ALL", "모두", "상관없음"],
    # Cafeterias
    "학생식당": ["학식", "1학식", "제1학생식당", "학생식당메뉴"],
    "제1기숙사식당": ["1긱", "1기숙사", "제1기숙사", "1기숙사식당", "제1기숙사식당메뉴"],
    "2기숙사 식당": ["2긱", "2기숙사", "제2기숙사", "2기숙사식당", "2기숙사 식당메뉴"],
    "2호관(교직원)식당": ["2호관", "교직원", "교직원식당", "2호관식당", "2호관(교직원)식당"],
    "27호관식당": ["27호관", "이공계", "이공계식당", "27호관식당메뉴"],
    "사범대식당": ["사범대", "사범관", "사범대식당메뉴"],
    "전체": ["모두", "all", "ALL", "전체식당"],
    # Bus Stops & Terminals
    "공대": ["공과대학", "공대", "공학관", "공대앞", "공과대"],
    "자연대": ["자연과학대학", "자연대", "자연과학대"],
    "정문": ["대학본부", "본부", "정문"],
    "인천대입구역": ["인입", "인천대입구", "인천대입구역", "2번출구", "1번출구", "인입런"],
    # Semester Terms
    "FIRST": ["1학기", "1", "first", "FIRST", "10", "1학기수업", "1st"],
    "SECOND": ["2학기", "2", "second", "SECOND", "20", "2학기수업", "2nd"],
    "SUMMER": ["여름학기", "여름계절학기", "계절학기", "summer", "30"],
    "WINTER": ["겨울학기", "겨울계절학기", "winter", "40"],
    # Academic Departments (OpenAPI Enum)
    "COMPUTER_ENGINEERING": ["컴퓨터공학부", "컴퓨터공학과", "컴공", "컴퓨터공학", "컴퓨터", "computer_engineering"],
    "INFORMATION_COMMUNICATION_ENGINEERING": ["정보통신공학과", "정통", "정보통신", "정통과"],
    "EMBEDDED_SYSTEM": ["임베디드시스템공학과", "임베디드", "임베"],
    "BUSINESS_ADMINISTRATION": ["경영학부", "경영학과", "경영"],
    "ECONOMICS": ["경제학과", "경제학부", "경제"],
    "DATA_SCIENCE": ["데이터사이언스학과", "데이터사이언스", "데사"],
    "SAFETY_ENGINEERING": ["안전공학과", "안전공학부", "안전"],
    "MECHANICAL_ENGINEERING": ["기계공학과", "기계공학부", "기계"],
    "ELECTRICAL_ENGINEERING": ["전기공학과", "전기공학부", "전기"],
    "ELECTRONICS_ENGINEERING": ["전자공학과", "전자공학부", "전자"],
    "MEDIA_COMMUNICATION": ["미디어커뮤니케이션학과", "미디어커뮤니케이션", "미컴"],
    "SOCIAL_WELFARE": ["사회복지학과", "사회복지", "사복"],
    "FASHION": ["패션산업학과", "패션산업", "패디"],
    "LIFE_SCIENCE": ["생명과학부", "생명과학과", "생과"],
    "BIOENGINEERING": ["생명공학부", "생명공학과", "생공"],
    # Library targets
    "STUDY_ROOMS": ["STUDY_ROOM", "study_room", "study_rooms", "studyroom", "studyrooms", "스터디룸", "스터디룸목록", "방목록", "스터디", "스터디룸종류"],
    "SEATS": ["seat", "seats", "SEAT", "열람실", "좌석", "잔여좌석", "열람실좌석", "열람실현황"],
    "RESERVE_SEAT": ["reserve_seat", "좌석배정", "좌석신청", "좌석배정신청"],
    "RESERVE_STUDY_ROOM": ["reserve_study_room", "스터디룸예약신청"],
}

# Korean Department canonical naming for course-offerings
KOREAN_DEPARTMENTS: Dict[str, list[str]] = {
    "컴퓨터공학부": ["컴공", "컴퓨터공학", "컴퓨터공학과", "컴퓨터", "computer_engineering"],
    "데이터과학과": ["데이터사이언스", "데이터사이언스학과", "데사", "데이터과학", "data_science"],
    "정보통신공학과": ["정보통신", "정보통신공학", "정통", "정통과"],
    "임베디드시스템공학과": ["임베디드", "임베디드시스템", "임베", "임베디드시스템공학"],
    "전기공학과": ["전기공학", "전기과", "전기"],
    "전자공학과": ["전자공학", "전자과", "전자"],
    "기계공학과": ["기계공학", "기계과", "기계"],
    "화학공학과": ["화학공학", "화공과", "화공"],
    "안전공학과": ["안전공학", "안전과", "안전"],
    "생명공학부": ["생명공학", "생공", "바이오"],
    "생명과학부": ["생명과학", "생과"],
    "경영학부": ["경영학과", "경영학", "경영"],
    "경제학과": ["경제학부", "경제학", "경제"],
    "무역학부": ["무역학과", "무역학", "무역"],
    "미디어커뮤니케이션학과": ["신문방송학과", "미디어커뮤니케이션", "미컴"],
    "사회복지학과": ["사회복지", "사복"],
    "패션산업학과": ["패션산업", "패디", "의류학과"],
    "수학과": ["수학"],
    "물리학과": ["물리"],
    "화학과": ["화학"],
}

# Common Korean course title abbreviations to official catalog names
COMMON_COURSE_ALIASES: Dict[str, str] = {
    "모소": "모바일소프트웨어",
    "웹프": "웹프로그래밍",
    "자구": "자료구조",
    "자구실": "자료구조실습",
    "알고": "알고리즘",
    "운체": "운영체제",
    "데베": "데이터베이스",
    "인공": "인공지능",
    "컴네": "컴퓨터네트워크",
    "소공": "소프트웨어공학",
    "객지": "객체지향프로그래밍",
    "선대": "선형대수학",
    "이산": "이산구조",
    "확통": "확률과통계",
    "프언": "프로그래밍언어론",
    "시프": "시스템프로그래밍",
    "컴구": "컴퓨터구조",
    "산공": "산업경영공학",
}


class SchemaCoercer:
    """
    Validates and coerces tool call arguments dynamically against a JSON Schema.
    Ensures LLM inputs comply with tool definitions without hardcoded engine branches.
    """

    @classmethod
    def coerce(cls, schema: Optional[Dict[str, Any]], args: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """
        Dynamically coerces argument types and enum values based on the tool's inputSchema.
        """
        if not schema or not isinstance(args, dict):
            return dict(args or {})

        properties = schema.get("properties", {})
        if not properties:
            return dict(args)

        coerced = dict(args)

        # 0. Parameter Alias Coercion (e.g. query <-> q <-> keyword)
        if "q" in properties and (not coerced.get("q")):
            for alias in ["query", "keyword", "searchWord", "searchTerm", "search"]:
                if coerced.get(alias):
                    coerced["q"] = coerced.pop(alias)
                    break
        elif "query" in properties and (not coerced.get("query")):
            for alias in ["q", "keyword", "searchWord", "searchTerm", "search"]:
                if coerced.get(alias):
                    coerced["query"] = coerced.pop(alias)
                    break
        elif "keyword" in properties and (not coerced.get("keyword")):
            for alias in ["q", "query", "searchWord", "searchTerm", "search"]:
                if coerced.get(alias):
                    coerced["keyword"] = coerced.pop(alias)
                    break

        # Resolve course abbreviations in search parameters (e.g. 모소 -> 모바일소프트웨어)
        for param in ["keyword", "courseTitle", "q", "query"]:
            if param in coerced and coerced[param]:
                val = str(coerced[param]).strip()
                if val in COMMON_COURSE_ALIASES:
                    coerced[param] = COMMON_COURSE_ALIASES[val]

        # Academic Year, Term, Month, Day Auto-Defaults (Korean KST timezone)
        kst_now = datetime.now(timezone(timedelta(hours=9)))
        if "year" in properties and (not coerced.get("year")):
            coerced["year"] = kst_now.year
        if "term" in properties:
            raw_term = coerced.get("term")
            if raw_term is not None:
                term_str = str(raw_term).strip().upper()
                if term_str in ["1", "1학기", "FIRST", "1ST", "10"]:
                    coerced["term"] = "FIRST"
                elif term_str in ["2", "2학기", "SECOND", "2ND", "20"]:
                    coerced["term"] = "SECOND"
                elif term_str in ["SUMMER", "여름", "여름학기", "계절학기"]:
                    coerced["term"] = "SUMMER"
                elif term_str in ["WINTER", "겨울", "겨울학기"]:
                    coerced["term"] = "WINTER"
            else:
                curr_month = kst_now.month
                coerced["term"] = "SECOND" if curr_month >= 7 else "FIRST"

        if "month" in properties and (not coerced.get("month")):
            coerced["month"] = kst_now.month
        if "day" in properties and (not coerced.get("day")):
            coerced["day"] = kst_now.weekday() + 1
        if "cafeteria" in properties and (not coerced.get("cafeteria")):
            coerced["cafeteria"] = "학생식당"

        # Course offerings parameter resilience:
        # 1) If keyword was erroneously passed as a department alias (e.g. 컴공) and deptName is empty,
        # promote keyword to deptName and clear keyword so backend doesn't filter courseTitle!
        if "deptName" in properties and coerced.get("keyword") and not coerced.get("deptName"):
            raw_kw = str(coerced["keyword"]).strip()
            for canon_dept, aliases in KOREAN_DEPARTMENTS.items():
                if raw_kw == canon_dept or raw_kw in aliases:
                    coerced["deptName"] = canon_dept
                    coerced.pop("keyword", None)
                    break

        # 2) Normalize deptName aliases (e.g. 컴공 -> 컴퓨터공학부, 데사 -> 데이터과학과)
        # And extract embedded grade (e.g. '컴퓨터공학부 2학년' -> deptName='컴퓨터공학부', hyNames=['2'])
        if "deptName" in properties and coerced.get("deptName"):
            raw_dept = str(coerced["deptName"]).strip()
            
            # Extract embedded grade from deptName if hyNames not already set
            grade_match = re.search(r"([1-4])\s*학년", raw_dept)
            if grade_match:
                extracted_grade = grade_match.group(1)
                raw_dept = re.sub(r"([1-4])\s*학년", "", raw_dept).strip()
                if "hyNames" in properties and not coerced.get("hyNames"):
                    coerced["hyNames"] = [extracted_grade]

            for canon_dept, aliases in KOREAN_DEPARTMENTS.items():
                if raw_dept == canon_dept or raw_dept in aliases:
                    coerced["deptName"] = canon_dept
                    break
                # Partial match fallback (e.g. raw_dept starts with canonical name)
                elif raw_dept.startswith(canon_dept):
                    coerced["deptName"] = canon_dept
                    break

            # Guard against keyword duplication: if keyword was erroneously set to deptName, remove keyword
            # so the backend does not filter courseTitle by department name!
            if coerced.get("keyword") and (coerced["keyword"] == coerced["deptName"] or coerced["keyword"] in KOREAN_DEPARTMENTS.get(coerced["deptName"], [])):
                coerced.pop("keyword", None)

        for param, prop in properties.items():
            if param not in coerced:
                continue

            val = coerced[param]
            p_type = prop.get("type")
            p_enum = prop.get("enum")
            p_desc = str(prop.get("description", "")).lower()

            # 1. Type Coercion: Integer / Number + JSON Schema bounds
            if p_type == "integer" and val is not None:
                if str(val).strip().upper() in ["TODAY", "오늘", "NOW", "지금"]:
                    # If parameter is related to day of week, coerce to KST weekday (1=Mon ... 7=Sun)
                    if any(kw in p_desc for kw in ["요일", "day", "week"]):
                        coerced[param] = datetime.now(timezone(timedelta(hours=9))).weekday() + 1
                    else:
                        coerced[param] = datetime.now(timezone(timedelta(hours=9))).day
                else:
                    try:
                        coerced[param] = int(val)
                    except (ValueError, TypeError):
                        logger.debug(f"SchemaCoercer: could not coerce {param}={val} to integer")
                if isinstance(coerced[param], int):
                    if prop.get("minimum") is not None and coerced[param] < int(prop["minimum"]):
                        coerced[param] = int(prop["minimum"])
                    if prop.get("maximum") is not None and coerced[param] > int(prop["maximum"]):
                        coerced[param] = int(prop["maximum"])
            elif p_type == "number" and val is not None:
                try:
                    coerced[param] = float(val)
                    if prop.get("minimum") is not None and coerced[param] < float(prop["minimum"]):
                        coerced[param] = float(prop["minimum"])
                    if prop.get("maximum") is not None and coerced[param] > float(prop["maximum"]):
                        coerced[param] = float(prop["maximum"])
                except (ValueError, TypeError):
                    logger.debug(f"SchemaCoercer: could not coerce {param}={val} to number")

            # 2. Type Coercion: Boolean
            elif p_type == "boolean" and val is not None:
                if isinstance(val, str):
                    clean = val.strip().lower()
                    if clean in ["true", "1", "yes", "y", "t"]:
                        coerced[param] = True
                    elif clean in ["false", "0", "no", "n", "f"]:
                        coerced[param] = False

            # 3. Type Coercion: Array (e.g. hyNames, credits, isuNames)
            elif p_type == "array" and val is not None:
                if not isinstance(val, list):
                    val_str = str(val).strip()
                    digits = "".join(filter(str.isdigit, val_str))
                    if digits and "hy" in param.lower():
                        coerced[param] = [digits]
                    elif "," in val_str:
                        coerced[param] = [item.strip() for item in val_str.split(",") if item.strip()]
                    else:
                        coerced[param] = [val_str]
                else:
                    if "hy" in param.lower():
                        cleaned_list = []
                        for item in val:
                            digits = "".join(filter(str.isdigit, str(item)))
                            cleaned_list.append(digits if digits else str(item).strip())
                        coerced[param] = cleaned_list
                    else:
                        coerced[param] = [str(x) for x in val]

            # 4. Enum Coercion (Case-insensitivity & Semantic Synonyms)
            if p_enum and isinstance(val, str):
                # If enum is corrupted with replacement characters from OpenAPI spec, skip enum rejection
                if any("\ufffd" in str(e) for e in p_enum):
                    continue

                val_clean = val.strip()

                # Exact match
                if val_clean in p_enum:
                    continue

                # Case-insensitive match
                ci_matched = False
                for e in p_enum:
                    if str(e).lower() == val_clean.lower():
                        coerced[param] = e
                        ci_matched = True
                        break
                if ci_matched:
                    continue

                # English Plural / Singular matching (e.g. STUDY_ROOM -> STUDY_ROOMS)
                upper_val = val_clean.upper()
                plural_candidate = upper_val + "S"
                if plural_candidate in p_enum:
                    coerced[param] = plural_candidate
                    continue
                if upper_val.endswith("S") and upper_val[:-1] in p_enum:
                    coerced[param] = upper_val[:-1]
                    continue

                # Synonym matching
                syn_matched = False
                for target_val, syn_list in CAMPUS_SYNONYMS.items():
                    if target_val in p_enum and (val_clean in syn_list or any(syn in val_clean for syn in syn_list)):
                        coerced[param] = target_val
                        syn_matched = True
                        break

                if not syn_matched:
                    # If value still invalid and "AUTO" or "전체" exists in enum, fallback gracefully
                    for fallback in ["AUTO", "전체", "ALL"]:
                        if fallback in p_enum:
                            coerced[param] = fallback
                            break

            # 5. Generic sort parameter normalization (when default or enum expects date/view)
            if param == "sort" and isinstance(coerced.get(param), str) and (
                prop.get("default") == "date" or (p_enum and "date" in p_enum)
            ):
                sort_clean = coerced[param].strip().lower()
                if sort_clean in ("latest", "recent", "newest", "desc", "date", "최신", "최신순", "날짜", "날짜순"):
                    coerced[param] = "date"
                elif sort_clean in ("views", "view", "popular", "view_count", "조회", "조회수", "조회순", "인기순"):
                    coerced[param] = "view"

        # Strip undeclared parameters when schema defines explicit properties
        return {k: v for k, v in coerced.items() if k in properties}
