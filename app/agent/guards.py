"""
에이전트 스트리밍 출력 가드, 누수 도구 호출 복구, 날짜/넓은 질문 보정 유틸리티
"""
import json
import re
from typing import Any, Dict, List

from app.agent.dates import today_kst
from app.agent.state import AgentTask

BROAD_KEEP = 1
_BROAD_TOPICS = (
    "장학금", "장학", "근로", "근로장학", "국가근로",
    "공지", "공지사항", "행사", "프로그램", "모집", "교외장학금", "교내장학금",
)
_BROAD_FILLER_RE = re.compile(r"[\s?!.~]|알려\s*줘|알려\s*주세요|뭐\s*있어|뭐\s*있나요|있어|있나요|정보|좀|요$")
_SAID_WEEKDAY_RE = re.compile(r"오늘\s*(?:은|이|이 |는)?\s*([월화수목금토일])요일")

_QUESTION_WORDS = {
    "언제", "어떻게", "어디", "어디서", "뭐야", "뭐", "무엇", "몇시", "얼마",
    "있어", "없어", "알려줘", "알려", "해줘", "그럼", "그거", "누가", "누구", "지원할수있", "할수있", "있나",
}
_ENDINGS = (
    "하는건", "하는거", "하는", "해야", "인데", "는건", "는거",
    "은", "는", "이", "가", "을", "를", "에", "도", "야", "어", "아", "해", "줘", "요", "까", "지", "냐", "니",
)

# Gemma 등의 채팅 템플릿 토큰(<|"|>, <|tool_call>, <|end|> …)이 글자로 새어 나온 것
_SPECIAL_TOKEN_RE = re.compile(r"<\|[^<>|\n]{0,24}\|?>|<\|>")
_LEAKED_CALL_START_RE = re.compile(r"call:[A-Za-z_]")
_LEAKED_CALL_RE = re.compile(r"call:([A-Za-z_]\w*)\s*\{(.*?)\}(?=\s*(?:call:|$))", re.S)
_CALL_PREFIXES = ("call:", "call", "cal", "ca", "c")
_BARE_VALUE_RE = re.compile(r'(?<=")\s*:(\s*)(?!["\[{]|-?\d+(?:\.\d+)?\s*[,}\]]|(?:true|false|null)\s*[,}\]])([^,}\]"]+)')
_BARE_KEY_RE = re.compile(r"(^|[{,\[]\s*)([A-Za-z_]\w*)\s*:")

# 확인 없이 '없다'고 하는 답 (도구를 안 부른 턴에서만 본다)
_UNCHECKED_NO_RE = re.compile(
    r"찾지 못했|찾을 수 없|확인되지 않|확인되는 .{0,10}없|공지(사항)?(는|가|이)? 없|올라오지 않았|확인하지 못했"
    r"|생략되어|(명시|요약|안내|기재)되어 있지 않|나와 있지 않|적혀 있지 않|요약본|첨부(파일|된|한)?.{0,15}확인"
)

_MENU_SPLIT_RE = re.compile(r"\s*(?:>|›|＞|→)\s*")
_MENU_TAIL_STOP_RE = re.compile(r"\*\*|`| 메뉴|에서|으로|로 |을 |를 |,|\.|$")

_ABSENCE_RE = re.compile(r"없습니다|없어요|없는 것으로|운영되지 않|운영하지 않|존재하지 않|확인하지 못했|찾지 못했|확인되지 않")
_ABSENCE_NOTE = (
    "방금 쓴 답은 '없다'거나 확인하지 못했다고 단정하지만 이번 질문에서 추가 자료나 안내 페이지를 열어 보지 않았습니다. "
    "아직 확인하지 않은 search_campus_web, search_notices, search_knowledge 또는 관련 페이지의 browser_open으로 "
    "한 번 더 확인한 뒤 답하세요. 확인해도 없으면 그때 없다고 하세요."
)

_TIMING_RE = re.compile(r"언제|기간|마감|며칠|까지 ?신청|신청 ?해야|신청하")
_EVIDENCE_ID_RE = re.compile(r"[ \t]*\[K\d+(?:\s*,\s*K\d+)*\]")


def _weekday_premise_note(task: AgentTask, *, today_fn=today_kst) -> str:
    """학생이 '오늘 일요일'처럼 실제와 다른 요일을 말하면 바로잡으라는 안내(S04)."""
    last = next((str(m.get("content") or "") for m in reversed(task.messages) if m.get("role") == "user"), "")
    m = _SAID_WEEKDAY_RE.search(last)
    if not m:
        return ""
    today = today_fn()
    actual = "월화수목금토일"[today.weekday()]
    if m.group(1) == actual:
        return ""
    return (
        f"[날짜 주의] 학생은 오늘을 {m.group(1)}요일이라고 했지만 실제 오늘은 {today.isoformat()}({actual})입니다. "
        f"답 첫 문장에서 이를 바로잡고, 메뉴·운영 여부 등은 실제 오늘({actual}요일) 기준으로 답하세요."
    )


