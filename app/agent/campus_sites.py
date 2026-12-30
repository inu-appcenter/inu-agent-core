"""
학과 사이트 목록과 고정 안내 페이지.

학과 공지는 학교 홈페이지가 아니라 학과 사이트 게시판에 올라온다. 검색어에 학과 이름이 있으면
search_notices가 그 학과 사이트도 함께 훑도록 이름 → 사이트 주소를 둔다.
출처: www.inu.ac.kr 단과대학별 학과 페이지의 '홈페이지 바로가기' 링크 (2026-12-07 수집).
"""
from typing import Dict, List, Optional, Tuple

DEPT_SITES: List[Tuple[str, str]] = [
    ("국어국문학과", "https://korean.inu.ac.kr"),
    ("영어영문학과", "https://english.inu.ac.kr"),
    ("독어독문학과", "https://german.inu.ac.kr"),
    ("불어불문학과", "https://inufrance.inu.ac.kr"),
    ("일본지역문화학과", "https://unjapan.inu.ac.kr"),
    ("중어중국학과", "https://inuchina.inu.ac.kr"),
    ("수학과", "https://math.inu.ac.kr"),
    ("물리학과", "https://physics.inu.ac.kr"),
    ("화학과", "https://chem.inu.ac.kr"),
    ("패션산업학과", "https://uifashion.inu.ac.kr"),
    ("해양학과", "https://marine.inu.ac.kr"),
    ("사회복지학과", "https://dsw.inu.ac.kr"),
    ("미디어커뮤니케이션학과", "https://newdays.inu.ac.kr"),
    ("문헌정보학과", "https://cls.inu.ac.kr"),
    ("창의인재개발학과", "https://hrd.inu.ac.kr"),
    ("행정학과", "https://uipa.inu.ac.kr"),
    ("정치외교학과", "https://politics.inu.ac.kr"),
    ("경제학과", "https://econ.inu.ac.kr"),
    ("Global Trade & Service 학부", "https://trade.inu.ac.kr"),
    ("소비자학과", "https://ccs.inu.ac.kr"),
    ("기계공학과", "https://me.inu.ac.kr"),
    ("전기공학과", "https://elec.inu.ac.kr"),
    ("전자공학부", "https://ee.inu.ac.kr"),
    ("산업경영공학과", "https://ime.inu.ac.kr"),
    ("신소재공학과", "https://mse.inu.ac.kr"),
    ("안전공학과", "https://safety.inu.ac.kr"),
    ("에너지화학공학과", "https://energy.inu.ac.kr"),
    ("바이오-로봇시스템공학과", "https://bio-robot.inu.ac.kr"),
    ("컴퓨터공학부", "https://cse.inu.ac.kr"),
    ("인공지능정보통신공학부(정보통신공학과)", "https://ite.inu.ac.kr"),
    ("인공지능시스템공학과(임베디드시스템공학과)", "https://ese.inu.ac.kr"),
    ("경영학부", "https://biz.inu.ac.kr"),
    ("데이터과학과", "https://datascience.inu.ac.kr"),
    ("세무회계학과", "https://tax.inu.ac.kr"),
    ("조형예술학부", "https://finearts.inu.ac.kr"),
    ("디자인학부", "https://design.inu.ac.kr"),
    ("공연예술학과", "https://uipa10.inu.ac.kr"),
    ("스포츠과학부", "https://sports.inu.ac.kr"),
    ("운동건강학부", "https://uiex.inu.ac.kr"),
    ("국어교육과", "https://edukorean.inu.ac.kr"),
    ("영어교육과", "https://eduenglish.inu.ac.kr"),
    ("일어교육과", "https://edujapanese.inu.ac.kr"),
    ("수학교육과", "https://mathedu.inu.ac.kr"),
    ("체육교육과", "https://eduphysical.inu.ac.kr"),
    ("유아교육과", "https://ece.inu.ac.kr"),
    ("역사교육과", "https://eduhistory.inu.ac.kr"),
    ("윤리교육과", "https://eduethics.inu.ac.kr"),
    ("도시행정학과", "https://urban.inu.ac.kr"),
    ("도시환경공학부(건설환경공학전공)", "https://civil.inu.ac.kr"),
    ("도시환경공학부(환경공학전공)", "https://et.inu.ac.kr"),
    ("도시공학과", "https://scity.inu.ac.kr"),
    ("도시건축학부(건축공학전공)", "https://archi.inu.ac.kr/archi/4803/subview.do"),
    ("도시건축학부(도시건축학전공)", "https://archi.inu.ac.kr/archi/4807/subview.do"),
    ("생명과학부(생명과학전공)", "https://life.inu.ac.kr"),
    ("생명과학부(분자의생명전공)", "https://molbio.inu.ac.kr"),
    ("생명공학부(생명공학전공)", "https://bioeng.inu.ac.kr"),
    ("생명공학부(나노바이오공학전공)", "https://nanobio.inu.ac.kr"),
    ("자유전공학부", "https://clis.inu.ac.kr"),
    ("국제자유전공학부", "https://clis.inu.ac.kr"),
    ("동북아국제통상전공", "https://www.inu.ac.kr/nas/index.do"),
    ("스마트물류공학전공", "https://slog.inu.ac.kr"),
    ("IBE전공", "https://ibe.inu.ac.kr"),
    ("동북아국제통상물류학부", "https://sonas.inu.ac.kr"),
    ("법학부", "https://law.inu.ac.kr"),
]

