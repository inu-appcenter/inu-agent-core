"""
인천대 게시판 공지 검색 (search_notices)

학교 홈페이지와 학과·기관 사이트는 같은 K2Web CMS를 쓴다. 게시판마다 RSS(`/bbs/<site>/<번호>/rssList.do?row=N`)가
최근 글 N개를 제목·작성일·부서·분류·본문 앞부분과 함께 준다. 화면의 쪽 번호 링크는 자바스크립트라 서버 브라우저로는
1쪽밖에 못 보지만, RSS로는 게시판 200개 글을 한 번에 훑을 수 있다.

이 도구는 여러 게시판을 동시에 읽어 키워드로 거르고, 마감이 지난 글은 따로 모으고, 상위 글은 본문까지 열어서
날짜에 요일과 '며칠 후/지남'을 붙여 돌려준다. 읽기만 하므로 승인이 필요 없다.
"""
import asyncio
import html as html_lib
import json
import logging
import re
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import httpx

from app.agent.dates import annotate_dates, latest_deadline, today_kst
from app.tools.campus_web_fetch import validate_inu_url

logger = logging.getLogger(__name__)

SEARCH_NOTICES = "search_notices"

RSS_ROWS = 200
FETCH_TIMEOUT = 12.0
MAX_BOARDS = 6
PYXIS = "pyxis"
LIB_API = "https://lib.inu.ac.kr/pyxis-api/1"
LIB_ROWS = 100
MAX_SITE_BOARDS = 4  # 사이트 첫 화면을 넣었을 때 훑을 게시판 수
MAX_RESULTS = 25
MAX_READ = 5
BODY_CHARS = 1800

_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; INU-Agent/1.0)"}

# 학교 홈페이지(www.inu.ac.kr) 공지 게시판
MAIN_BOARDS: Dict[str, Tuple[str, str, int]] = {
    "전체": ("www.inu.ac.kr", "inu", 2006),
    "학사": ("www.inu.ac.kr", "inu", 246),
    "학점교류": ("www.inu.ac.kr", "inu", 247),
    "일반": ("www.inu.ac.kr", "inu", 2611),
    "장학금": ("www.inu.ac.kr", "inu", 249),
    "등록금": ("www.inu.ac.kr", "inu", 250),
    "교육시험": ("www.inu.ac.kr", "inu", 252),
    "봉사": ("www.inu.ac.kr", "inu", 253),
}
# 생활원은 게시판이 둘이다: 입퇴사 공지(2003)와 생활지도·시설·행사 등 일반 공지(1521, 통금·벌점·택배실 등)
DORM_BOARDS = [("생활원-입퇴사", "www.inu.ac.kr", "dorm", 2003), ("생활원-일반", "www.inu.ac.kr", "dorm", 1521)]
_BOARD_ALIASES = {"장학": "장학금", "근로": "장학금", "일반/행사/모집": "일반", "행사": "일반", "모집": "일반",
                  "기숙사": "생활원", "dorm": "생활원", "학산도서관": "도서관", "library": "도서관", "공지": "전체", "공지사항": "전체"}

_BBS_PATH_RE = re.compile(r"/bbs/([A-Za-z0-9_]+)/(\d+)/")
_ITEM_RE = re.compile(r"<item>(.*?)</item>", re.S)
_TAG_RE = re.compile(r"<[^>]+>")


def _field(item: str, tag: str) -> str:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", item, re.S)
    if not m:
        return ""
    raw = m.group(1).replace("<![CDATA[", "").replace("]]>", "")
    # RSS 본문은 엔티티가 두 번 감싸여 있다(&amp;#9312; → ①)
    text = html_lib.unescape(html_lib.unescape(_TAG_RE.sub(" ", raw)))
    return re.sub(r"\s+", " ", text).strip()


def parse_rss(xml: str) -> List[Dict[str, Any]]:
    items = []
    for raw in _ITEM_RE.findall(xml or ""):
        link = _field(raw, "link").replace("?layout=unknown", "")
        if link.endswith("/artclView"):
            link += ".do"
        posted: Optional[date] = None
        try:
            posted = parsedate_to_datetime(_field(raw, "pubDate")).date()
        except (TypeError, ValueError):
            pass
        items.append({
            "title": _field(raw, "title"),
            "url": link,
            "posted": posted,
            "dept": _field(raw, "departmentName"),
            "category": _field(raw, "category"),
            "excerpt": _field(raw, "description"),
        })
    return items


