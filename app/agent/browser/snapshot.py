"""
HTML → 페이지 스냅샷 (본문 텍스트 + 번호가 붙은 조작 가능 요소)

서버 백엔드에서 쓰는 파서. 클라이언트(확장 프로그램)도 같은 형태의 스냅샷을 돌려준다.
요소 형식:
  {"ref": "e3", "kind": "link"|"button"|"input"|"select"|"textarea"|"checkbox"|"radio"|"password",
   "name": "보이는 이름", "href"?: str, "form"?: int, "field"?: str, "value"?: str,
   "options"?: [{"text","value"}], "checked"?: bool, "submit"?: bool}
폼 형식: {"index": int, "action": str, "method": "GET"|"POST", "fields": {name: value}}
"""
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse
import re

from app.core.logging import logger
from app.tools.campus_web_fetch import validate_inu_url

MAX_TEXT_CHARS = 30000
MAX_ELEMENTS = 400
MAX_CONTENT_IMAGES = 5
_SKIP_IMAGE_RE = re.compile(
    r"(?:logo|icon|ico_|btn_|button|bullet|arrow|bg_|sprite|banner|badge|sns_|spacer|blank|pixel|1x1)",
    re.I,
)

_IGNORE_TAGS = {"script", "style", "noscript", "svg", "template"}
_BLOCK_TAGS = {
    "p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article",
    "header", "footer", "nav", "blockquote", "table", "ul", "ol", "dl", "dt", "dd", "form", "fieldset",
}
_CELL_TAGS = {"td", "th"}
_TEXT_INPUT_TYPES = {"", "text", "search", "email", "number", "date", "tel", "url", "month", "week", "time"}
_WS = re.compile(r"\s+")
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_BOILER_TAGS = {"nav", "header", "footer", "aside"}
_STRICT_BOILER_ATTR = re.compile(
    r"(^|[\s_\-])(gnb|lnb|snb|tnb|allmenu|sitemap|skip|breadcrumb|family[_-]?site)([\s_\-]|$)",
    re.I,
)
# 페이지 외곽 셸의 메뉴·머리말·꼬리말 영역으로 보이는 id/class (카드·모달 내부 *-header/*-footer/*-popup/*-location 제외)
_BOILER_ATTR = re.compile(
    r"(^|[\s_\-])(gnb|lnb|snb|tnb|nav|navi|navigation|allmenu|sitemap|skip|quick([_-]?menu)?|util([_-]?menu)?|"
    r"family([_-]?site)?|breadcrumb|(main|site|global|top|page)[_-]?header|(main|site|global|top|page)[_-]?footer|"
    r"(top|side|sub|mobile)[_-]?menu|lang([_-]?menu)?)([\s_\-]|$)",
    re.I,
)
_MAIN_ATTR = re.compile(r"(^|[\s_\-])(contents?|container_?sub|sub_?content|main|article|board|bbs|view)([\s_\-]|\d|$)", re.I)
_NOISE_LINE = re.compile(r"^(fnctId=|/WEB-INF/|inu_sub$|RSS 2\.0$|새창$|\w+_JW_\w+$|\w+=[^ ]*(,\w+=[^ ]*){2,}$|(begin|end)Date :)")
_SR_ONLY_WORDS = re.compile(r"\s*새창\s*")
_CAL_NOISE = re.compile(r"\s*beginDate : \d+ monthDay : \d+ endDate : \d+ monthDay : \d+")


def _clean(s: str) -> str:
    return _WS.sub(" ", s or "").strip()


def _name(s: str) -> str:
    """링크/버튼 이름 정리: 스크린리더용 '새창' 제거, 'A A'처럼 반복된 이름 접기."""
    s = _clean(_SR_ONLY_WORDS.sub(" ", s or ""))
    words = s.split(" ")
    half = len(words) // 2
    if half and len(words) % 2 == 0 and words[:half] == words[half:]:
        s = " ".join(words[:half])
    words = s.split(" ")
    if len(words) == 3 and words[0] == words[1] == words[2]:
        s = words[0]
    return s


_K2_PAGE_RE = re.compile(r"page_link\(\s*['\"]?(\d+)['\"]?\s*\)", re.I)
_K2_LIST_RE = re.compile(r"/bbs/([\w-]+)/(\d+)/artclList\.do")