def _broad_question_note(task: AgentTask) -> str:
    """'장학금 알려줘'처럼 조건 없이 주제만 던진 첫 질문이면 목록을 다 늘어놓지 말고 되물으라는 안내(S19)."""
    user_turns = sum(1 for m in task.messages if m.get("role") == "user")
    if user_turns != 1:
        return ""
    last = next((str(m.get("content") or "") for m in reversed(task.messages) if m.get("role") == "user"), "")
    core = _BROAD_FILLER_RE.sub("", last)
    if core not in _BROAD_TOPICS:
        return ""
    return (
        "[넓은 질문] 학생이 조건 없이 주제만 물었습니다. search_notices로 확인은 하되, 답은 짧게: 누구나 해당되는 "
        "핵심 한 건(이름·마감)만 한두 줄로 말하고, 나머지는 '지금 모집 중인 것이 N건 있다'고 개수만 알린 뒤 "
        "어떤 종류(교내/교외/국가/근로)와 학생 상황(학년·소득구간 등)을 되물으세요. 항목별 목록·시급·연락처는 쓰지 마세요."
    )


def _brief_for_broad_question(raw: str) -> str:
    """넓은 첫 질문이면 공지 검색 결과를 맨 앞 글과 나머지 개수로 줄인다."""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return raw
    results = data.get("results")
    if not isinstance(results, list) or len(results) <= BROAD_KEEP:
        return raw
    data["results"] = results[:BROAD_KEEP]
    data.pop("closed_titles", None)
    data.pop("more", None)
    data["other_open_count"] = len(results) - BROAD_KEEP
    data["broad_note"] = (
        f"질문이 넓어 맨 앞 글만 보여 준다. 그 밖에 지금 모집 중인 글이 {len(results) - BROAD_KEEP}건 더 있다. "
        "이 글을 한두 줄로 알리고, 나머지는 개수만 말한 뒤 원하는 종류와 학생 상황을 되물어라."
    )
    return json.dumps(data, ensure_ascii=False)


def _with_today_weekday(schema: Dict[str, Any], *, today_fn=today_kst) -> Dict[str, Any]:
    """'요일, 월요일=1부터 일요일=7' 같은 정수 요일 인자에 오늘 번호를 적어 준다."""
    props = ((schema.get("function") or {}).get("parameters") or {}).get("properties") or {}
    day = props.get("day")
    if not isinstance(day, dict) or day.get("type") != "integer" or "요일" not in str(day.get("description", "")):
        return schema
    today = today_fn()
    note = (
        f" 날짜가 아니라 요일 번호입니다. 오늘은 {today.month}월 {today.day}일 "
        f"{'월화수목금토일'[today.weekday()]}요일 = {today.weekday() + 1}."
    )
    out = json.loads(json.dumps(schema))
    out["function"]["parameters"]["properties"]["day"]["description"] = str(day.get("description", "")) + note
    return out


def _fix_said_weekday_arg(task: AgentTask, args: Dict[str, Any], *, today_fn=today_kst) -> Dict[str, Any]:
    """학생이 잘못 말한 요일 번호로 모델이 호출하면 실제 오늘 요일 번호로 바꾼다(S04)."""
    if not isinstance(args, dict) or not isinstance(args.get("day"), int) or not _weekday_premise_note(task, today_fn=today_fn):
        return args
    last = next((str(m.get("content") or "") for m in reversed(task.messages) if m.get("role") == "user"), "")
    m = _SAID_WEEKDAY_RE.search(last)
    said = "월화수목금토일".index(m.group(1)) + 1 if m else None
    if args["day"] != said:
        return args
    return {**args, "day": today_fn().weekday() + 1}


def _content_words(text: str) -> List[str]:
    words: List[str] = []
    for w in re.findall(r"[가-힣A-Za-z0-9]{2,}", text):
        if w in _QUESTION_WORDS:
            continue
        for end in _ENDINGS:
            if w.endswith(end) and len(w) - len(end) >= 2:
                w = w[: -len(end)]
                break
        if len(w) >= 2 and w not in _QUESTION_WORDS and w not in words:
            words.append(w)
    return words


