"""
Server-Side Public Campus Web Fetch Tool
Fetches public *.inu.ac.kr web pages, strips noise HTML tags, extracts readable text
and INU-internal links, and detects SSO/login walls to hand off to client browse.
"""
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse
import ipaddress
import re

import httpx

from app.core.logging import logger
from app.tools.base import BaseTool

MAX_FETCH_BYTES = 1_000_000
MAX_CONTENT_CHARS = 3500
MAX_LINKS = 25
MAX_REDIRECTS = 5

_LOGIN_URL_MARKERS = ("login.face", "/enpass/login", "login.do", "sso/login")
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})


async def fetch_inu_url_bounded(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    method: str = "GET",
    data: Optional[Dict[str, str]] = None,
    max_bytes: int = MAX_FETCH_BYTES,
) -> Tuple[int, str, Dict[str, str], Optional[str], bytes]:
    """
    SSRF 방어용 HTTP 요청 헬퍼:
    - follow_redirects=False 로 리다이렉트마다 validate_inu_url() 사전 검증
    - stream() 으로 max_bytes 초과 시 즉시 중단
    """
    current_url = url
    current_method = method.upper()
    current_data = data

    for _ in range(MAX_REDIRECTS + 1):
        ok, err = validate_inu_url(current_url)
        if not ok:
            raise ValueError(err)

        stream_fn = getattr(client, "stream", None)
        is_mock_client = type(client).__module__.startswith("unittest.mock")
        if callable(stream_fn) and not is_mock_client:
            req_kwargs: Dict[str, Any] = {"headers": headers} if headers else {}
            if current_data is not None and current_method == "POST":
                req_kwargs["data"] = current_data
            async with client.stream(current_method, current_url, **req_kwargs) as resp:
                status_code = resp.status_code
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                final_url = str(resp.url)
                encoding = resp.encoding

                if status_code in _REDIRECT_STATUS_CODES and resp.headers.get("location"):
                    next_url = urljoin(final_url, resp.headers["location"].strip())
                    ok_next, err_next = validate_inu_url(next_url)
                    if not ok_next:
                        raise ValueError(f"리다이렉트 대상 도메인이 허용 범위를 벗어났습니다: {err_next}")
                    current_url = next_url
                    if status_code in (301, 302, 303):
                        current_method = "GET"
                        current_data = None
                    continue

                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    remaining = max_bytes - len(buf)
                    if remaining <= 0:
                        break
                    buf.extend(chunk[:remaining])
                    if len(buf) >= max_bytes:
                        break
                return status_code, final_url, resp_headers, encoding, bytes(buf)
        else:
            resp = await (
                client.post(current_url, data=current_data, headers=headers)
                if current_method == "POST"
                else client.get(current_url, headers=headers)
            )
            status_code = resp.status_code
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            final_url = str(resp.url)
            encoding = resp.encoding
            if status_code in _REDIRECT_STATUS_CODES and resp.headers.get("location"):
                next_url = urljoin(final_url, resp.headers["location"].strip())
                ok_next, err_next = validate_inu_url(next_url)
                if not ok_next:
                    raise ValueError(f"리다이렉트 대상 도메인이 허용 범위를 벗어났습니다: {err_next}")
                current_url = next_url
                if status_code in (301, 302, 303):
                    current_method = "GET"
                    current_data = None
                continue
            return status_code, final_url, resp_headers, encoding, bytes(resp.content[:max_bytes])

    raise ValueError(f"리다이렉트 횟수({MAX_REDIRECTS})를 초과했습니다.")