def _k2web_board(attrs: Dict[str, str]) -> Optional[Tuple[str, str, str]]:
    """학교 CMS(K2Web) 게시글 링크(<a href="#" data-site-id data-fnct-no data-bbs-artcl-seq>) → (site, fnct, seq)"""
    seq = attrs.get("data-bbs-artcl-seq") or attrs.get("data-artcl-seq") or ""
    fnct = attrs.get("data-fnct-no") or ""
    site = attrs.get("data-site-id") or ""
    if seq.isdigit() and fnct.isdigit() and re.fullmatch(r"[\w-]+", site):
        return site, fnct, seq
    return None


def _k2web_page_href(href: str, board: Optional[Tuple[str, str]], base_url: str) -> Optional[str]:
    """javascript:page_link('3') → 게시판 목록의 실제 주소(/bbs/<site>/<fnct>/artclList.do?page=3).
    현재 주소가 이미 목록이면 검색 조건 등 다른 파라미터를 유지한다."""
    m = _K2_PAGE_RE.search(href or "")
    if not m:
        return None
    parsed = urlparse(base_url)
    if _K2_LIST_RE.search(parsed.path):
        params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "page"]
        return parsed.path + "?" + urlencode(params + [("page", m.group(1))])
    if board:
        return f"/bbs/{board[0]}/{board[1]}/artclList.do?page={m.group(1)}"
    return None


