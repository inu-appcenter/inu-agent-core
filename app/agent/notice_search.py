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

from app.agent.campus_sites import CALENDAR_URL, CALENDAR_WORDS, STATIC_PAGES, dept_site
from app.agent.dates import annotate_dates, latest_deadline, today_kst
from app.tools.campus_web_fetch import MAX_FETCH_BYTES, fetch_inu_url_bounded, validate_inu_url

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
MAX_DEPT_SITES = 2   # 검색어의 학과 이름으로 자동으로 더하는 학과 사이트 수
PAGE_CHARS = 2500    # 고정 안내 페이지에서 가져올 글자 수
CALENDAR_MONTHS = 3  # 학사일정은 이번 달부터 몇 달치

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
_BOARD_ALIASES = {
    "장학": "장학금", "근로": "장학금", "일반/행사/모집": "일반", "행사": "일반", "모집": "일반",
    "기숙사": "생활원", "dorm": "생활원", "학산도서관": "도서관", "library": "도서관",
    "공지": "전체", "공지사항": "전체", "학교": "전체", "학교공지": "전체",
}

_PINNED_TITLES = [("장학", "국가장학금"), ("근로", "국가근로장학금")]

_JOB_ROUTING_KEYWORDS = (
    "채용", "추천채용", "취업", "진로", "현장실습", "일학습병행", "기업탐방", "이력서", "면접",
)
_STARINU_ROUTING_KEYWORDS = (
    "비교과", "스타인유", "starinu", "유니포인트", "마일리지", "6c", "핵심역량",
)

_TOPIC_BOARDS = [
    ("계절학기", ["학사", "학점교류"]),
    ("학점교류", ["학점교류"]),
    ("장학", ["장학금"]),
    ("근로", ["장학금"]),
    ("기숙사", ["생활원"]),
    ("생활원", ["생활원"]),
    ("도서관", ["도서관"]),
]

_BBS_PATH_RE =re.compile(r"/bbs/([A-Za-z0-9_]+)/(\d+)/")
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
    # 게시판 말머리는 '[교외장학]'처럼 '금' 없이 쓰므로 '교외장학금'도 '교외장학'으로 찾는다(S30)
    if token.endswith("장학금") and len(token) > 3:
        alts.append(token[:-1])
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


def _score(item: Dict[str, Any], queries: List[List[List[str]]],
           dept_hosts: Optional[Dict[str, str]] = None) -> int:
    """dept_hosts: 학과 이름 낱말 → 그 학과 사이트 host. 학과 사이트 게시판의 글은 제목에 학과 이름이 없어도
    그 낱말을 만족한 것으로 본다('컴공 졸업작품' → cse.inu.ac.kr의 '졸업작품' 글)."""
    if not queries:
        return 1
    title = item["title"].replace(" ", "")
    allt = title + (item["excerpt"] + item["category"] + item["dept"]).replace(" ", "")
    host = item.get("host") or ""
    dept_hosts = dept_hosts or {}

    def own_site(group: List[str]) -> bool:
        return bool(host) and any(dept_hosts.get(a) == host for a in group)

    score = 0
    for q in queries:
        if all(own_site(g) or any(a.replace(" ", "") in title for a in g) for g in q):
            score += 3
        elif all(own_site(g) or any(a.replace(" ", "") in allt for a in g) for g in q):
            score += 1
    return score


_LIST_ROW_RE = re.compile(
    r'<a href="(/bbs/[A-Za-z0-9_]+/\d+/\d+/artclView\.do)"[^>]*>\s*<strong>(.*?)</strong>(.*?)(?=<a href="/bbs/|</tbody>)', re.S)


def parse_title_search(page: str, host: str, site: str, no: int) -> List[Dict[str, Any]]:
    """게시판 목록 화면에서 (제목, 주소, 작성자, 작성일)."""
    items = []
    for path, title, rest in _LIST_ROW_RE.findall(page or ""):
        if f"/bbs/{site}/{no}/" not in path:
            continue
        rest_text = re.sub(r"\s+", " ", _TAG_RE.sub(" ", rest))
        dept = re.search(r"작성자\s+(\S+)", rest_text)
        when = re.search(r"작성일\s+(\d{4})\.(\d{2})\.(\d{2})", rest_text)
        posted = None
        if when:
            try:
                posted = date(int(when.group(1)), int(when.group(2)), int(when.group(3)))
            except ValueError:
                pass
        items.append({
            "title": re.sub(r"\s+", " ", html_lib.unescape(_TAG_RE.sub("", title))).strip(),
            "url": f"https://{host}{path}", "posted": posted, "dept": dept.group(1) if dept else "",
            "category": "", "excerpt": "",
        })
    return items