def validate_inu_url(url: str) -> Tuple[bool, str]:
    """
    Validate that a URL uses http/https and targets an official inu.ac.kr host.
    Rejects non-HTTP schemes, userinfo (@), localhost, bare IP addresses, and external hosts.
    """
    if not url or not isinstance(url, str):
        return False, "유효한 URL이 아닙니다."

    raw = url.strip()
    try:
        parsed = urlparse(raw)
    except Exception:
        return False, "URL 파싱에 실패했습니다."

    if parsed.scheme.lower() not in ("http", "https"):
        return False, "http 또는 https URL만 허용됩니다."

    if parsed.username or parsed.password or "@" in parsed.netloc:
        return False, "사용자 인증 정보가 포함된 URL은 허용되지 않습니다."

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname or hostname == "localhost":
        return False, "허용되지 않는 호스트입니다."

    try:
        ipaddress.ip_address(hostname)
        return False, "IP 주소 직접 접근은 허용되지 않습니다."
    except ValueError:
        pass

    if hostname in _BLOCKED_CAMPUS_HOSTS or any(hostname.endswith(f".{h}") for h in _BLOCKED_CAMPUS_HOSTS):
        if hostname == "cyber.inu.ac.kr" or hostname.endswith(".cyber.inu.ac.kr"):
            return (
                False,
                "구 이러닝 사이트(cyber.inu.ac.kr)는 종료되었습니다. "
                "현재 이러닝은 https://lms.inu.ac.kr 을 이용하세요.",
            )
        return (
            False,
            "수강신청 사이트(sugang.inu.ac.kr)는 챗불이 에이전트가 접근·안내·대행 등 일체의 도움을 제공하지 않습니다. "
            "개설 강의·강의계획서·시간표 조회는 포털 통합정보시스템(https://erp.inu.ac.kr:8443/nx/#menu=M002483)을 이용해 주세요.",
        )

    if hostname == "inu.ac.kr" or hostname.endswith(".inu.ac.kr"):
        return True, ""

    # 학내 식당·편의점을 운영하는 인천대 생협 공식 사이트
    if hostname in _EXTRA_CAMPUS_HOSTS:
        return True, ""

    return False, f"인천대학교 공식 도메인(*.inu.ac.kr, 생협 inucoop.com, inugbcenter.org)만 탐색할 수 있습니다: {hostname}"


_BLOCKED_CAMPUS_HOSTS = frozenset({
    "sugang.inu.ac.kr",
    "cyber.inu.ac.kr",
})

_EXTRA_CAMPUS_HOSTS = frozenset({
    "inucoop.com",
    "www.inucoop.com",
    "inugbcenter.org",
    "www.inugbcenter.org",
})


class _CampusHtmlParser(HTMLParser):
    """Lightweight stdlib HTML parser extracting title, readable text, and links."""

    _IGNORE_TAGS = {"script", "style", "noscript", "svg"}
    _BLOCK_TAGS = {
        "p", "div", "br", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6",
        "section", "article", "header", "footer", "nav", "blockquote",
    }

    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self._ignore_depth = 0
        self._in_title = False
        self._in_a = False
        self._current_href: Optional[str] = None
        self._current_a_text: List[str] = []
        self.title_parts: List[str] = []
        self.text_parts: List[str] = []
        self.links: List[Dict[str, str]] = []
        self._seen_urls: set[str] = set()
        self.has_password_input = False

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in self._IGNORE_TAGS:
            self._ignore_depth += 1
            return
        if self._ignore_depth > 0:
            return

        if t == "title":
            self._in_title = True
        elif t in self._BLOCK_TAGS:
            self.text_parts.append("\n")
        elif t == "input":
            attr_dict = {k.lower(): (v or "") for k, v in attrs}
            if attr_dict.get("type", "").lower() == "password":
                self.has_password_input = True
        elif t == "a":
            attr_dict = {k.lower(): (v or "") for k, v in attrs}
            href = attr_dict.get("href", "").strip()
            if href and not href.startswith(("#", "javascript:", "mailto:", "tel:")):
                self._in_a = True
                self._current_href = urljoin(self.base_url, href)
                self._current_a_text = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._IGNORE_TAGS:
            if self._ignore_depth > 0:
                self._ignore_depth -= 1
            return
        if self._ignore_depth > 0:
            return

        if t == "title":
            self._in_title = False
        elif t in self._BLOCK_TAGS:
            self.text_parts.append("\n")
        elif t == "a" and self._in_a:
            href = self._current_href or ""
            link_text = re.sub(r"\s+", " ", "".join(self._current_a_text)).strip()
            if href and href not in self._seen_urls and len(self.links) < MAX_LINKS:
                ok, _ = validate_inu_url(href)
                if ok:
                    self._seen_urls.add(href)
                    self.links.append({
                        "text": link_text[:80] if link_text else href,
                        "url": href,
                    })
            self._in_a = False
            self._current_href = None
            self._current_a_text = []

    def handle_data(self, data: str) -> None:
        if self._ignore_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._in_a:
            self._current_a_text.append(data)
        self.text_parts.append(data)

    def get_result(self) -> Tuple[str, str, List[Dict[str, str]], bool]:
        title = re.sub(r"\s+", " ", "".join(self.title_parts)).strip()
        raw_text = "".join(self.text_parts)
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw_text.splitlines()]
        clean_text = "\n".join(line for line in lines if line)
        if len(clean_text) > MAX_CONTENT_CHARS:
            clean_text = clean_text[:MAX_CONTENT_CHARS] + "\n...(이하 생략)"
        return title, clean_text, self.links, self.has_password_input