class _SnapshotParser(HTMLParser):
    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.ignore_depth = 0
        self.tag_stack: List[Tuple[str, bool, bool]] = []  # (tag, 메뉴 영역 시작, 본문 영역 시작)
        self.boiler_depth = 0
        self.main_depth = 0
        self.tr_depth = 0
        self.refresh: Optional[str] = None
        self.main_text_parts: List[str] = []
        self.in_title = False
        self.title_parts: List[str] = []
        self.text_parts: List[str] = []
        self.elements: List[Dict[str, Any]] = []
        self.forms: List[Dict[str, Any]] = []
        self.form_stack: List[int] = []
        self.has_password = False
        # 열린 요소(텍스트를 모아야 하는 a / button / select / textarea / label)
        self.open_link: Optional[Dict[str, Any]] = None
        self.open_button: Optional[Dict[str, Any]] = None
        self.open_select: Optional[Dict[str, Any]] = None
        self.open_option: Optional[Dict[str, Any]] = None
        self.open_textarea: Optional[Dict[str, Any]] = None
        self.open_label: Optional[Dict[str, Any]] = None
        self.labels_by_id: Dict[str, str] = {}
        self.element_ids: Dict[str, Dict[str, Any]] = {}
        self.seen_hrefs: set = set()
        self.seen_images: set = set()
        self.images: List[str] = []
        self.k2_board: Optional[Tuple[str, str]] = None

    # ----------------------------------------------------------------- utils
    def _current_form(self) -> Optional[int]:
        return self.form_stack[-1] if self.form_stack else None

    def _add(self, el: Dict[str, Any], dom_id: str = "") -> Optional[Dict[str, Any]]:
        if len(self.elements) >= MAX_ELEMENTS * 2:
            return None
        if self.boiler_depth:
            el["nav"] = True
        self.elements.append(el)
        if dom_id:
            self.element_ids[dom_id] = el
        return el

    # ---------------------------------------------------------------- parser
    def handle_starttag(self, tag: str, attrs_list: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in _IGNORE_TAGS:
            self.ignore_depth += 1
            return
        if self.ignore_depth:
            return
        a = {k.lower(): (v or "") for k, v in attrs_list}

        if t not in _VOID_TAGS:
            attr_text = f"{a.get('id', '')} {a.get('class', '')}"
            is_main = t in ("main", "article") or a.get("role") == "main" or bool(_MAIN_ATTR.search(attr_text))
            if self.main_depth > 0:
                starts_boiler = (
                    t == "nav"
                    or a.get("role") == "navigation"
                    or bool(_STRICT_BOILER_ATTR.search(attr_text))
                )
            else:
                starts_boiler = (
                    t in _BOILER_TAGS or a.get("role") in ("navigation", "banner", "contentinfo")
                    or (bool(_BOILER_ATTR.search(attr_text)) and not is_main)
                )
            if is_main:
                self.main_depth += 1
            if starts_boiler:
                self.boiler_depth += 1
            self.tag_stack.append((t, starts_boiler, is_main))

        if t == "title":
            self.in_title = True
            return
        if t == "tr":
            self.tr_depth += 1
        if t in _BLOCK_TAGS:
            self._text("\n")
        elif t in _CELL_TAGS:
            self._text(" | ")

        if t == "form":
            self.forms.append({
                "index": len(self.forms),
                "action": urljoin(self.base_url, a.get("action") or self.base_url),
                "method": (a.get("method") or "GET").upper(),
                "fields": {},
            })
            self.form_stack.append(len(self.forms) - 1)
        elif t == "a":
            href = a.get("href", "").strip()
            label = a.get("title") or a.get("aria-label") or ""
            k2 = _k2web_board(a)
            if k2:
                self.k2_board = (k2[0], k2[1])
                js_href = f"/bbs/{k2[0]}/{k2[1]}/{k2[2]}/artclView.do"
            else:
                js_href = _k2web_page_href(href, self.k2_board, self.base_url)
            if js_href:
                resolved = urljoin(self.base_url, js_href)
                self.open_link = {"kind": "link", "href": resolved, "name_parts": [label] if label else []}
            elif href and not href.lower().startswith(("#", "javascript:", "mailto:", "tel:")):
                resolved = urljoin(self.base_url, href)
                self.open_link = {"kind": "link", "href": resolved, "name_parts": [label] if label else []}
            else:
                self.open_link = None
        elif t == "meta" and a.get("http-equiv", "").lower() == "refresh":
            m = re.search(r"url\s*=\s*['\"]?([^'\";]+)", a.get("content", ""), re.I)
            if m:
                self.refresh = urljoin(self.base_url, m.group(1).strip())
        elif t in ("iframe", "frame") and a.get("src"):
            # 서버는 프레임 안을 따라가지 않으므로 프레임 주소를 링크로 노출한다
            src = urljoin(self.base_url, a["src"])
            if validate_inu_url(src)[0] and src not in self.seen_hrefs:
                self.seen_hrefs.add(src)
                self._add({"kind": "link", "href": src,
                           "name": _name(f"(페이지 안 프레임) {a.get('title') or a.get('name') or ''}")})
        elif t == "img":
            alt = a.get("alt", "")
            if self.open_link is not None and alt:
                self.open_link["name_parts"].append(alt)
            self._record_image(a)
        elif t == "input":
            self._handle_input(a)
        elif t == "button":
            btn_type = (a.get("type") or "submit").lower()
            self.open_button = {
                "kind": "button",
                "name_parts": [a.get("aria-label") or a.get("title") or ""],
                "form": self._current_form(),
                "submit": btn_type == "submit" and self._current_form() is not None,
                "field": a.get("name") or None,
                "value": a.get("value") or None,
                "dom_id": a.get("id", ""),
            }
        elif t == "select":
            self.open_select = {
                "kind": "select",
                "name": a.get("aria-label") or a.get("title") or "",
                "field": a.get("name") or "",
                "form": self._current_form(),
                "options": [],
                "value": None,
                "dom_id": a.get("id", ""),
            }
        elif t == "option" and self.open_select is not None:
            self.open_option = {"value": a.get("value"), "text_parts": [], "selected": "selected" in a}
        elif t == "textarea":
            self.open_textarea = {
                "kind": "textarea",
                "name": a.get("aria-label") or a.get("placeholder") or a.get("title") or a.get("name") or "",
                "field": a.get("name") or "",
                "form": self._current_form(),
                "value_parts": [],
                "dom_id": a.get("id", ""),
            }
        elif t == "label":
            self.open_label = {"for": a.get("for", ""), "parts": []}

    def _record_image(self, a: Dict[str, str]) -> None:
        if self.boiler_depth or len(self.images) >= MAX_CONTENT_IMAGES:
            return
        src = (a.get("src") or a.get("data-src") or "").strip()
        if not src or src.startswith(("data:", "javascript:")):
            return
        # 작은 아이콘·장식 이미지는 제외
        for dim_attr in ("width", "height"):
            raw_dim = (a.get(dim_attr) or "").strip().lower().removesuffix("px")
            if raw_dim.isdigit() and 0 < int(raw_dim) < 120:
                return
        resolved = urljoin(self.base_url, src)
        if _SKIP_IMAGE_RE.search(urlparse(resolved).path):
            return
        if not validate_inu_url(resolved)[0] or resolved in self.seen_images:
            return
        self.seen_images.add(resolved)
        self.images.append(resolved)

    def _handle_input(self, a: Dict[str, str]) -> None:
        typ = (a.get("type") or "").lower()
        form = self._current_form()
        field = a.get("name") or ""
        value = a.get("value") or ""
        if typ == "hidden":
            if form is not None and field:
                self.forms[form]["fields"][field] = value
            return
        if typ == "password":
            self.has_password = True
            self._add({"kind": "password", "name": a.get("placeholder") or "비밀번호", "form": form, "field": field})
            return
        if typ in ("submit", "button", "image", "reset"):
            name = value or a.get("alt") or a.get("title") or a.get("aria-label") or ("검색" if typ == "image" else typ)
            self._add({
                "kind": "button", "name": _clean(name), "form": form,
                "submit": typ in ("submit", "image") and form is not None,
                "field": field or None, "value": value or None,
            }, a.get("id", ""))
            return
        if typ in ("checkbox", "radio"):
            el = {
                "kind": typ, "name": a.get("title") or a.get("aria-label") or value or field,
                "form": form, "field": field, "value": value or "on", "checked": "checked" in a,
            }
            if form is not None and field and el["checked"]:
                self.forms[form]["fields"][field] = el["value"]
            self._add(el, a.get("id", ""))
            return
        if typ in _TEXT_INPUT_TYPES:
            name = a.get("aria-label") or a.get("placeholder") or a.get("title") or field
            if form is not None and field:
                self.forms[form]["fields"].setdefault(field, value)
            self._add({"kind": "input", "name": _clean(name), "form": form, "field": field, "value": value}, a.get("id", ""))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _IGNORE_TAGS:
            if self.ignore_depth:
                self.ignore_depth -= 1
            return
        if self.ignore_depth:
            return
        self._pop_tag(t)
        if t == "tr" and self.tr_depth:
            self.tr_depth -= 1
            self._text("\n", force=True)
            return
        if t == "title":
            self.in_title = False
            return
        if t in _BLOCK_TAGS:
            self._text("\n")

        if t == "form" and self.form_stack:
            self.form_stack.pop()
        elif t == "a" and self.open_link is not None:
            link = self.open_link
            self.open_link = None
            name = _name(" ".join(link.pop("name_parts")))
            href = link["href"]
            ok, _ = validate_inu_url(href)
            if ok and name and href not in self.seen_hrefs:
                self.seen_hrefs.add(href)
                link["name"] = name[:80]
                self._add(link)
        elif t == "button" and self.open_button is not None:
            btn = self.open_button
            self.open_button = None
            name = _name(" ".join(btn.pop("name_parts")))
            dom_id = btn.pop("dom_id", "")
            if name:
                btn["name"] = name[:60]
                self._add(btn, dom_id)
        elif t == "option" and self.open_option is not None and self.open_select is not None:
            opt = self.open_option
            self.open_option = None
            text = _clean("".join(opt["text_parts"]))
            value = opt["value"] if opt["value"] is not None else text
            self.open_select["options"].append({"text": text[:40], "value": value})
            if opt["selected"] or self.open_select["value"] is None:
                self.open_select["value"] = value
        elif t == "select" and self.open_select is not None:
            sel = self.open_select
            self.open_select = None
            dom_id = sel.pop("dom_id", "")
            if sel["form"] is not None and sel["field"]:
                self.forms[sel["form"]]["fields"][sel["field"]] = sel["value"] or ""
            sel["name"] = _clean(sel["name"] or sel["field"])
            sel["options"] = sel["options"][:30]
            self._add(sel, dom_id)
        elif t == "textarea" and self.open_textarea is not None:
            ta = self.open_textarea
            self.open_textarea = None
            dom_id = ta.pop("dom_id", "")
            ta["value"] = "".join(ta.pop("value_parts"))
            if ta["form"] is not None and ta["field"]:
                self.forms[ta["form"]]["fields"][ta["field"]] = ta["value"]
            self._add(ta, dom_id)
        elif t == "label" and self.open_label is not None:
            lab = self.open_label
            self.open_label = None
            if lab["for"]:
                self.labels_by_id[lab["for"]] = _clean("".join(lab["parts"]))

    def handle_data(self, data: str) -> None:
        if self.ignore_depth:
            return
        if self.in_title:
            self.title_parts.append(data)
            return
        if self.open_link is not None:
            self.open_link["name_parts"].append(data)
        if self.open_button is not None:
            self.open_button["name_parts"].append(data)
        if self.open_option is not None:
            self.open_option["text_parts"].append(data)
            return
        if self.open_textarea is not None:
            self.open_textarea["value_parts"].append(data)
            return
        if self.open_label is not None:
            self.open_label["parts"].append(data)
        self._text(_WS.sub(" ", data))  # 소스 줄바꿈은 공백으로 (줄 구분은 블록 태그로)

    def _text(self, data: str, force: bool = False) -> None:
        if data == "\n" and self.tr_depth and not force:
            data = " "  # 표의 한 행은 한 줄로
        self.text_parts.append(data)
        if not self.boiler_depth:
            self.main_text_parts.append(data)
        elif data == "\n":
            self.main_text_parts.append(data)

    def _pop_tag(self, t: str) -> None:
        if t in _VOID_TAGS:
            return
        if not any(tag == t for tag, _, _ in self.tag_stack):
            return
        while self.tag_stack:
            tag, boiler, is_main = self.tag_stack.pop()
            if boiler and self.boiler_depth:
                self.boiler_depth -= 1
            if is_main and self.main_depth:
                self.main_depth -= 1
            if tag == t:
                break

    def result(self) -> Dict[str, Any]:
        # <label for>로 입력 칸 이름 보완
        for dom_id, label in self.labels_by_id.items():
            el = self.element_ids.get(dom_id)
            if el is not None and label and (not el.get("name") or el.get("name") == el.get("field")):
                el["name"] = label[:60]
        main_text = _tidy("".join(self.main_text_parts))
        full_text = _tidy("".join(self.text_parts))
        # 본문 영역을 못 찾았거나 너무 짧으면 전체 텍스트를 쓴다
        text = main_text if len(main_text) >= 40 else full_text
        main_els = [e for e in self.elements if not e.get("nav")]
        nav_els = [e for e in self.elements if e.get("nav")]
        ordered = (main_els + nav_els)[:MAX_ELEMENTS]
        for i, el in enumerate(ordered, start=1):
            el["ref"] = f"e{i}"
        return {
            "title": _clean("".join(self.title_parts)),
            "text": text[:MAX_TEXT_CHARS],
            "elements": ordered,
            "forms": self.forms,
            "images": self.images,
            "has_password": self.has_password,
            "refresh": self.refresh,
        }


def _tidy(raw: str) -> str:
    lines = []
    for line in raw.splitlines():
        line = _clean(line)
        if not line or line == "|" or _NOISE_LINE.match(line):
            continue
        lines.append(line)
    text = "\n".join(lines)
    text = _CAL_NOISE.sub("", text)
    text = re.sub(r"([ \t]*\|[ \t]*)+", " | ", text)
    return "\n".join(ln.strip(" |") for ln in text.splitlines())


LOGIN_URL_MARKERS = ("login.face", "/enpass/login", "login.do", "sso/login", "ssologin")


_CONTACT_RE = re.compile(r"\d{1,3}호관|\(우[:\s]*\d|우\)\s*\d{5}|아카데미로|(?:전화|TEL|Tel|대표)\s*[:：)]?\s*\(?0\d{1,2}", re.I)


def _footer_contact(full_text: str) -> str:
    """페이지 끝 1,500자 안에서 주소·전화가 든 줄을 모은다."""
    tail = full_text[-1500:]
    lines = [ln.strip() for ln in re.split(r"\n+", tail) if ln.strip()]
    hits = [ln for ln in lines if _CONTACT_RE.search(ln)]
    return " / ".join(dict.fromkeys(hits))[:400]


def parse_html(html: str, url: str) -> Dict[str, Any]:
    parser = _SnapshotParser(url)
    try:
        parser.feed(html)
        parser.close()
    except (ValueError, TypeError) as exc:
        logger.debug(f"[SnapshotParser] HTML feed/close skipped: {exc}")
    snap = parser.result()
    snap["url"] = url
    # 메뉴·꼬리말은 본문에서 빼지만, 꼬리말의 주소·전화(기관 위치)는 자주 묻는 정보라 따로 남긴다
    snap["footer"] = _footer_contact("".join(parser.text_parts))
    lower_url = url.lower()
    url_wall = any(m in lower_url for m in LOGIN_URL_MARKERS)
    snap["login_wall"] = url_wall or (
        snap["has_password"] and ("로그인" in snap["title"] or "로그인" in snap["text"][:1500]) and len(snap["text"]) < 1500
    )
    # 주소가 아니라 '비밀번호 칸·짧은 본문'으로만 추정한 판정이다. 머리에 로그인 칸이 있는 공개 페이지도 여기에 걸린다.
    snap["login_wall_guess"] = snap["login_wall"] and not url_wall
    return snap
