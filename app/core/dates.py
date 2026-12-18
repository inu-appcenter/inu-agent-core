"""
페이지·공지 글에 나오는 날짜에 요일과 오늘 기준 거리를 붙인다.

모델은 요일 계산과 "이미 지났는지" 판단을 자주 틀린다. 그래서 모델이 보는 글자 자체에
`2026.12.09(수·3일 후)`, `~12/3(목·지남)`처럼 정답을 써 넣는다. 원문에 요일이 이미 있으면
맞는 요일로 바꿔 쓴다(원문 오타도 바로잡힌다).
"""
import re
from datetime import date, datetime, timedelta, timezone
from typing import Optional

KST = timezone(timedelta(hours=9))
WEEKDAYS = "월화수목금토일"

_WD = r"(?:\s*\(\s*([월화수목금토일])(?:요일)?\s*\))?"
# 2026.12.09 / 2026-12-09 / 2026. 12. 9. / 2026년 12월 9일 (+ 선택 요일)
_FULL_RE = re.compile(
    r"(?<!\d)(20\d\d)\s*(?:[.\-/]|년)\s*(\d{1,2})\s*(?:[.\-/]|월)\s*(\d{1,2})(?!\d)(?:\s*(?:일|\.))?" + _WD
)
# 12월 9일 (+ 선택 요일)
_KOR_RE = re.compile(r"(?<![\d.])(\d{1,2})월\s*(\d{1,2})일" + _WD)
# 연도 없는 12/9, 12.11 — 분수나 버전 번호와 헷갈리지 않게, 요일이 붙었거나 '~' 뒤·'까지' 앞일 때만
_SHORT_WD_RE = re.compile(r"(?<![\d./])(\d{1,2})\s*[./]\s*(\d{1,2})\.?\s*\(\s*([월화수목금토일])(?:요일)?\s*\)")
_SHORT_TILDE_RE = re.compile(r"(?:(?<=~)|(?<=~\s))(\d{1,2})[./](\d{1,2})(?![\d./(]|\s*\()")
_SHORT_UNTIL_RE = re.compile(r"(?<![\d./~])(\d{1,2})[./](\d{1,2})(?=\s*(?:\d{1,2}:\d{2}\s*)?까지)")


def today_kst() -> date:
    return datetime.now(KST).date()


def _label(d: date, today: date) -> str:
    diff = (d - today).days
    if diff == 0:
        rel = "오늘"
    elif diff > 0:
        rel = f"{diff}일 후"
    else:
        rel = "지남"
    return f"{WEEKDAYS[d.weekday()]}·{rel}"


def _safe_date(y: int, m: int, d: int) -> Optional[date]:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _guess_year(m: int, d: int, today: date, weekday: Optional[str] = None) -> Optional[date]:
    """연도 없는 날짜는 오늘에서 가장 가까운 해로 본다(12월에 본 '1/5'는 다음 해).
    원문에 요일이 있고 가장 가까운 해가 두 달 넘게 떨어져 있으면, 그 요일과 맞는 해를 고른다.
    가까운 날짜인데 요일만 다르면 원문 요일이 틀린 것으로 본다(게시글 요일 오타가 흔하다)."""
    cands = [c for c in (_safe_date(y, m, d) for y in (today.year - 1, today.year, today.year + 1)) if c]
    dist = lambda c: abs((c - today).days)  # noqa: E731
    nearest = min(cands, key=dist, default=None)
    if weekday and nearest and dist(nearest) > 60:
        matching = [c for c in cands if WEEKDAYS[c.weekday()] == weekday and dist(c) <= 300]
        if matching:
            return min(matching, key=dist)
    return nearest


def _anchor(today: date, posted: Optional[date]) -> date:
    """연도 없는 날짜를 해석할 기준일. 게시글 안의 날짜는 보통 작성일부터 몇 주~몇 달 뒤 일을 말하므로
    작성일 45일 뒤를 기준으로 가장 가까운 해를 고른다(5월 글의 '5월 21일'을 내년으로 읽지 않게)."""
    return posted + timedelta(days=45) if posted else today


def annotate_dates(text: str, today: Optional[date] = None, posted: Optional[date] = None) -> str:
    if not text:
        return text
    today = today or today_kst()

    def full(m: re.Match) -> str:
        d = _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if d is None:
            return m.group(0)
        core = m.group(0)
        if m.group(4):  # 원문 요일 괄호를 떼고 다시 붙인다
            core = core[: m.start(4) - m.start(0)].rstrip(" (")
        return f"{core}({_label(d, today)})"

    def short(m: re.Match, has_wd: bool) -> str:
        mo, da = int(m.group(1)), int(m.group(2))
        if not (1 <= mo <= 12 and 1 <= da <= 31):
            return m.group(0)
        wd = m.group(3) if has_wd and m.lastindex and m.lastindex >= 3 else None
        d = _guess_year(mo, da, _anchor(today, posted), wd)
        if d is None:
            return m.group(0)
        core = m.group(0)
        if wd:
            core = core[: m.start(3) - m.start(0)].rstrip(" (")
        return f"{core}({_label(d, today)})"

    # 이미 붙인 표시는 다시 건드리지 않도록, 바꾼 구간은 자리표시로 잠시 빼 둔다
    stash: list = []

    def keep(s: str) -> str:
        stash.append(s)
        return f"\x00{len(stash) - 1}\x00"

    text = re.sub(r"(?:https?://|/bbs/|/[a-z]+/\d+/)\S+", lambda m: keep(m.group(0)), text)  # 주소 안 숫자는 건드리지 않는다
    text = _FULL_RE.sub(lambda m: keep(full(m)), text)
    text = _KOR_RE.sub(lambda m: keep(short(m, True)), text)
    text = _SHORT_WD_RE.sub(lambda m: keep(short(m, True)), text)
    text = _SHORT_TILDE_RE.sub(lambda m: keep(short(m, False)), text)
    text = _SHORT_UNTIL_RE.sub(lambda m: keep(short(m, False)), text)
    return re.sub(r"\x00(\d+)\x00", lambda m: stash[int(m.group(1))], text)


def latest_deadline(text: str, today: Optional[date] = None, posted: Optional[date] = None) -> Optional[date]:
    """제목의 '~12/9', '~12.11(금)', '(~2026.12.10)' 같은 마감 표기에서 날짜를 꺼낸다."""
    today = today or today_kst()
    m = re.search(r"~\s*(?:(20\d\d)\s*[.\-/년]\s*)?(\d{1,2})\s*[./월]\s*(\d{1,2})", text or "")
    if not m:
        return None
    mo, da = int(m.group(2)), int(m.group(3))
    if m.group(1):
        return _safe_date(int(m.group(1)), mo, da)
    if not (1 <= mo <= 12 and 1 <= da <= 31):
        return None
    return _guess_year(mo, da, _anchor(today, posted))