# 학생들이 흔히 쓰는 줄임말
_SHORT_NAMES: Dict[str, str] = {
    "컴공": "https://cse.inu.ac.kr",
    "정통": "https://ite.inu.ac.kr",
    "정보통신": "https://ite.inu.ac.kr",
    "임베": "https://ese.inu.ac.kr",
    "임베디드": "https://ese.inu.ac.kr",
    "산경": "https://ime.inu.ac.kr",
    "기계과": "https://me.inu.ac.kr",
    "전기과": "https://elec.inu.ac.kr",
    "전자과": "https://ee.inu.ac.kr",
    "에화": "https://energy.inu.ac.kr",
    "미컴": "https://newdays.inu.ac.kr",
    "문정": "https://cls.inu.ac.kr",
    "사복": "https://dsw.inu.ac.kr",
    "정외": "https://politics.inu.ac.kr",
    "국문": "https://korean.inu.ac.kr",
    "영문": "https://english.inu.ac.kr",
    "독문": "https://german.inu.ac.kr",
    "불문": "https://inufrance.inu.ac.kr",
    "중문": "https://inuchina.inu.ac.kr",
    "데이터사이언스": "https://datascience.inu.ac.kr",
    "건축": "https://archi.inu.ac.kr/archi/4807/subview.do",
    "동북아": "https://sonas.inu.ac.kr",
    "GTS": "https://trade.inu.ac.kr",
}

_SUFFIXES = ("학과", "학부", "전공", "과", "부")


def _aliases(name: str) -> List[str]:
    parts = [name]
    if "(" in name:
        outer, inner = name.split("(", 1)
        parts = [outer, inner.rstrip(")")]
    out: List[str] = []
    for p in parts:
        p = p.strip()
        out.append(p)
        for suf in _SUFFIXES:
            if p.endswith(suf) and len(p) - len(suf) >= 2:
                stem = p[: -len(suf)]
                out.append(stem)
                # '국어국문학' → '국어국문'처럼 끝의 '학'도 떼어 본다
                if stem.endswith("학") and len(stem) >= 3:
                    out.append(stem[:-1])
                break
    return out


def _build_alias_map() -> Dict[str, str]:
    amap: Dict[str, str] = {}
    for name, url in DEPT_SITES:
        for a in _aliases(name):
            amap.setdefault(a, url)  # 같은 이름이면 먼저 나온 학과
    for a, url in _SHORT_NAMES.items():
        amap.setdefault(a, url)
    return amap


_ALIAS_MAP = _build_alias_map()


def dept_site(text: str) -> Optional[str]:
    """글자 안에 학과 이름이 있으면 그 학과 사이트 주소. 여러 개가 맞으면 가장 긴 이름을 고른다
    ('수학교육과'는 수학과가 아니라 수학교육과)."""
    text = (text or "").replace(" ", "")
    best = ""
    for alias in _ALIAS_MAP:
        if alias.replace(" ", "") in text and len(alias) > len(best):
            best = alias
    return _ALIAS_MAP[best] if best else None


# 공지가 아니라 고정 안내 페이지에 답이 있는 주제. 검색어에 왼쪽 말이 있으면 그 페이지 내용을 함께 가져온다.
STATIC_PAGES: List[Tuple[Tuple[str, ...], str, str]] = [
    (("셔틀", "통학버스", "스쿨버스", "버스 시간"), "셔틀·통학버스 운행 시간표", "https://www.inu.ac.kr/inu/1476/subview.do"),
    (("편의시설", "복지시설", "우체국", "은행", "서점", "복사", "안경", "미용실", "편의점", "사진관", "주차", "주차관리실", "생협"),
     "건물별 편의·복지시설 위치와 전화", "https://www.inu.ac.kr/inu/642/subview.do"),
    (("보건실", "보건진료소", "의무실", "약", "배가 아파", "다쳤"),
     "보건진료소 위치·운영시간 안내", "https://www.inu.ac.kr/inu/857/subview.do"),
    (("오시는 길", "찾아오시는 길", "도로명주소", "캠퍼스 주소", "인천대입구역", "몇 번 출구", "미추홀캠퍼스", "제물포캠퍼스"),
     "캠퍼스 찾아오시는 길 및 주소 안내", "https://www.inu.ac.kr/inu/8007/subview.do"),
    (("미추홀캠퍼스", "제물포캠퍼스", "사범대 셔틀"),
     "미추홀·제물포 캠퍼스 오시는 길", "https://www.inu.ac.kr/inu/1475/subview.do"),
    (("채용", "채용공고", "추천채용", "공고", "마감", "지원"),
     "취업경력개발원 채용공고 목록", "https://job.inu.ac.kr/job/11789/subview.do"),
    (("취업", "특강", "면접", "기업탐방", "STAR프로그램", "진로", "아카데미"),
     "취업경력개발원 STAR프로그램 신청 목록", "https://job.inu.ac.kr/job/11783/subview.do"),
    (("현장실습", "일학습병행", "인턴"),
     "취업경력개발원 현장실습/일학습병행 안내", "https://job.inu.ac.kr/job/11779/subview.do"),
    (("취업박람회", "채용박람회", "박람회"),
     "취업경력개발원 취업박람회 안내", "https://job.inu.ac.kr/job/11792/subview.do"),
    (("자동발급기", "증명서", "증명발급", "재학증명서", "성적증명서", "졸업증명서"),
     "증명발급 및 무인자동발급기 위치 안내", "https://www.inu.ac.kr/inu/638/subview.do"),
]
# 학사일정 페이지는 월별로만 내용이 나온다(이번 달부터 몇 달치를 POST year/month로 가져온다)
CALENDAR_URL = "https://www.inu.ac.kr/inu/651/subview.do"
CALENDAR_WORDS = ("학사일정", "일정", "휴학", "복학", "개강", "종강", "기말", "중간고사", "시험기간", "계절학기",
                  "수강신청", "수강정정", "성적", "방학", "졸업", "등록기간", "학위수여")