class _TokenSanitizer:
    """스트리밍 조각에서 특수 토큰을 걸러 내고, 모델이 도구 호출을 글자로 쓰기 시작하면(call:이름{...}) 그 뒤를 숨긴다."""

    def __init__(self) -> None:
        self._held = ""
        self.muted = False

    def feed(self, chunk: str) -> str:
        if self.muted:
            return ""
        text = _SPECIAL_TOKEN_RE.sub("", self._held + chunk)
        self._held = ""
        m = _LEAKED_CALL_START_RE.search(text)
        if m:
            self.muted = True
            return text[: m.start()]
        start = text.rfind("<|")
        if start != -1 and ">" not in text[start:] and len(text) - start <= 26:
            self._held, text = text[start:], text[:start]
        elif text.endswith("<"):
            self._held, text = "<", text[:-1]
        else:
            for pre in _CALL_PREFIXES:
                if text.endswith(pre):
                    self._held, text = pre, text[: -len(pre)]
                    break
        return text

    def flush(self) -> str:
        held, self._held = self._held, ""
        if self.muted:
            return ""
        return held if held == "<" or held in _CALL_PREFIXES else held.replace("<|", "")


def _norm_menu(text: str) -> str:
    return re.sub(r"[\s*`'\"‘’“”]", "", text or "")


def _check_menu_line(line: str, evidence: str) -> str:
    """'포털 > 학사정보 > 시간표 조회'처럼 메뉴 경로가 든 줄에서 이번 턴 도구 결과에 없는 경로를 '관련 메뉴'로 바꾼다."""
    if line.count(">") + line.count("›") + line.count("＞") + line.count("→") < 2 or "|" in line or "<" in line:
        return line
    parts = _MENU_SPLIT_RE.split(line)
    if len(parts) < 3 or not parts[0].strip() or any(not p.strip() or len(p.strip()) > 40 for p in parts[1:-1]):
        return line
    last = parts[-1]
    lead_marks = re.match(r"^[*`\s]*", last).group(0)
    m = _MENU_TAIL_STOP_RE.search(last, len(lead_marks))
    head, rest = last[: m.start()], last[m.start():]
    pieces = [p for p in parts[1:-1]] + ([head] if head.strip(" *`") else [])
    if not all(re.search(r"[가-힣A-Za-z]", p) for p in parts[1:-1]):
        return line
    if all(_norm_menu(p) and _norm_menu(p) in evidence for p in pieces):
        return line
    first = parts[0]
    masked = re.sub(r"\[[^\]]*\]\([^)]*\)|https?://\S+", lambda x: "x" * len(x.group(0)), first)
    cut = max(masked.rfind(" "), masked.rfind(","), masked.rfind(":"))
    lead = first[: cut + 1]
    rest = re.sub(r"^(?:\*\*|`)*(?:\s*메뉴)?", "", rest)
    return f"{lead}관련 메뉴{rest}"


class _MenuPathGuard:
    """스트리밍 답변을 줄 단위로 붙잡아 _check_menu_line으로 거른다."""

    def __init__(self, evidence: str) -> None:
        self._evidence = _norm_menu(evidence)
        self._line = ""

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._line += chunk
        if "\n" not in self._line:
            return ""
        done, self._line = self._line.rsplit("\n", 1)
        return "\n".join(_check_menu_line(l, self._evidence) for l in done.split("\n")) + "\n"

    def flush(self) -> str:
        line, self._line = self._line, ""
        return _check_menu_line(line, self._evidence) if line else ""


def _parse_leaked_calls(content: str, valid_names: set) -> tuple:
    """Gemma 템플릿 형식 'call:name{...}'이 글자로 나온 경우 실제 도구 호출로 바꾼다."""
    text = content.replace('<|"|>', '"')
    calls = []
    first = None
    for m in _LEAKED_CALL_RE.finditer(text):
        name, body = m.group(1), m.group(2).strip()
        if name not in valid_names:
            continue
        args: Dict[str, Any] = {}
        if body:
            js = "{" + _BARE_KEY_RE.sub(lambda k: f'{k.group(1)}"{k.group(2)}":', body) + "}"
            js = _BARE_VALUE_RE.sub(lambda v: f':{v.group(1)}"{v.group(2).strip()}"', js)
            try:
                parsed = json.loads(js)
                args = parsed if isinstance(parsed, dict) else {}
            except ValueError:
                for part in re.split(r",(?=\s*[A-Za-z_]\w*\s*:)", body):
                    if ":" in part:
                        k, v = part.split(":", 1)
                        args[k.strip()] = v.strip().strip('"')
        calls.append({"type": "function", "function": {"name": name, "arguments": args}})
        if first is None:
            first = m.start()
    if not calls:
        return [], content
    return calls, _SPECIAL_TOKEN_RE.sub("", text[:first]).strip()