def extract_article(html: str) -> str:
    """K2Web 글 화면에서 제목·작성 정보·본문·첨부파일 이름만 꺼낸다."""
    start = html.find('class="view-info"')
    if start < 0:
        start = html.find('class="view-title"')
    if start < 0:
        return ""
    end = html.find('class="view-navi"', start)
    start = html.find(">", start) + 1
    chunk = html[start:end if end > 0 else start + 60000]
    chunk = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", chunk, flags=re.S)
    # 글자마다 span으로 감싼 본문이 많아서, 인라인 태그는 공백 없이 지운다
    chunk = re.sub(r"</?(?:span|strong|b|i|u|em|font|a|sup|sub)\b[^>]*>", "", chunk, flags=re.I)
    chunk = re.sub(r"<br\s*/?>|</p>|</li>|</tr>|</h\d>", "\n", chunk, flags=re.I)
    text = html_lib.unescape(_TAG_RE.sub(" ", chunk))
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    text = text.split("다음글")[0].split("이전글")[0]
    return text.strip()


# 학교 공지에서 같은 것을 다르게 부르는 말. 키워드에 왼쪽 말이 들어 있으면 오른쪽 말도 함께 찾는다.
_SYNONYMS = [
    ("근로", ["근로", "봉사장학", "교내봉사"]),
    ("봉사장학", ["봉사장학", "근로"]),
    ("알바", ["근로", "봉사장학", "아르바이트"]),
    ("아르바이트", ["근로", "봉사장학", "아르바이트"]),
    ("셔틀", ["셔틀", "통학버스", "스쿨버스"]),
    ("통학버스", ["셔틀", "통학버스", "스쿨버스"]),
    ("통금", ["통금", "출입"]),
    ("이벤트", ["이벤트", "행사"]),
    ("행사", ["이벤트", "행사"]),
    ("졸업작품", ["졸업작품", "졸업논문", "졸업작품(논문)"]),
    ("졸업논문", ["졸업작품", "졸업논문"]),
    ("컴공", ["컴공", "컴퓨터공학"]),
    ("컴퓨터공학", ["컴퓨터공학", "컴공"]),
    ("기숙사", ["기숙사", "생활원", "생활관"]),
]


def extract_library_article(raw: str) -> str:
    try:
        data = json.loads(raw).get("data") or {}
    except ValueError:
        return ""
    body = str(data.get("content") or "")
    body = re.sub(r"<br\s*/?>|</p>|</li>|</tr>", "\n", body, flags=re.I)
    text = html_lib.unescape(_TAG_RE.sub("", body))
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    return f"{data.get('title') or ''}\n작성일 {str(data.get('dateCreated') or '')[:10]}\n{text}"


def _alternatives(token: str) -> List[str]:
    alts = [token]
    for key, extra in _SYNONYMS:
        if key in token:
            alts.extend(extra)
    return list(dict.fromkeys(alts))


def _keywords(args: Dict[str, Any]) -> List[str]:
    """화면에 보여 줄 검색어(동의어 포함)."""
    out: List[str] = []
    for q in _queries(args):
        for group in q:
            out.extend(group)
    return list(dict.fromkeys(out))[:16]


def _queries(args: Dict[str, Any]) -> List[List[List[str]]]:
    """검색어마다 [낱말별 대안 목록]. '컴공 졸업작품' → [[컴공, 컴퓨터공학], [졸업작품, 졸업논문, …]].
    검색어 하나는 모든 낱말이 들어 있어야 맞고(AND), 검색어끼리는 하나만 맞아도 된다(OR)."""
    kw = args.get("keywords")
    if isinstance(kw, str):
        kw = re.split(r"[,\n]", kw)
    words = [str(k).strip() for k in (kw or []) if str(k).strip()][:6]
    return [[_alternatives(t) for t in w.split()] for w in words]


def _score(item: Dict[str, Any], queries: List[List[List[str]]]) -> int:
    if not queries:
        return 1
    title = item["title"].replace(" ", "")
    allt = title + (item["excerpt"] + item["category"] + item["dept"]).replace(" ", "")
    score = 0
    for q in queries:
        if all(any(a.replace(" ", "") in title for a in group) for group in q):
            score += 3
        elif all(any(a.replace(" ", "") in allt for a in group) for group in q):
            score += 1
    return score


