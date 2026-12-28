"""HTML 본문 정제, 첨부파일·링크·게시일 추출, K2Web RSS 발견 및 청킹."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
from html.parser import HTMLParser
import re
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from app.crawler.k2web_registry import is_k2web_slug_owned_by_host
from app.crawler.url_utils import canonicalize_url

try:
    import trafilatura  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - optional in lightweight test envs
    trafilatura = None

_BBS_BOARD_RE = re.compile(r"/bbs/([A-Za-z0-9_]+)/(\d+)/")
_ATTACHMENT_EXT_RE = re.compile(r"\.(?:pdf|hwp|hwpx|doc|docx|xls|xlsx|ppt|pptx|zip)(?:[?#]|$)", re.IGNORECASE)
_ATTACHMENT_MARKER_RE = re.compile(r"(?:download\.do|fileDown|atchFile)", re.IGNORECASE)
_DATE_RE = re.compile(r"\b(20\d{2})[-./]\s*(0?[1-9]|1[0-2])[-./]\s*(0?[1-9]|[12]\d|3[01])\b")
_META_REFRESH_URL_RE = re.compile(r"url\s*=\s*['\"]?([^'\"\s;]+)", re.IGNORECASE)
_JS_REDIRECT_RE = re.compile(
    r"(?:window\.)?location(?:\.href)?\s*=\s*['\"]([^'\"]+)['\"]|location\.replace\(\s*['\"]([^'\"]+)['\"]\s*\)",
    re.IGNORECASE,
)
_LOGIN_TEXT_RE = re.compile(r"(?:통합로그인|포털\s*로그인|로그인이\s*필요|single\s*sign[- ]?on)", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"[ \t]+")
_ALL_WS_RE = re.compile(r"\s+")
_DUP_LEADING_TAG_RE = re.compile(r"^(\[[^\]]{1,20}\])\s+\1(?=\s|$)")
_PAGINATION_TITLE_RE = re.compile(r"\b\d+\s*페이지\s*\|")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_BOILERPLATE_LINE_RE = re.compile(
    r"^(?:본문\s*바로가기|주메뉴\s*바로가기|바로가기\s*메뉴|즐겨찾는\s*메뉴|전체메뉴|사이트맵|TOP)$",
    re.IGNORECASE,
)
_BOILERPLATE_INLINE_RE = re.compile(
    r"(?:풀팝업\s*\(\s*\d+\s*개\s*\)|/WEB-INF/jsp/[^\s|]+|\b[a-z0-9_]+_JW_MS_K2WT\w*|처음\s+\d+\s+.*?다음\s+페이지\s+끝)",
    re.IGNORECASE,
)
_VISUAL_WIDGET_TITLE_RE = re.compile(r"^비주얼\s*\(\s*\d+\s*개\s*\)$")
_GENERIC_TITLES = frozenset({
    "인천대학교",
    "국립인천대학교",
    "inu",
    "incheon national university",
    "게시판",
    "공지사항",
    "site move",
    "게시글 리스트",
    "게시물 리스트",
    "게시글 목록",
    "게시물 목록",
    "목록",
    "리스트",
})
_ARTICLE_TITLE_CLASSES = ("view-title", "artclviewtitle")

MAX_DISCOVERED_LINKS = 120
MAX_RSS_BOARDS = 6
MAX_ATTACHMENTS = 20
MAX_ANCHOR_LEN = 80


@dataclass
class ExtractedPage:
    title: str = ""
    headings: str = ""
    body_text: str = ""
    content_hash: str = ""
    published_at: Optional[datetime] = None
    attachments: List[Dict[str, str]] = field(default_factory=list)
    links: List[Tuple[str, str]] = field(default_factory=list)  # (canonical_url, anchor_text)
    rss_urls: List[str] = field(default_factory=list)
    redirect_url: Optional[str] = None
    is_login_wall: bool = False
    is_noise_page: bool = False


class _StructuredHtmlParser(HTMLParser):
    """표준 라이브러리 기반 HTML 파서: 제목, h1~h3, 본문(폴백), 첨부파일, 내부 링크, 로그인 폼 감지."""

    _IGNORE_TAGS = frozenset({"script", "style", "noscript", "svg", "iframe"})
    _BOILERPLATE_TAGS = frozenset({"nav", "footer", "aside"})
    _HEADING_TAGS = frozenset({"h1", "h2", "h3"})
    _BLOCK_TAGS = frozenset({
        "p", "div", "br", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6",
        "section", "article", "header", "blockquote",
    })

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self._ignore_depth = 0
        self._boilerplate_depth = 0
        self._in_title = False
        self._in_heading = False
        self._in_a = False
        self._article_title_depth = 0
        self._hidden_depth = 0
        self._current_href: Optional[str] = None
        self._current_a_parts: List[str] = []
        self.title_parts: List[str] = []
        self.article_title_parts: List[str] = []
        self.heading_parts: List[str] = []
        self.body_parts: List[str] = []
        self.attachments: List[Dict[str, str]] = []
        self.links: List[Tuple[str, str]] = []
        self._seen_links: set[str] = set()
        self._seen_attachments: set[str] = set()
        self.has_password_input = False
        self.meta_redirect: Optional[str] = None

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "meta" and attr_map.get("http-equiv", "").lower() == "refresh" and not self.meta_redirect:
            m = _META_REFRESH_URL_RE.search(attr_map.get("content", ""))
            if m:
                target = canonicalize_url(urljoin(self.base_url, m.group(1).strip()))
                if target:
                    self.meta_redirect = target
        if t in self._IGNORE_TAGS:
            self._ignore_depth += 1
            return
        if self._ignore_depth > 0:
            return
        if t in self._BOILERPLATE_TAGS:
            self._boilerplate_depth += 1
        cls_lower = attr_map.get("class", "").lower()
        cls_tokens = set(cls_lower.split())
        if self._hidden_depth > 0 or "hidden" in cls_tokens or "blind" in cls_tokens or "sr-only" in cls_tokens:
            self._hidden_depth += 1
        if self._article_title_depth > 0 or any(tok in cls_lower for tok in _ARTICLE_TITLE_CLASSES):
            self._article_title_depth += 1
        if t == "input" and attr_map.get("type", "").lower() == "password":
            self.has_password_input = True
        onclick = attr_map.get("onclick", "").strip()
        if onclick:
            js_m = _JS_REDIRECT_RE.search(onclick)
            if js_m:
                raw_target = (js_m.group(1) or js_m.group(2) or "").strip()
                if raw_target:
                    self._record_link(raw_target, "")
        if t == "title":
            self._in_title = True
        elif t in self._HEADING_TAGS and self._boilerplate_depth == 0:
            self._in_heading = True
        elif t == "a":
            href = attr_map.get("href", "").strip()
            if href:
                self._in_a = True
                self._current_href = href
                self._current_a_parts = []
        if t in self._BLOCK_TAGS and self._boilerplate_depth == 0:
            self.body_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._IGNORE_TAGS:
            if self._ignore_depth > 0:
                self._ignore_depth -= 1
            return
        if self._ignore_depth > 0:
            return
        if t in self._BOILERPLATE_TAGS and self._boilerplate_depth > 0:
            self._boilerplate_depth -= 1
        if self._article_title_depth > 0:
            self._article_title_depth -= 1
        if self._hidden_depth > 0:
            self._hidden_depth -= 1
        if t == "title":
            self._in_title = False
        elif t in self._HEADING_TAGS:
            self._in_heading = False
            self.heading_parts.append(" | ")
        elif t == "a" and self._in_a:
            href = self._current_href or ""
            anchor = _WHITESPACE_RE.sub(" ", "".join(self._current_a_parts)).strip()[:MAX_ANCHOR_LEN]
            self._record_link(href, anchor)
            self._in_a = False
            self._current_href = None
            self._current_a_parts = []
        if t in self._BLOCK_TAGS and self._boilerplate_depth == 0:
            self.body_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._ignore_depth > 0 or not data:
            return
        if self._in_title:
            self.title_parts.append(data)
        if self._article_title_depth > 0 and self._hidden_depth == 0:
            self.article_title_parts.append(data)
        if self._in_heading and self._boilerplate_depth == 0:
            self.heading_parts.append(data)
        if self._in_a:
            self._current_a_parts.append(data)
        if self._boilerplate_depth == 0:
            self.body_parts.append(data)

    def _record_link(self, raw_href: str, anchor: str) -> None:
        if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:", "tel:")):
            return
        full_url = urljoin(self.base_url, raw_href)
        if _ATTACHMENT_EXT_RE.search(full_url) or _ATTACHMENT_MARKER_RE.search(full_url):
            if full_url not in self._seen_attachments and len(self.attachments) < MAX_ATTACHMENTS:
                self._seen_attachments.add(full_url)
                name = anchor or urlparse(full_url).path.rsplit("/", 1)[-1]
                self.attachments.append({"name": name[:120], "url": full_url})
            return

        canon = canonicalize_url(full_url)
        if not canon or canon in self._seen_links or len(self.links) >= MAX_DISCOVERED_LINKS:
            return
        self._seen_links.add(canon)
        self.links.append((canon, anchor))


def strip_k2web_boilerplate(text: str) -> str:
    """K2Web CMS 공통 UI 문구(바로가기, 풀팝업, JSP 경로, 페이지네이션 꼬리)를 제거한다."""
    if not text:
        return ""
    cleaned = _BOILERPLATE_INLINE_RE.sub(" ", text)
    lines: List[str] = []
    for raw_line in cleaned.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = _WHITESPACE_RE.sub(" ", raw_line).strip(" -|")
        if not line or _BOILERPLATE_LINE_RE.match(line):
            continue
        lines.append(line)
    return _MULTI_NEWLINE_RE.sub("\n\n", "\n".join(lines)).strip()


def clean_notice_title(title: str) -> str:
    """제목 내부의 개행·탭·중복 공백을 한 줄로 압축하고 연속 중복 대괄호 말머리를 정리한다."""
    if not title:
        return ""
    cleaned = _ALL_WS_RE.sub(" ", str(title)).strip()
    while True:
        updated = _DUP_LEADING_TAG_RE.sub(r"\1", cleaned)
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def _normalize_text(text: str) -> str:
    return strip_k2web_boilerplate(text)


def _extract_published_at(text: str) -> Optional[datetime]:
    """본문/메타 텍스트에서 가장 앞선 유효 게시일(2018~현재+1)을 추출한다."""
    if not text:
        return None
    max_year = datetime.now(timezone.utc).year + 1
    for m in _DATE_RE.finditer(text[:2000]):
        try:
            year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if 2018 <= year <= max_year:
                return datetime(year, month, day, tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def discover_k2web_rss_urls(html: str, base_url: str) -> List[str]:
    """HTML 안의 K2Web 게시판 링크(/bbs/<site>/<board>/)에서 RSS 피드 URL을 만든다."""
    parsed_base = urlparse(base_url)
    host = (parsed_base.hostname or "").strip().lower()
    if not host:
        return []
    scheme = parsed_base.scheme.lower() if parsed_base.scheme.lower() in ("http", "https") else "https"
    seen: set[tuple[str, str]] = set()
    urls: List[str] = []
    for match in _BBS_BOARD_RE.finditer(html or ""):
        site_key, board_id = match.group(1), match.group(2)
        if site_key.lower() == "inu":
            # www.inu.ac.kr/bbs/inu/* 는 AppCenter-AI-Server 코어 RAG 담당이라 제외
            continue
        if (host == "inu.ac.kr" or host.endswith(".inu.ac.kr")) and not is_k2web_slug_owned_by_host(site_key, host):
            # K2Web 공유 WAS의 외래 게시판 링크는 교차 호스트 RSS로 등록하지 않는다
            continue
        key = (site_key, board_id)
        if key in seen:
            continue
        seen.add(key)
        raw_rss = f"{scheme}://{host}/bbs/{site_key}/{board_id}/rssList.do?row=100"
        urls.append(canonicalize_url(raw_rss) or raw_rss)
        if len(urls) >= MAX_RSS_BOARDS:
            break
    return urls


def extract_page(html: str, url: str) -> ExtractedPage:
    """HTML에서 제목, 헤딩, 본문, 첨부파일, 내부 링크, K2Web RSS 목록, 로그인 벽 여부를 추출한다."""
    parser = _StructuredHtmlParser(url)
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:
        pass

    raw_title = clean_notice_title("".join(parser.title_parts))[:300]
    article_title = clean_notice_title("".join(parser.article_title_parts))[:300]
    heading_list = [clean_notice_title(h) for h in "".join(parser.heading_parts).split("|") if clean_notice_title(h)]
    headings = " | ".join(heading_list)[:500]

    if article_title and article_title.lower() not in _GENERIC_TITLES:
        title = article_title
    elif raw_title and raw_title.lower() not in _GENERIC_TITLES:
        title = raw_title
    else:
        fallback_heading = next((h for h in heading_list if h.lower() not in _GENERIC_TITLES), "")
        title = (fallback_heading or raw_title)[:300]

    body = ""
    if trafilatura is not None and html:
        try:
            extracted = trafilatura.extract(
                html,
                url=url,
                include_tables=True,
                include_links=False,
                favor_recall=True,
            )
            if extracted:
                body = _normalize_text(extracted)
        except Exception:
            body = ""
    if not body:
        body = _normalize_text("".join(parser.body_parts))

    is_login_wall = parser.has_password_input and (
        len(body) < 800 or bool(_LOGIN_TEXT_RE.search(f"{title} {body[:400]}"))
    )
    raw_head = (html or "").lstrip().lower()
    title_lower = title.lower()
    is_noise_page = (
        ("관리모드" in title and "알림메세지" in title)
        or ("알림메세지" in title and len(body) < 300)
        or title_lower.startswith("rss 게시판")
        or raw_head.startswith(("<?xml", "<rss"))
        or (bool(_VISUAL_WIDGET_TITLE_RE.match(title)) and len(body) < 120)
    )

    content_hash = hashlib.sha256(f"{title}\n{headings}\n{body}".encode("utf-8")).hexdigest()
    published_at = _extract_published_at(f"{title}\n{body}")
    rss_urls = discover_k2web_rss_urls(html or "", url)

    redirect_url = parser.meta_redirect
    if not redirect_url and len(body) < 150 and html:
        js_match = _JS_REDIRECT_RE.search(html)
        if js_match:
            raw_target = (js_match.group(1) or js_match.group(2) or "").strip()
            if raw_target:
                redirect_url = canonicalize_url(urljoin(url, raw_target))

    links = list(parser.links)
    if redirect_url and all(existing != redirect_url for existing, _ in links):
        links.insert(0, (redirect_url, ""))

    return ExtractedPage(
        title=title,
        headings=headings,
        body_text=body,
        content_hash=content_hash,
        published_at=published_at,
        attachments=parser.attachments,
        links=links,
        rss_urls=rss_urls,
        redirect_url=redirect_url,
        is_login_wall=is_login_wall,
        is_noise_page=is_noise_page,
    )


def chunk_page(
    site_name: str,
    title: str,
    headings: str,
    body_text: str,
    anchor_texts: Optional[List[str]] = None,
    attachments: Optional[List[Dict[str, str]]] = None,
    *,
    chunk_size: int = 550,
    overlap: int = 80,
) -> List[str]:
    """문서를 450~600자 청크로 나누고 첫 청크에 사이트·제목·앵커·첨부 메타 헤더를 붙인다."""
    meta_parts = [f"[{site_name}] {title}".strip()]
    if headings:
        meta_parts.append(headings[:200])
    unique_anchors = list(dict.fromkeys(a.strip() for a in (anchor_texts or []) if a and a.strip()))[:8]
    if unique_anchors:
        meta_parts.append("링크: " + ", ".join(unique_anchors))
    att_names = [str(a.get("name") or "").strip() for a in (attachments or []) if a.get("name")][:10]
    if att_names:
        meta_parts.append("첨부: " + ", ".join(att_names))
    header = " | ".join(p for p in meta_parts if p)

    text = (body_text or "").strip()
    if not text:
        return [header] if header else []

    step = max(100, chunk_size - overlap)
    chunks: List[str] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + chunk_size)
        if end < len(text):
            # 가능한 한 문단·줄바꿈·문장 끝에서 자른다
            cut = max(text.rfind("\n", start + step // 2, end), text.rfind(". ", start + step // 2, end))
            if cut > start:
                end = cut + 1
        piece = text[start:end].strip()
        if piece:
            if not chunks:
                chunks.append(f"{header}\n{piece}" if header else piece)
            else:
                chunks.append(f"[{site_name}] {title}\n{piece}" if title else piece)
        if end >= len(text):
            break
        start = max(start + 1, end - overlap)
    return chunks
