"""
사이트 가이드 (에이전트 스킬 문서)

app/agent/skills/<site_id>.md 파일 하나가 사이트 하나의 구조·메뉴 경로·주의점을 담는다.
첫 줄 형식: `# 이름 — 한 줄 설명`
시스템 프롬프트에는 목록(이름 + 한 줄 설명)만 넣고, 본문은 모델이 read_site_guide로 필요할 때 읽는다.
"""
from functools import lru_cache
from pathlib import Path
import re
from typing import Any, Dict, List, Optional

from app.tools.base import BaseTool

GUIDE_DIR = Path(__file__).parent
MAX_GUIDE_CHARS = 6000


@lru_cache(maxsize=1)
def _load() -> Dict[str, Dict[str, str]]:
    guides: Dict[str, Dict[str, str]] = {}
    for path in sorted(GUIDE_DIR.glob("*.md")):
        body = path.read_text(encoding="utf-8").strip()
        first = body.splitlines()[0].lstrip("# ").strip() if body else path.stem
        name, _, summary = first.partition("—")
        guides[path.stem] = {"name": name.strip(), "summary": summary.strip(), "body": body}
    return guides


def guide_exists(site_id: str) -> bool:
    return site_id in _load()


def guide_index() -> List[Dict[str, str]]:
    return [{"site_id": k, "name": v["name"], "summary": v["summary"]} for k, v in _load().items()]


def guide_index_text() -> str:
    return "\n".join(f"- {g['site_id']}: {g['name']} — {g['summary']}" for g in guide_index())


_AUTO_GUIDE_RULES = [
    ("lms", re.compile(r"이러닝|\blms\b|사이버캠퍼스|코스모스|온라인\s*강의|동영상\s*출석|출석\s*인정", re.IGNORECASE)),
    ("job", re.compile(r"채용|추천채용|취업|현장실습|일학습병행|기업탐방|취업박람회|채용박람회|star\s*프로그램|면접\s*특강|지엘에스", re.IGNORECASE)),
    ("cafeteria", re.compile(r"기숙사\s*식당|학식|생협|식당|메뉴|점심|저녁|조식|중식|석식|27호관|천원의\s*아침밥", re.IGNORECASE)),
    ("dorm", re.compile(r"기숙사|생활원|외박|통금|벌점|입사|퇴사", re.IGNORECASE)),
    ("campus_places", re.compile(r"인천대입구역|출구|도로명|주소|오시는\s*길|찾아오시는\s*길|주차|보건실|보건진료소|우체국|서점|복사점|은행|편의시설|복지회관|어디\s*있", re.IGNORECASE)),
]


def match_relevant_guide_id(query: str) -> Optional[str]:
    """사용자 질문 키워드로 가장 관련 있는 사이트 가이드 ID를 1개 반환한다."""
    q = (query or "").strip()
    if not q:
        return None
    for site_id, pattern in _AUTO_GUIDE_RULES:
        if pattern.search(q) and guide_exists(site_id):
            return site_id
    return None


def get_guide_body(site_id: str, max_chars: int = 3200) -> Optional[str]:
    """사이트 가이드 본문을 최대 max_chars 길이로 반환한다."""
    entry = _load().get(site_id)
    if not entry:
        return None
    return entry["body"][:max_chars]


class ReadSiteGuideTool(BaseTool):
    name: str = "read_site_guide"
    description: str = (
        "인천대학교 사이트별 가이드(메뉴 구조, 자주 찾는 정보의 위치와 URL, 조작 순서, 주의점)를 읽습니다. "
        "처음 다루는 사이트를 탐색하기 전에 먼저 읽으세요."
    )
    category: str = "CAMPUS_BROWSE"

    def get_schema(self) -> Dict[str, Any]:
        ids = list(_load().keys())
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "site_id": {"type": "string", "enum": ids, "description": "가이드 이름"},
                    },
                    "required": ["site_id"],
                },
            },
        }

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        site_id = str(arguments.get("site_id") or "").strip().lower()
        guides = _load()
        if site_id not in guides:
            return {"error": f"'{site_id}' 가이드가 없습니다.", "available": list(guides.keys())}
        return {"site_id": site_id, "guide": guides[site_id]["body"][:MAX_GUIDE_CHARS]}