class NoticeSearcher:
    def __init__(self, client: Optional[httpx.AsyncClient] = None):
        self._client = client

    async def _get(self, url: str) -> Tuple[str, str]:
        if "/pyxis-api/" in url:
            return await self._get_json(url)
        return await self._get_raw(url, {})

    async def _get_json(self, url: str) -> Tuple[str, str]:
        # 도서관 API는 HTML을 달라고 하면 XML을 준다
        return await self._get_raw(url, {"Accept": "application/json"})

    async def _get_raw(self, url: str, headers: Dict[str, str]) -> Tuple[str, str]:
        ok, err = validate_inu_url(url)
        if not ok:
            return "", err
        try:
            if self._client is not None:
                resp = await self._client.get(url, headers=headers) if headers else await self._client.get(url)
            else:
                async with httpx.AsyncClient(timeout=FETCH_TIMEOUT, follow_redirects=True, headers=_HEADERS) as c:
                    resp = await c.get(url, headers=headers or None)
        except Exception as e:  # 네트워크 오류는 게시판 단위로 보고하고 나머지는 계속한다
            logger.warning(f"[NOTICE] fetch failed {url}: {e}")
            return "", f"불러오지 못함 ({type(e).__name__})"
        final = str(resp.url)
        if not validate_inu_url(final)[0]:
            return "", "학교 밖 주소로 이동해서 중단"
        if resp.status_code >= 400:
            return "", f"HTTP {resp.status_code}"
        return resp.text, ""

    async def _resolve_board(self, spec: str) -> Tuple[List[Tuple[str, str, str, int]], str]:
        """게시판 이름이나 주소를 [(표시 이름, host, site, 번호)]로 바꾼다. 사이트 첫 화면이면 게시판 여러 개."""
        spec = spec.strip()
        name = _BOARD_ALIASES.get(spec, spec)
        if name == "도서관" or "lib.inu.ac.kr" in spec:
            return [("학산도서관 공지", "lib.inu.ac.kr", PYXIS, 1)], ""
        if name == "생활원":
            return list(DORM_BOARDS), ""
        if name in MAIN_BOARDS:
            host, site, no = MAIN_BOARDS[name]
            return [(f"학교 공지-{name}", host, site, no)], ""
        if not spec.startswith("http"):
            spec = "https://" + spec
        ok, err = validate_inu_url(spec)
        if not ok:
            return [], err
        parsed = urlparse(spec)
        m = _BBS_PATH_RE.search(parsed.path)
        if m:
            return [(spec, parsed.hostname or "", m.group(1), int(m.group(2)))], ""
        # 메뉴 페이지(subview.do)나 사이트 첫 화면이면 그 안의 게시판 링크를 찾는다
        page, err = await self._get(spec)
        if not page:
            return [], err or "페이지가 비어 있음"
        refresh = re.search(r"url=([^\"'>]+)", page) if "http-equiv=\"refresh\"" in page.lower() else None
        if refresh:
            spec = urljoin(spec, refresh.group(1).strip())
            page, err = await self._get(spec)
            parsed = urlparse(spec)
        links = re.findall(r"(/bbs/[A-Za-z0-9_]+/\d+/)artclList\.do", page or "")
        if not links:
            return [], "이 페이지에서 게시판을 찾지 못함. 게시판 목록 주소(…/artclList.do 또는 공지 메뉴의 subview.do)를 넣으세요"
        # 첫 화면의 공지 위젯들(학과 공지, 장학, 취업 등)이 가리키는 게시판을 모두 훑는다
        boards = []
        for path in dict.fromkeys(links):
            m = _BBS_PATH_RE.search(path)
            boards.append((f"{parsed.hostname}{path}", parsed.hostname or "", m.group(1), int(m.group(2))))
        return boards[:MAX_SITE_BOARDS], ""

    async def _rss(self, board: Tuple[str, str, str, int]) -> Tuple[str, List[Dict[str, Any]], str]:
        label, host, site, no = board
        if site == PYXIS:
            return await self._library(label)
        xml, err = await self._get(f"https://{host}/bbs/{site}/{no}/rssList.do?row={RSS_ROWS}")
        items = parse_rss(xml)
        if not items and not err:
            err = "글을 읽지 못함"
        for it in items:
            it["board"] = label
        return label, items, err

    async def _library(self, label: str) -> Tuple[str, List[Dict[str, Any]], str]:
        """학산도서관은 K2Web이 아니라 공개 JSON API로 공지를 준다(목록에는 본문이 없다)."""
        raw, err = await self._get_json(f"{LIB_API}/bulletin-boards/1/bulletins?offset=0&max={LIB_ROWS}")
        items: List[Dict[str, Any]] = []
        try:
            rows = (json.loads(raw).get("data") or {}).get("list") or [] if raw else []
        except ValueError:
            rows, err = [], err or "응답을 읽지 못함"
        for r in rows:
            posted = None
            try:
                posted = datetime.strptime(str(r.get("dateCreated"))[:10], "%Y-%m-%d").date()
            except ValueError:
                pass
            items.append({
                "title": str(r.get("title") or ""), "url": f"{LIB_API}/bulletins/{r.get('id')}", "posted": posted,
                "dept": "학산도서관", "category": "", "excerpt": "", "board": label,
                "view": "도서관 홈페이지(https://lib.inu.ac.kr) 공지사항에서 제목으로 찾기",
            })
        return label, items, err if not items else ""

    async def _board_items(self, spec: str) -> List[Tuple[str, List[Dict[str, Any]], str]]:
        boards, err = await self._resolve_board(spec)
        if not boards:
            return [(spec, [], err)]
        return list(await asyncio.gather(*(self._rss(b) for b in boards)))

    async def search(self, args: Dict[str, Any]) -> str:
        today = today_kst()
        queries = _queries(args)
        words = _keywords(args)
        boards = args.get("boards") or ["전체"]
        if isinstance(boards, str):
            boards = [b for b in re.split(r"[,\n]", boards) if b.strip()]
        boards = list(dict.fromkeys(str(b) for b in boards))[:MAX_BOARDS]
        read = max(0, min(int(args.get("read_top") if args.get("read_top") is not None else 3), MAX_READ))
        include_closed = bool(args.get("include_closed"))

        results = [r for group in await asyncio.gather(*(self._board_items(b) for b in boards)) for r in group]
        seen, items, board_notes = set(), [], []
        for label, its, err in results:
            board_notes.append({"board": label, "posts_scanned": len(its), **({"error": err} if err else {})})
            for it in its:
                if it["url"] in seen:
                    continue
                seen.add(it["url"])
                it["score"] = _score(it, queries)
                if it["score"] > 0:
                    items.append(it)

        open_items, closed_items = [], []
        for it in items:
            dl = latest_deadline(it["title"], today, it["posted"])
            it["deadline"] = dl
            (closed_items if dl and dl < today else open_items).append(it)

        def order(it: Dict[str, Any]):
            # 마감 표기가 있는 열린 글을 마감 임박 순으로 → 최근 60일 글 → 오래된 글. 같은 묶음 안에서는 키워드 점수·최신 순
            dl = it["deadline"]
            posted = it["posted"] or date.min
            group = 0 if dl else (1 if (today - posted).days <= 60 else 2)
            return (group, dl or date.max, -it["score"], -posted.toordinal())

        open_items.sort(key=order)
        # 게시판을 여러 개 넣었으면 게시판마다 가장 잘 맞는 글을 맨 앞에 하나씩 둔다.
        # 한 게시판(예: 전체 공지)의 글이 상위를 다 차지해 다른 게시판(도서관 등)의 글이 본문 읽기에서 빠지지 않게.
        leaders, seen_boards = [], set()
        for it in sorted(open_items, key=lambda x: (-x["score"],) + order(x)):
            if it["board"] not in seen_boards:
                seen_boards.add(it["board"])
                leaders.append(it)
        open_items = leaders + [it for it in open_items if it not in leaders]
        closed_items.sort(key=lambda it: -(it["posted"] or date.min).toordinal())
        limit = max(1, min(int(args.get("max_results") or 15), MAX_RESULTS))
        shown = open_items[:limit]

        bodies = await asyncio.gather(*(self._get(it["url"]) for it in shown[:read]))
        for it, (page, err) in zip(shown[:read], bodies):
            text = (extract_library_article(page) if "/pyxis-api/" in it["url"] else extract_article(page)) if page else ""
            it["body"] = annotate_dates(text[:BODY_CHARS], today, it["posted"]) if text else f"(본문을 열지 못함: {err})"

        def view(it: Dict[str, Any]) -> Dict[str, Any]:
            out = {
                "title": annotate_dates(it["title"], today, it["posted"]),
                "url": it["url"],
                "posted": annotate_dates(it["posted"].isoformat(), today) if it["posted"] else "",
                "dept": it["dept"],
                "category": it["category"],
                "board": it["board"],
            }
            if it.get("view"):
                out["view"] = it["view"]
            if "body" in it:
                out["body"] = it["body"]
            else:
                out["excerpt"] = annotate_dates(it["excerpt"][:220], today, it["posted"])
            return out

        result: Dict[str, Any] = {
            "today": f"{today.isoformat()}({'월화수목금토일'[today.weekday()]})",
            "keywords": words,
            "boards": board_notes,
            "matched": len(open_items) + len(closed_items),
            "results": [view(it) for it in shown],
            "note": (
                "날짜 뒤 괄호는 실제 요일과 오늘 기준 거리다('지남'은 이미 지난 날짜). 요일은 이 표시를 그대로 쓴다. "
                "body가 없는 글은 excerpt가 본문 앞부분뿐이니, 답에 쓸 글은 browser_open으로 url을 열어 본문을 확인한다."
            ),
        }
        if len(open_items) > limit:
            result["more"] = f"조건에 맞는 글이 {len(open_items) - limit}개 더 있다. 키워드를 좁히거나 max_results를 늘린다."
        if closed_items:
            key = "closed" if include_closed else "closed_titles"
            result[key] = ([view(it) for it in closed_items[:10]] if include_closed
                           else [annotate_dates(it["title"], today, it["posted"]) for it in closed_items[:8]])
        if not shown and not closed_items:
            result["hint"] = "맞는 글이 없다. 키워드를 바꾸거나(동의어·짧은 단어) 다른 게시판·학과 사이트를 넣어 다시 찾는다. 결과가 없다는 것만으로 '없다'고 단정하지 않는다."
        return json.dumps(result, ensure_ascii=False)


