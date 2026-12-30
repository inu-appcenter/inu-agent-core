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


def get_guide_body(site_id: str, max_chars: int = 3200) -> Optional[str]:
    """사이트 가이드 본문을 최대 max_chars 길이로 반환한다."""
    entry = _load().get(site_id)
    if not entry:
        return None
    return entry["body"][:max_chars]


_SKILL_TOKEN_STOP = frozenset({
    "알려", "알려줘", "찾아", "찾아줘", "보여", "보여줘", "확인", "확인해", "어디", "어떻게",
    "있어", "있음", "있나", "해줘", "할수", "가능", "관련", "정보", "페이지", "사이트", "홈페이지",
    "메뉴", "화면", "링크", "주소", "방법", "안내", "조회", "신청", "인천대학교", "인천대", "학생",
    "이번", "지난", "다음", "오늘", "지금", "최근", "학기", "우리", "내가", "그거", "거기", "여기",
    "공지", "공지사항", "위치", "시간", "일정", "캠퍼스",
})


_KO_SUFFIXES = (
    "하려면", "하려는데", "했다가", "려는데", "하는", "했던",
    "에서", "에게", "한테", "으로", "이랑", "부터", "까지", "처럼", "보다",
    "님", "랑", "은", "는", "가", "을", "를", "에", "도", "만",
)


def _expand_ko_tokens(raw_tokens: List[str], stop_set: frozenset) -> List[str]:
    """한국어 조사·어미를 1회 제거해 원형 토큰과 어간 토큰을 함께 돌려준다."""
    out: List[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        if tok not in stop_set and tok not in seen:
            seen.add(tok)
            out.append(tok)
        for suf in _KO_SUFFIXES:
            if tok.endswith(suf) and len(tok) - len(suf) >= 2:
                stem = tok[: -len(suf)]
                if stem not in stop_set and stem not in seen:
                    seen.add(stem)
                    out.append(stem)
                break
    return out


def match_skill_excerpts(
    query: str,
    max_guides: int = 2,
    max_lines: int = 3,
    boost_site_ids: Optional[set[str]] = None,
) -> List[Dict[str, Any]]:
    """질문 토큰으로 스킬 문서(*.md) 본문 줄을 동적 색인 매칭해 관련 핵심 줄을 반환한다."""
    raw_tokens = re.findall(r"[A-Za-z0-9가-힣]{2,}", (query or "").lower())
    tokens = _expand_ko_tokens(raw_tokens, _SKILL_TOKEN_STOP)
    if not tokens:
        return []

    boosted = {str(s).strip().lower() for s in (boost_site_ids or ()) if s}
    scored_guides: List[tuple[int, str, str, List[str]]] = []
    for site_id, info in _load().items():
        body = info.get("body") or ""
        guide_lines = [ln.strip() for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        line_scores: List[tuple[int, str]] = []
        matched_tokens: set[str] = set()
        total_score = 0
        id_hit = 3 if site_id in tokens else 0
        site_boost = 2 if site_id in boosted else 0
        for ln in guide_lines:
            ln_low = ln.lower()
            line_hits = [t for t in tokens if t in ln_low]
            if line_hits:
                matched_tokens.update(line_hits)
                sc = sum(3 if len(t) >= 4 else (2 if len(t) >= 3 else 1) for t in line_hits) + (2 if len(line_hits) >= 2 else 0)
                line_scores.append((sc, ln[:340]))
                total_score += sc
        if (
            (len(matched_tokens) >= 2 or id_hit > 0 or any(len(t) >= 4 for t in matched_tokens))
            and (total_score + id_hit + site_boost >= 4)
            and line_scores
        ):
            line_scores.sort(key=lambda x: (-x[0], len(x[1])))
            top_lines: List[str] = []
            seen_ln: set[str] = set()
            for _, ln in line_scores:
                if ln not in seen_ln:
                    seen_ln.add(ln)
                    top_lines.append(ln)
                if len(top_lines) >= max_lines:
                    break
            scored_guides.append((total_score + id_hit + site_boost, site_id, info.get("name") or site_id, top_lines))

    scored_guides.sort(key=lambda x: -x[0])
    return [
        {"site_id": sid, "name": name, "lines": lines}
        for _, sid, name, lines in scored_guides[:max_guides]
    ]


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
        guide_text = guides[site_id]["body"][:MAX_GUIDE_CHARS]
        try:
            from app.agent.site_map import site_menu_map
            from app.tools.campus_site_directory import CampusSiteDirectoryTool

            query = str((context or {}).get("query") or "")
            site_entry = next(
                (s for s in CampusSiteDirectoryTool._load_sites() if str(s.get("site_id") or "").lower() == site_id),
                None,
            )
            hosts = list(site_entry.get("allowed_hosts") or []) if site_entry else []
            if hosts:
                menus = await site_menu_map.lookup_menus(hosts, query=query, limit=10)
                if menus:
                    lines = ["", "## [자동 확인된 사이트 메뉴 직행 주소]"]
                    for m in menus:
                        lines.append(f"- {m['label']}: {m['url']}")
                    guide_text = (guide_text + "\n" + "\n".join(lines))[:MAX_GUIDE_CHARS]
        except Exception:
            pass
        return {"site_id": site_id, "guide": guide_text}