def _title_word(queries: List[List[List[str]]]) -> str:
    """게시판 제목 검색에 넣을 낱말 하나: 첫 검색어에서 가장 긴(구체적인) 낱말."""
    if not queries:
        return ""
    words = [g[0] for g in queries[0] if g and not dept_site(g[0])]
    return max(words, key=len) if words else ""


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _html_text(chunk: str) -> str:
    chunk = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", chunk, flags=re.S | re.I)
    # 표 한 행은 한 줄로: 칸 안의 문단·줄바꿈 태그는 공백으로
    chunk = re.sub(r"<tr\b.*?</tr>",
                   lambda m: re.sub(r"\s+", " ", re.sub(r"<(?:/?p|/?div|br)\b[^>]*>", " ", m.group(0), flags=re.I)),
                   chunk, flags=re.S | re.I)
    chunk = re.sub(r"</t[dh]>", " | ", chunk, flags=re.I)
    chunk = re.sub(r"<br\s*/?>|</p>|</li>|</tr>|</h\d>|</div>", "\n", chunk, flags=re.I)
    text = html_lib.unescape(_TAG_RE.sub(" ", chunk))
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text)
    return re.sub(r"(?:\s*\|\s*)+\n", "\n", text).strip()


def extract_page(html: str) -> str:
    """K2Web 메뉴 페이지(subview.do)의 본문만. 메뉴·바닥글은 뺀다."""
    start = html.find('id="_contentBuilder"')
    if start < 0:
        return ""
    end = html.find("</main>", start)
    return _html_text(html[html.find(">", start) + 1:end if end > 0 else start + 80000])