async def search_notices(args: Dict[str, Any]) -> str:
    return await NoticeSearcher().search(args)


def search_notices_schema() -> Dict[str, Any]:
    return {"type": "function", "function": {
        "name": SEARCH_NOTICES,
        "description": (
            "인천대 공지 게시판(학교 홈페이지 공지, 생활원, 단과대·학과·기관 사이트)의 최근 글 200개씩을 한 번에 훑어 키워드로 찾습니다. "
            "화면 게시판은 1쪽만 볼 수 있지만 이 도구는 여러 게시판을 동시에 깊게 찾고, 마감 지난 글을 따로 빼며, 상위 글은 본문까지 읽어 옵니다. "
            "모집·장학·근로·신청 기간·행사처럼 공지를 찾는 질문에 먼저 쓰세요. 날짜에는 실제 요일과 '며칠 후/지남'이 붙어 나옵니다."
        ),
        "parameters": {"type": "object", "properties": {
            "keywords": {"type": "array", "items": {"type": "string"},
                         "description": "찾을 단어 1~6개(하나라도 맞으면 나옴). 동의어를 함께 넣으세요. 예: [\"근로\", \"봉사장학\", \"국가근로\"]. 비우면 최신 글"},
            "boards": {"type": "array", "items": {"type": "string"},
                       "description": "찾을 게시판(최대 6개). 이름: 전체, 학사, 학점교류, 일반, 장학금, 등록금, 교육시험, 봉사, 생활원, 도서관. "
                                      "학과·기관 사이트는 주소(예: https://cse.inu.ac.kr)나 공지 게시판 주소를 넣으세요. 기본값 [\"전체\"]"},
            "read_top": {"type": "integer", "description": "본문까지 읽을 상위 글 수(0~5, 기본 3)"},
            "max_results": {"type": "integer", "description": "돌려받을 글 수(기본 15, 최대 25)"},
            "include_closed": {"type": "boolean", "description": "마감 지난 글도 자세히 볼지(기본 false면 제목만)"},
        }, "required": []},
    }}
