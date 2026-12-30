"""
통합 검색 및 INUChat 지식베이스 출처 SDUI 카드 빌더
"""
import html
import re
from typing import Any, Callable, Dict, List, Optional

from app.llm.schemas import ListCard, ListItem

_HIGHLIGHT_TAG_RE = re.compile(r"</?mark\b[^>]*>", re.IGNORECASE)


def _strip_highlight_tags(value: Any) -> str:
    text = str(value or "")
    if "<" in text:
        text = _HIGHLIGHT_TAG_RE.sub("", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def _clean_card_text(value: Any) -> str:
    text = _strip_highlight_tags(value)
    if "&" in text:
        text = html.unescape(text)
    return re.sub(r"[ \t]+", " ", text).strip()


def build_inuchat_citation_card(data: Optional[Any] = None) -> Optional[ListCard]:
    if not data:
        return None
    citations = data.get("citations") or [] if isinstance(data, dict) else []
    if not citations:
        return None

    tag_map = {"LAW": "공식학칙", "ADMIN": "공식FAQ", "STATIC": "학교안내"}
    items = [
        ListItem(
            title=_clean_card_text(cit.get("title")) or "인천대학교 공식 공지/학칙 원문",
            subtitle=_strip_highlight_tags(cit.get("url", "https://www.inu.ac.kr")),
            tag=tag_map.get(str(cit.get("type") or "").upper(), "공지출처"),
            link=cit.get("url", "https://www.inu.ac.kr"),
        )
        for cit in citations[:4]
        if isinstance(cit, dict)
    ]
    return ListCard(
        title="📜 INUChat 공식 출처 (학칙·공지·FAQ)",
        items=items,
        footer_text="인천대학교 공식 학칙·공지·FAQ 지식베이스 원문 기준",
    )


def _extract_directory_items(sec: Dict[str, Any], add_fn: Callable[[ListItem], None]) -> None:
    for d in (sec.get("items") or [])[:2]:
        name = d.get("name") or "교직원/학과"
        aff = d.get("detailAffiliation") or d.get("affiliation") or ""
        phone = d.get("phoneNumber") or ""
        pos = d.get("position") or d.get("duties") or ""
        sub = f"📞 {phone}  {pos}".strip() if phone else pos
        add_fn(ListItem(title=f"{name} ({aff})" if aff else name, subtitle=sub or None, tag="연락처"))


def _extract_notice_items(sec: Dict[str, Any], add_fn: Callable[[ListItem], None]) -> None:
    for n in (sec.get("items") or [])[:2]:
        title = n.get("title") or "공지사항"
        date_val = n.get("createDate") or ""
        writer = n.get("writer") or n.get("category") or "공지"
        notice_id = n.get("id")
        notice_url = f"/home/notice/{notice_id}" if notice_id else (n.get("url") or "")
        add_fn(ListItem(title=str(title), subtitle=f"{writer} · {date_val}" if date_val else writer, tag="학교공지", link=notice_url))


def _extract_dept_notice_items(sec: Dict[str, Any], add_fn: Callable[[ListItem], None]) -> None:
    for dn in (sec.get("items") or [])[:2]:
        title = dn.get("title") or "학과공지"
        dept = dn.get("department") or "학과"
        date_val = dn.get("createDate") or ""
        add_fn(ListItem(title=str(title), subtitle=f"{dept} · {date_val}" if date_val else dept, tag="학과공지", link=dn.get("url")))


def _extract_schedule_items(sec: Dict[str, Any], add_fn: Callable[[ListItem], None]) -> None:
    for s in (sec.get("items") or [])[:2]:
        content = s.get("content") or "학사일정"
        start = s.get("startDate") or ""
        end = s.get("endDate") or ""
        date_str = f"{start} ~ {end}" if start and end else (start or end)
        add_fn(ListItem(
            title=str(content),
            subtitle=f"📅 {date_str}" if date_str else None,
            tag="학사일정",
            link=f"/home/calendar?date={start}" if start else "/home/calendar",
        ))


def _extract_course_items(sec: Dict[str, Any], add_fn: Callable[[ListItem], None]) -> None:
    for c in (sec.get("items") or [])[:2]:
        c_name = c.get("courseName") or "강의"
        prof = c.get("professor") or ""
        room = c.get("timeRoom") or ""
        credit = c.get("credit")
        sub = f"{prof} 교수 · {room} ({credit}학점)" if prof else room
        add_fn(ListItem(title=str(c_name), subtitle=sub.strip() if sub else None, tag="개설강의"))


def _extract_club_items(sec: Dict[str, Any], add_fn: Callable[[ListItem], None]) -> None:
    for cl in (sec.get("items") or [])[:2]:
        club_sub = " · ".join(p for p in (cl.get("category") or "", cl.get("room") or "") if p) or None
        add_fn(ListItem(title=str(cl.get("name") or "동아리"), subtitle=club_sub, tag="동아리"))


def _extract_post_items(sec: Dict[str, Any], add_fn: Callable[[ListItem], None]) -> None:
    for p in (sec.get("items") or [])[:2]:
        add_fn(ListItem(
            title=str(p.get("title") or "게시글"),
            subtitle=f"👍 {p.get('likeCount', 0)}  💬 {p.get('commentCount', 0)}",
            tag=str(p.get("board") or "커뮤니티"),
        ))


_SEARCH_SECTION_BUILDERS = (
    ("directory", _extract_directory_items),
    ("notices", _extract_notice_items),
    ("departmentNotices", _extract_dept_notice_items),
    ("schedules", _extract_schedule_items),
    ("courses", _extract_course_items),
    ("clubs", _extract_club_items),
    ("posts", _extract_post_items),
)


def build_unified_search_card(data: Optional[Any] = None, query: Optional[str] = None) -> Optional[ListCard]:
    if not data or not isinstance(data, dict) or "error" in data:
        return None

    data_root = (
        data.get("rawData")
        if isinstance(data.get("rawData"), dict)
        else (data.get("uiComponent", {}).get("data") if isinstance(data.get("uiComponent"), dict) else data)
    )
    if isinstance(data_root, dict) and isinstance(data_root.get("items"), list) and data_root["items"]:
        first_item = data_root["items"][0]
        if isinstance(first_item, dict) and any(k in first_item for k in ("notices", "schedules", "directory", "departmentNotices")):
            data_root = first_item

    if not isinstance(data_root, dict):
        data_root = data

    q = data_root.get("query") or data_root.get("q") or query or ""
    raw_total = data_root.get("totalCount", 0)
    try:
        total_count = int(raw_total) if raw_total is not None else 0
    except (TypeError, ValueError):
        total_count = 0
    items: List[ListItem] = []
    seen_search_items = set()

    def _append_unique(item: ListItem) -> None:
        item.title = _clean_card_text(item.title)
        if item.subtitle is not None:
            item.subtitle = _clean_card_text(item.subtitle) or None
        key = (item.title.strip(), (item.subtitle or "").strip())
        if key not in seen_search_items:
            seen_search_items.add(key)
            items.append(item)

    for sec_key, builder in _SEARCH_SECTION_BUILDERS:
        sec = data_root.get(sec_key)
        if isinstance(sec, dict) and sec.get("items"):
            builder(sec, _append_unique)

    if not items:
        return None

    clean_q = _clean_card_text(q)
    title_text = f"🔍 '{clean_q}' 통합 검색 결과" if clean_q else "🔍 인천대 통합 검색 결과"
    if total_count > 0:
        title_text += f" (총 {total_count}건)"
    return ListCard(
        title=title_text,
        items=items[:6],
        footer_text="인천대학교 포털 고도화 통합 검색(Elasticsearch) 결과입니다.",
    )