def extract_calendar(html: str) -> List[str]:
    """학사일정 월별 화면의 일정 목록 표(calList)에서 '기간 일정' 줄을 꺼낸다."""
    start = html.find("calList")
    if start < 0:
        return []
    end = html.find("</table>", start)
    rows = re.findall(r"<th[^>]*>(.*?)</th>\s*<td[^>]*>(.*?)</td>", html[start:end], flags=re.S)
    out = []
    for when, what in rows:
        when = re.sub(r"\((?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\)", "", _html_text(when))
        when = re.sub(r"\s+", " ", when).strip()
        what = re.sub(r"\s+", " ", _html_text(what).replace("|", " ")).strip()
        if when and what:
            out.append(f"{when} {what}")
    return out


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

    async def _get_raw(self, url: str, headers: Dict[str, str],
                       form: Optional[Dict[str, str]] = None) -> Tuple[str, str]:
        """form을 주면 POST(학사일정 월 이동처럼 화면 버튼이 폼 전송인 경우). 읽기 전용 화면에만 쓴다."""
        ok, err = validate_inu_url(url)
        if not ok:
            return "", err
        try:
            if self._client is not None:
                if form is not None:
                    resp = await self._client.post(url, data=form)
                else:
                    resp = await self._client.get(url, headers=headers) if headers else await self._client.get(url)
                final = str(resp.url)
                if not validate_inu_url(final)[0]:
                    return "", "학교 밖 주소로 이동해서 중단"
                if resp.status_code >= 400:
                    return "", f"HTTP {resp.status_code}"
                return resp.text, ""

            merged_headers = {**_HEADERS, **(headers or {})}
            async with httpx.AsyncClient(timeout=FETCH_TIMEOUT, follow_redirects=False) as c:
                status_code, final, _resp_headers, encoding_hint, raw = await fetch_inu_url_bounded(
                    c,
                    url,
                    headers=merged_headers,
                    method="POST" if form is not None else "GET",
                    data=form,
                    max_bytes=MAX_FETCH_BYTES,
                )
        except ValueError as e:
            return "", str(e)
        except Exception as e:  # 네트워크 오류는 게시판 단위로 보고하고 나머지는 계속한다
            logger.warning(f"[NOTICE] fetch failed {url}: {e}")
            return "", f"불러오지 못함 ({type(e).__name__})"
        if not validate_inu_url(final)[0]:
            return "", "학교 밖 주소로 이동해서 중단"
        if status_code >= 400:
            return "", f"HTTP {status_code}"
        try:
            return raw.decode(encoding_hint or "utf-8", errors="replace"), ""
        except LookupError:
            return raw.decode("utf-8", errors="replace"), ""

    async def _resolve_board(self, spec: str) -> Tuple[List[Tuple[str, str, str, int]], str]:
        """게시판 이름이나 주소를 [(표시 이름, host, site, 번호)]로 바꾼다. 사이트 첫 화면이면 게시판 여러 개."""
        spec = spec.strip()
        if not spec:
            supported = ", ".join((*MAIN_BOARDS.keys(), "생활원", "도서관"))
            return [], f"게시판 이름이 비어 있습니다. 사용 가능한 게시판: {supported} 또는 학과명/인천대 URL"
        compact = re.sub(r"\s+", "", spec)
        lower = spec.lower()
        stripped = re.sub(r"(?:공지사항|공지)$", "", compact).strip()
        name = (
            _BOARD_ALIASES.get(spec)
            or _BOARD_ALIASES.get(lower)
            or _BOARD_ALIASES.get(compact)
            or _BOARD_ALIASES.get(compact.lower())
            or _BOARD_ALIASES.get(stripped)
            or _BOARD_ALIASES.get(stripped.lower())
            or stripped
            or spec
        )
        if name == "도서관" or "lib.inu.ac.kr" in spec:
            return [("학산도서관 공지", "lib.inu.ac.kr", PYXIS, 1)], ""
        if name == "생활원":
            return list(DORM_BOARDS), ""
        if name in MAIN_BOARDS:
            host, site, no = MAIN_BOARDS[name]
            return [(f"학교 공지-{name}", host, site, no)], ""
        if "." not in spec:
            resolved_dept = dept_site(spec) or (dept_site(stripped) if stripped else None)
            if resolved_dept:  # '컴퓨터공학부'처럼 학과 이름만 넣은 경우
                spec = resolved_dept
            else:
                supported = ", ".join((*MAIN_BOARDS.keys(), "생활원", "도서관"))
                return [], f"지원하지 않는 게시판 이름('{spec}')입니다. 사용 가능한 게시판: {supported} 또는 학과명/인천대 URL"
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

    async def _title_search(self, board: Tuple[str, str, str, int], word: str) -> List[Dict[str, Any]]:
        """게시판 자체 제목 검색(화면의 검색 폼과 같은 POST). RSS 200개보다 오래된 글(학기 초 공지 등)을 찾는다."""
        label, host, site, no = board
        form = {"srchColumn": "sj", "srchWrd": word, "layout": "", "bbsClSeq": "", "bbsOpenWrdSeq": "",
                "isViewMine": "false", "page": "1"}
        page, _err = await self._get_raw(f"https://{host}/bbs/{site}/{no}/artclList.do", {}, form=form)
        return parse_title_search(page, host, site, no)

    async def _rss(self, board: Tuple[str, str, str, int], word: str = "") -> Tuple[str, List[Dict[str, Any]], str]:
        label, host, site, no = board
        if site == PYXIS:
            return await self._library(label)
        jobs = [self._get(f"https://{host}/bbs/{site}/{no}/rssList.do?row={RSS_ROWS}")]
        if word:
            jobs.append(self._title_search(board, word))
        got = await asyncio.gather(*jobs)
        xml, err = got[0]
        items = parse_rss(xml)
        if word:
            known = {it["url"].split("?")[0] for it in items}
            items += [it for it in got[1] if it["url"] not in known]
        if not items and not err:
            err = "글을 읽지 못함"
        for it in items:
            it["board"] = label
            it["host"] = host.lower()
            # 학과 사이트 RSS도 글 주소를 www.inu.ac.kr로 준다. 같은 글이 학과 사이트에서도 열리니 학과 주소로 바꾼다
            parsed = urlparse(it["url"])
            if parsed.hostname and parsed.hostname != host and parsed.path.startswith(f"/bbs/{site}/"):
                it["url"] = parsed._replace(netloc=host).geturl()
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

    async def _static_page(self, title: str, url: str, today: date) -> Dict[str, Any]:
        page, err = await self._get(url)
        text = extract_page(page) if page else ""
        if not text:
            return {"title": title, "url": url, "error": err or "내용을 읽지 못함"}
        return {"title": title, "url": url, "text": annotate_dates(text[:PAGE_CHARS], today)}

    async def _calendar(self, today: date) -> Dict[str, Any]:
        months = []
        y, m = today.year, today.month
        for _ in range(CALENDAR_MONTHS):
            months.append((y, m))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        pages = await asyncio.gather(*(
            self._get_raw(CALENDAR_URL, {}, form={"year": str(yy), "month": f"{mm:02d}"}) for yy, mm in months))
        lines: List[str] = []
        for page, _err in pages:
            for line in extract_calendar(page):
                if line not in lines:
                    lines.append(line)
        title = f"학사일정 {months[0][0]}.{months[0][1]:02d}~{months[-1][0]}.{months[-1][1]:02d}"
        if not lines:
            return {"title": title, "url": CALENDAR_URL, "error": "일정을 읽지 못함"}
        return {"title": title, "url": CALENDAR_URL, "text": annotate_dates("\n".join(lines), today)}

    async def _board_items(self, spec: str, word: str = "") -> List[Tuple[str, List[Dict[str, Any]], str]]:
        boards, err = await self._resolve_board(spec)
        if not boards:
            return [(spec, [], err)]
        return list(await asyncio.gather(*(self._rss(b, word) for b in boards)))

    async def search(self, args: Dict[str, Any]) -> str:
        today = today_kst()
        queries = _queries(args)
        words = _keywords(args)
        boards = args.get("boards") or ["전체"]
        if isinstance(boards, str):
            boards = [b for b in re.split(r"[,\n]", boards) if b.strip()]
        boards = list(dict.fromkeys(str(b) for b in boards))[:MAX_BOARDS]
        # 주제에 맞는 게시판을 모델이 빠뜨려도 함께 훑는다(예: 계절학기 → 타대학 학점교류 모집이 학점교류 게시판에만 있음)
        raw_words = " ".join(w for q in queries for g in q for w in g)
        chosen = {_BOARD_ALIASES.get(b, b) for b in boards}
        for key, extra in _TOPIC_BOARDS:
            if key in raw_words:
                for b in extra:
                    if b not in chosen and len(boards) < MAX_BOARDS:
                        boards.append(b)
                        chosen.add(b)
        read =max(0, min(int(args.get("read_top") if args.get("read_top") is not None else 3), MAX_READ))
        include_closed = bool(args.get("include_closed"))

        # 검색어에 학과 이름이 있으면 그 학과 사이트 게시판도 함께 훑는다(학과 공지는 학교 공지에 안 올라온다)
        dept_hosts: Dict[str, str] = {}
        added_sites: List[str] = []
        for q in queries:
            for group in q:
                site = next((s for s in (dept_site(a) for a in group) if s), None)
                if not site or _host(site) == "www.inu.ac.kr":
                    continue
                for a in group:
                    dept_hosts[a] = _host(site)
                given = {_host(b if b.startswith("http") else "https://" + b) for b in boards if "." in b}
                if _host(site) not in given and site not in added_sites and len(added_sites) < MAX_DEPT_SITES:
                    added_sites.append(site)
        boards = boards + added_sites

        # 셔틀 시간표·편의시설·학사일정처럼 공지가 아니라 고정 페이지에 답이 있는 주제는 그 페이지도 가져온다
        raw_kw = args.get("keywords") or []
        joined = " ".join(_keywords(args)) + " " + (raw_kw if isinstance(raw_kw, str) else " ".join(map(str, raw_kw)))
        matched_pages = [
            self._static_page(title, url, today)
            for triggers, title, url in STATIC_PAGES
            if any(t in joined for t in triggers)
        ]
        page_jobs = matched_pages[:3]
        if any(w in joined for w in CALENDAR_WORDS):
            page_jobs.append(self._calendar(today))

        board_groups, pages = await asyncio.gather(
            asyncio.gather(*(self._board_items(b, _title_word(queries)) for b in boards)), asyncio.gather(*page_jobs))
        results = [r for group in board_groups for r in group]
        seen, items, board_notes = set(), [], []
        for label, its, err in results:
            board_notes.append({"board": label, "posts_scanned": len(its), **({"error": err} if err else {})})
            for it in its:
                if it["url"] in seen:
                    continue
                seen.add(it["url"])
                it["score"] = _score(it, queries, dept_hosts)
                if it["score"] > 0:
                    items.append(it)

        open_items, closed_items = [], []
        for it in items:
            dl = latest_deadline(it["title"], today, it["posted"])
            if dl is None:
                # 제목에 기한이 없으면 본문 앞부분의 기한으로 순서만 정한다(앞으로 올 날짜만).
                # 본문 앞부분의 지난 날짜(행사일 등)로 글을 '마감'으로 빼지는 않는다.
                body_dl = latest_deadline(it["excerpt"], today, it["posted"])
                if body_dl and body_dl >= today:
                    dl = body_dl
                (open_items).append(it)
            else:
                (closed_items if dl < today else open_items).append(it)
            it["deadline"] = dl

        def order(it: Dict[str, Any]):
            # 마감 표기가 있는 열린 글을 마감 임박 순으로 → 최근 60일 글 → 오래된 글. 같은 묶음 안에서는 키워드 점수·최신 순
            dl = it["deadline"]
            posted = it["posted"] or date.min
            group = 0 if dl else (1 if (today - posted).days <= 60 else 2)
            # 제목에 검색어가 그대로 있는 글(점수 3 이상)을 본문에만 걸린 글보다 앞에 둔다.
            # 마감 표기가 없는 '[교외장학] 협성장학생' 글이 본문만 걸린 마감 글들에 밀려 빠진 일이 있었다(S30)
            strong = 0 if it["score"] >= 3 else 1
            return (strong, group, dl or date.max, -it["score"], -posted.toordinal())

        open_items.sort(key=order)
        # 게시판을 여러 개 넣었으면 게시판마다 가장 잘 맞는 글을 맨 앞에 하나씩 둔다.
        # 한 게시판(예: 전체 공지)의 글이 상위를 다 차지해 다른 게시판(도서관 등)의 글이 본문 읽기에서 빠지지 않게.
        leaders, seen_boards = [], set()
        for it in sorted(open_items, key=lambda x: (-x["score"],) + order(x)):
            if it["board"] not in seen_boards:
                seen_boards.add(it["board"])
                leaders.append(it)
        open_items = leaders + [it for it in open_items if it not in leaders]
        # 전교생 대상 정기 신청(한국장학재단 국가장학금·국가근로 1차 등)은 마감이 멀어도 맨 앞에 둔다(S19)
        pins = [p for key, p in _PINNED_TITLES if key in raw_words]
        if pins:
            pinned = [it for it in open_items if any(p in it["title"].replace(" ", "") for p in pins)
                      and "신청" in it["title"] and it["deadline"] and it["deadline"] >= today][:2]
            open_items = pinned + [it for it in open_items if it not in pinned]
        closed_items.sort(key=lambda it: -(it["posted"] or date.min).toordinal())
        limit = max(1, min(int(args.get("max_results") or 15), MAX_RESULTS))
        shown = open_items[:limit]

        bodies = await asyncio.gather(*(self._get(it["url"]) for it in shown[:read]))
        from app.crawler.piggyback import piggyback_indexer

        for it, (page, err) in zip(shown[:read], bodies):
            if page and "/pyxis-api/" not in it["url"]:
                piggyback_indexer.schedule_html(it["url"], page, anchor_text=str(it.get("title") or ""))
            text = (extract_library_article(page) if "/pyxis-api/" in it["url"] else extract_article(page)) if page else ""
            it["body"] = annotate_dates(text[:BODY_CHARS], today, it["posted"]) if text else f"(본문을 열지 못함: {err})"

        def view(it: Dict[str, Any]) -> Dict[str, Any]:
            out = {
                "title": annotate_dates(it["title"], today, it["posted"]),
                "url": it["url"],
                # 작성일은 요일만 붙인다('지남' 표시는 기한과 헷갈린다)
                "posted": f"{it['posted'].isoformat()}({'월화수목금토일'[it['posted'].weekday()]})" if it["posted"] else "",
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
        if pages or added_sites:
            # 도구 결과는 앞에서부터 잘리므로(runtime NOTICE_RESULT_CHARS) 고정 페이지를 글 목록보다 앞에 둔다
            head: Dict[str, Any] = {"today": result.pop("today")}
            if pages:
                head["pages"] = list(pages)
                head["pages_note"] = ("pages는 이 주제의 고정 안내 페이지(시간표·시설·학사일정) 내용이다. "
                                      "공지보다 이 내용을 먼저 보고, 답에 쓰면 그 url을 출처로 준다. "
                                      "results에 이 주제의 운행·운영 기간 공지(학기 운행 안내 등)가 있으면 그 기간이 언제 끝나는지"
                                      "(예: ~12/14(월)까지)와 빠지는 기간(보강기간·방학 등)을 시간표와 함께 꼭 알린다.")
            if added_sites:
                head["dept_sites"] = added_sites
            result = {**head, **result}
        if len(open_items) > limit:
            result["more"] = f"조건에 맞는 글이 {len(open_items) - limit}개 더 있다. 키워드를 좁히거나 max_results를 늘린다."
        if closed_items:
            key = "closed" if include_closed else "closed_titles"
            result[key] = ([view(it) for it in closed_items[:10]] if include_closed
                           else [annotate_dates(it["title"], today, it["posted"]) for it in closed_items[:8]])
        if not shown and not closed_items and not pages:
            result["hint"] = "맞는 글이 없다. 키워드를 바꾸거나(동의어·짧은 단어) 다른 게시판·학과 사이트를 넣어 다시 찾는다. 결과가 없다는 것만으로 '없다'고 단정하지 않는다."
        joined_kw = " ".join(words).lower()
        has_job_site = any("job.inu.ac.kr" in str(b).lower() for b in (boards or []))
        if any(k in joined_kw for k in _JOB_ROUTING_KEYWORDS) and not has_job_site:
            result["routing_hint"] = (
                "채용공고·추천채용·진로취업프로그램·취업상담의 실제 목록은 취업경력개발원"
                "(https://job.inu.ac.kr/job/11789/subview.do, /job/11778/subview.do)에 있습니다. "
                "학교 일반 공지 검색 결과만으로 '없다'고 답하지 말고 read_site_guide('job') 후 browser_open으로 직접 확인하세요."
            )
        elif any(k in joined_kw for k in _STARINU_ROUTING_KEYWORDS) and len(shown) < 2:
            result["routing_hint"] = (
                "비교과 모집·유니포인트·6C 역량 상세 정보는 read_site_guide('starinu') 및 "
                "search_knowledge 또는 STARinU(https://starinu.inu.ac.kr)에서 확인하세요."
            )
        return json.dumps(result, ensure_ascii=False)


async def search_notices(args: Dict[str, Any]) -> str:
    return await NoticeSearcher().search(args)


def search_notices_schema() -> Dict[str, Any]:
    return {"type": "function", "function": {
        "name": SEARCH_NOTICES,
        "description": (
            "인천대 공지 게시판(학교 홈페이지 공지, 생활원, 단과대·학과·기관 사이트)의 최근 글 200개씩을 한 번에 훑어 키워드로 찾습니다. "
            "일반 공지·학사일정·장학·근로·생활원·도서관 공지를 찾을 때 쓰세요. "
            "(채용공고·추천채용·진로취업프로그램은 취업경력개발원 job.inu.ac.kr에 있으므로 read_site_guide('job') 후 browser_open으로 확인하세요.) "
            "날짜에는 실제 요일과 '며칠 후/지남'이 붙어 나옵니다."
        ),
        "parameters": {"type": "object", "properties": {
            "keywords": {"type": "array", "items": {"type": "string"},
                         "description": "찾을 단어 1~6개(하나라도 맞으면 나옴). 동의어를 함께 넣으세요. 예: [\"근로\", \"봉사장학\", \"국가근로\"]. 비우면 최신 글"},
            "boards": {"type": "array", "items": {"type": "string"},
                       "description": "찾을 게시판(최대 6개). 이름: 전체, 학사, 학점교류, 일반, 장학금, 등록금, 교육시험, 봉사, 생활원, 도서관. "
                                      "학과·기관 사이트는 학과 이름(예: 컴퓨터공학부)이나 주소(예: https://cse.inu.ac.kr), 공지 게시판 주소를 넣으세요. "
                                      "검색어에 학과 이름이 있으면 그 학과 사이트는 자동으로 함께 찾습니다. "
                                      "셔틀·편의시설·학사일정(휴학·기말·계절학기 등) 주제는 고정 안내 페이지 내용도 pages로 함께 옵니다. 기본값 [\"전체\"]"},
            "read_top": {"type": "integer", "description": "본문까지 읽을 상위 글 수(0~5, 기본 3)"},
            "max_results": {"type": "integer", "description": "돌려받을 글 수(기본 15, 최대 25)"},
            "include_closed": {"type": "boolean", "description": "마감 지난 글도 자세히 볼지(기본 false면 제목만)"},
        }, "required": []},
    }}