def _is_login_wall(final_url: str, title: str, content: str, has_password_input: bool) -> bool:
    url_lower = final_url.lower()
    if any(marker in url_lower for marker in _LOGIN_URL_MARKERS):
        return True
    if has_password_input and ("통합로그인" in title or "통합로그인" in content or "로그인" in title) and len(content) < 600:
        return True
    return False


class CampusWebFetchTool(BaseTool):
    name: str = "campus_web_fetch"
    description: str = (
        "인천대학교 공식 공개 웹페이지(*.inu.ac.kr)의 본문 텍스트와 내부 링크 목록을 가져옵니다. "
        "로그인이 필요한 페이지로 리다이렉트되면 campus_client_browse 사용을 안내합니다."
    )
    category: str = "CAMPUS_BROWSE"

    def get_schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "url": {
                            "type": "string",
                            "description": "조회할 인천대학교 공식 웹페이지 URL (예: https://www.inu.ac.kr/...)",
                        },
                        "goal": {
                            "type": "string",
                            "description": "해당 페이지에서 찾으려는 정보의 목적",
                        },
                    },
                    "required": ["url"],
                },
            },
        }

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Dict[str, Any]:
        url = str(arguments.get("url") or "").strip()
        goal = str(arguments.get("goal") or "").strip()

        ok, err_msg = validate_inu_url(url)
        if not ok:
            return {"error": err_msg, "url": url}

        headers = {
            "User-Agent": "INU-Agent-Core/1.0 (+https://inuappcenter.kr)",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
        }

        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                status_code, final_url, _resp_headers, encoding_hint, raw_bytes = await fetch_inu_url_bounded(
                    client, url, headers=headers
                )
        except ValueError as e:
            return {"error": str(e), "url": url}
        except Exception as e:
            logger.warning(f"[campus_web_fetch] HTTP request failed for {url}: {e}")
            return {"error": f"웹페이지 요청 중 오류가 발생했습니다: {type(e).__name__}", "url": url}

        ok_final, err_final = validate_inu_url(final_url)
        if not ok_final:
            return {
                "error": f"리다이렉트 대상 도메인이 허용 범위를 벗어났습니다: {err_final}",
                "url": final_url,
            }

        if status_code in (401, 403):
            return {
                "url": final_url,
                "auth_required": True,
                "recommended_tool": "campus_client_browse",
                "message": (
                    "로그인이 필요한 인천대학교 페이지입니다. "
                    "단말기 백그라운드 탐색(campus_client_browse)을 사용하거나 공식 사이트에서 직접 확인하세요."
                ),
            }

        if status_code >= 400:
            return {
                "error": f"페이지 응답 오류 (HTTP {status_code})",
                "url": final_url,
            }

        encoding = encoding_hint or "utf-8"
        try:
            html_text = raw_bytes.decode(encoding, errors="replace")
        except LookupError:
            html_text = raw_bytes.decode("utf-8", errors="replace")

        parser = _CampusHtmlParser(final_url)
        try:
            parser.feed(html_text)
            parser.close()
        except Exception as e:
            logger.warning(f"[campus_web_fetch] HTML parse warning for {final_url}: {e}")

        title, clean_text, links, has_pw = parser.get_result()

        if _is_login_wall(final_url, title, clean_text, has_pw):
            return {
                "url": final_url,
                "title": title,
                "auth_required": True,
                "recommended_tool": "campus_client_browse",
                "message": (
                    "로그인이 필요한 인천대학교 페이지입니다. "
                    "단말기 백그라운드 탐색(campus_client_browse)을 사용하거나 공식 사이트에서 직접 확인하세요."
                ),
            }

        return {
            "url": final_url,
            "goal": goal,
            "title": title,
            "content": clean_text,
            "links": links,
            "auth_required": False,
        }
