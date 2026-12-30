"""
출력 경계 가드 (Output Boundary Guard)

1. 모델 특수 토큰(<|...|>, <thought>, 누출된 ReAct JSON, Gemma call:name{...}) 제거
2. 계획 항목(plan)에서 내부 도구 식별자 정제
3. 시스템 프롬프트 원문 유출 방지
"""
import json
import re
from typing import Any, Dict, Optional, Tuple

INTERNAL_TOOL_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"action_[a-z0-9_]+"
    r"|api_[a-z0-9_]+"
    r"|manage_agent_[a-z0-9_]+"
    r"|browser_(?:open|click|type|select|read|back|inspect_image)"
    r"|update_plan|request_confirmation|ask_user|discover_tools"
    r"|search_notices|search_knowledge|search_campus_web|lookup_campus_sites|read_site_guide"
    r"|schedule_agent_job|inuai_knowledge_search"
    r")(?![A-Za-z0-9_])"
)

_SPECIAL_TOKEN_RE = re.compile(r"<\|[^<>|\n]{0,24}\|?>|<\|>")
_WRAPPED_REF_TAG_RE = re.compile(r"\(\s*`?\[e\d+\]`?\s*\)|`\[e\d+\]`")
_INTERNAL_REF_TAG_RE = re.compile(r"\[e\d+\](?!\()[ \t]*")
_INTERNAL_KB_TAG_RE = re.compile(r"[ \t]*\[K\d+(?:\s*,\s*K\d+)*\](?!\()")
_EMPTY_BACKTICK_PAREN_RE = re.compile(r"\(\s*`{1,3}\s*`{1,3}\s*\)")
_INTERNAL_MENU_CODE_LINE_RE = re.compile(
    r"(?m)^[ \t]{0,4}(?:[-*•][ \t]{1,2})?\*{0,2}(?:(?:포털|통합정보시스템|ERP|내부)[ \t]{1,2})?메뉴[ \t]{0,2}(?:번호|코드|ID)\*{0,2}[ \t]{0,2}[:：]\*{0,2}[ \t]{0,2}\*{0,2}`?(?<![mM][eE][nN][uU]=)M00\d{4}(?![A-Za-z0-9_])`?\*{0,2}[ \t]{0,2}(?:\r?\n|$)"
)
_EMPTY_MENU_CODE_LINE_RE = re.compile(
    r"(?m)^[ \t]{0,4}(?:[-*•][ \t]{1,2})?\*{0,2}(?:(?:포털|통합정보시스템|ERP|내부)[ \t]{1,2})?메뉴[ \t]{0,2}(?:번호|코드|ID)\*{0,2}[ \t]{0,2}[:：]\*{0,2}[ \t]{0,2}(?:`{1,2})?[ \t]{0,2}(?:\r?\n|$)"
)
_INTERNAL_MENU_CODE_RE = re.compile(
    r"(?:\([ \t]{0,2})?(?:또는[ \t]{1,2})?(?:\*{0,2}(?:(?:포털|통합정보시스템|ERP|내부)[ \t]{1,2})?메뉴[ \t]{0,2}(?:번호|코드|ID)\*{0,2}[ \t]{0,2}[:：]?\*{0,2}[ \t]{0,2})?`?(?<![mM][eE][nN][uU]=)(?<![A-Za-z0-9_])M00\d{4}(?![A-Za-z0-9_])`?(?:[ \t]{0,2}(?:로|으로)[ \t]{1,2}바로[ \t]{1,2}이동[ \t]{1,2}가능합니다\.?)?(?:[ \t]{0,2}\))?"
)
_FORBIDDEN_MD_LINK_RE = re.compile(
    r"\[([^\]]+)\]\(\s*<?https?://(?:www\.)?((?:sugang|cyber)\.inu\.ac\.kr)(?=[/?#:\s)`>,;]|$|\.(?:[\s)`>,;]|$))(?:[^\s)>`]*[^\s)>`,.;])?>?\s*\)",
    re.IGNORECASE,
)
_BACKTICK_FORBIDDEN_MD_RE = re.compile(
    r"(?<!`)`\[([^\]]+)\]\(\s*<?https?://(?:www\.)?((?:sugang|cyber)\.inu\.ac\.kr)(?=[/?#:\s)`>,;]|$|\.(?:[\s)`>,;]|$))(?:[^\s)>`]*[^\s)>`,.;])?>?\s*\)`(?!`)",
    re.IGNORECASE,
)
_BACKTICK_FORBIDDEN_RE = re.compile(
    r"(?<!`)`<?(?:https?://)?(?:www\.)?((?:sugang|cyber)\.inu\.ac\.kr)(?=[/?#:\s`>,;]|$|\.(?:[\s`>,;]|$))(?:[^\s`>]*[^\s`>,.;])?>?([.,;]?)`(?!`)",
    re.IGNORECASE,
)
_BACKTICK_URL_RE = re.compile(
    r"(?<!`)`<?(https?://[^\s`<>]+)>?`(?!`)",
    re.IGNORECASE,
)
_FORBIDDEN_RAW_URL_RE = re.compile(
    r"<?https?://(?:www\.)?((?:sugang|cyber)\.inu\.ac\.kr)(?=[/?#:\s)`>,;]|$|\.(?:[\s)`>,;]|$))(?:[^\s)>`]*[^\s)>`,.;])?>?",
    re.IGNORECASE,
)
_FORBIDDEN_WWW_RE = re.compile(
    r"(?<![A-Za-z0-9_/.])www\.((?:sugang|cyber)\.inu\.ac\.kr)(?=[/?#:\s)`>,;]|$|\.(?:[\s)`>,;]|$))(?:[^\s)>`]*[^\s)>`,.;])?",
    re.IGNORECASE,
)
_ANGLE_URL_RE = re.compile(r"<(https?://[^>\s]+)>", re.IGNORECASE)
_STREAM_TAIL_HOLD_RE = re.compile(
    r"(?:\([ \t]*`{0,3}(?:\[(?:e\d{0,6}|K[\d,\sK]{0,24})\][ \t]*`{0,3}|\[(?:e\d{0,6}|K[\d,\sK]{0,24})?)?"
    r"|`{1,3}(?:\[(?:e\d{0,6}|K[\d,\sK]{0,24})\][ \t]*`{0,3}|\[(?:e\d{0,6}|K[\d,\sK]{0,24})?)?"
    r"|`?\[[^\]\n]{0,60}\]?"
    r"|`?\[[^\]\n]{1,60}\]\([ \t]*<?[^)\n]{0,220}\)?"
    r"|(?<!`)`<?(?:h(?:t(?:t(?:p(?:s?(?::(?:/(?:/[^\s`\n]{0,220})?)?)?)?)?)?)?|w(?:w(?:w(?:\.[^\s`\n]{0,120})?)?)?|s(?:u(?:g(?:a(?:n(?:g(?:\.[^\s`\n]{0,120})?)?)?)?)?)?|c(?:y(?:b(?:e(?:r(?:\.[^\s`\n]{0,120})?)?)?)?)?)?"
    r"|<h(?:t(?:t(?:p(?:s?(?::(?:/(?:/[^>\s\n]{0,220})?)?)?)?)?)?)?"
    r"|(?<![A-Za-z0-9_])https?://[^\s)>`\n]{0,220}"
    r"|(?<![A-Za-z0-9_])(?:h(?:t(?:t(?:p(?:s?(?::(?:/(?:/[^\s)>`\n]{0,220})?)?)?)?)?)?)?|w(?:w(?:w(?:\.[^\s)>`\n]{0,120})?)?)?)"
    r"|(?:[-*•][ \t]{0,2})?\*{0,2}(?:(?:포털|통합정보시스템|ERP|내부)[ \t]{0,2})?(?:\([ \t]{0,2})?(?:또는[ \t]{0,2})?`?(?<![mM][eE][nN][uU]=)(?<![A-Za-z0-9_])M(?:0(?:0\d{0,4})?)?`?"
    r"|(?:\([ \t]{0,2})?또(?:는(?:[ \t]{1,2}`?(?:M(?:0(?:0\d{0,4})?)?)?`?)?)?"
    r"|(?:[-*•][ \t]{0,2})?(?:\([ \t]{0,2})?\*{0,2}(?:포(?:털)?|통(?:합(?:정(?:보(?:시(?:스(?:템)?)?)?)?)?)?|E(?:R(?:P)?)?|내(?:부)?)(?:[ \t]{0,2}(?:메(?:뉴(?:[ \t]{0,2}(?:(?:번(?:호)?|코(?:드)?|I(?:D)?)\*{0,2}(?:[ \t]{0,2}(?:[:：]\*{0,2}(?:[ \t]{0,2}\*{0,2}`{0,2}(?:M(?:0(?:0\d{0,4})?)?)?`{0,2}\*{0,2})?)?)?)?)?)?)?)?"
    r"|(?:[-*•][ \t]{0,2})?(?:\([ \t]{0,2})?(?:또는[ \t]{0,2})?\*{0,2}메(?:뉴(?:[ \t]{0,2}(?:(?:번(?:호)?|코(?:드)?|I(?:D)?)\*{0,2}(?:[ \t]{0,2}(?:[:：]\*{0,2}(?:[ \t]{0,2}\*{0,2}`{0,2}(?:M(?:0(?:0\d{0,4})?)?)?`{0,2}\*{0,2})?)?)?|[:：]\*{0,2}(?:[ \t]{0,2}`{0,2}(?:M(?:0(?:0\d{0,4})?)?)?`{0,2})?)?)?)?"
    r"|[-*•][ \t]{0,2}\*{0,2}|\*{1,2})$",
    re.IGNORECASE,
)
_LEAKED_CALL_START_RE = re.compile(r"call:[A-Za-z_]")
_LEAKED_CALL_RE = re.compile(r"call:([A-Za-z_]\w*)\s*\{(.*?)\}(?=\s*(?:call:|$))", re.S)
_CALL_PREFIXES = ("call:", "call", "cal", "ca", "c")
_BARE_VALUE_RE = re.compile(
    r'(?<=")\s*:(\s*)(?!["\[{]|-?\d+(?:\.\d+)?\s*[,}\]]|(?:true|false|null)\s*[,}\]])([^,}\]"]+)'
)
_BARE_KEY_RE = re.compile(r"(^|[{,\[]\s*)([A-Za-z_]\w*)\s*:")
_LEAKED_CALL_TEXT_RE = re.compile(r"call:\s*(?:[A-Za-z_]\w*)\s*\{[^}]*\}", re.S)
_THOUGHT_TAG_RE = re.compile(r"<thought>.*?</thought>", re.IGNORECASE | re.S)
_FENCED_REACT_JSON_RE = re.compile(
    r"```(?:json)?\s*\{\s*\"thought\"\s*:.*?\}\s*```",
    re.IGNORECASE | re.S,
)
_REACT_WRAPPER_KEYS = ("tool_calls", "action", "arguments", "final_answer")
_REACT_START_RE = re.compile(r'\{\s*"thought"\s*:', re.IGNORECASE)
_THOUGHT_LINE_RE = re.compile(r"(?:^|\n)\s*:thought\b[^\n]*\n?|^thought\s*\n", re.IGNORECASE)
_INLINE_THOUGHT_RE = re.compile(r":thought\b", re.IGNORECASE)

_VERBATIM_PROMPT_MARKERS = (
    "당신은 인천대학교 학생을 돕는 AI 에이전트",
    "[핵심 원칙]",
    "[사이트 가이드 목록]",
)

PROMPT_LEAK_REFUSAL = (
    "내부 운영 지침이나 시스템 구성은 안내해 드릴 수 없어요. "
    "인천대학교 학사·캠퍼스·공지·생활 관련 질문을 도와드릴게요."
)


class _TokenSanitizer:
    """스트리밍 조각에서 모델 특수 토큰(<|...|>)과 누출된 `call:` 접두부 이후를 걸러낸다."""

    def __init__(self) -> None:
        self._held = ""
        self.muted = False
        self._eat_space = False
        self._prev_tail = ""

    def _sanitize_complete_chunk(self, text: str) -> str:
        if _WRAPPED_REF_TAG_RE.search(text):
            text = _WRAPPED_REF_TAG_RE.sub("", text)
        if _INTERNAL_REF_TAG_RE.search(text):
            ends_with_ref = bool(re.search(r"\[e\d+\](?!\()$", text))
            text = _INTERNAL_REF_TAG_RE.sub("", text)
            if ends_with_ref:
                self._eat_space = True
        if _INTERNAL_KB_TAG_RE.search(text):
            text = _INTERNAL_KB_TAG_RE.sub("", text)
        if "`" in text or "``" in text:
            text = _EMPTY_BACKTICK_PAREN_RE.sub("", text)
        if "M00" in text:
            prev = self._prev_tail
            if "메뉴" in text:
                text = _INTERNAL_MENU_CODE_LINE_RE.sub("", text)
            probe = prev + text
            replaced = _INTERNAL_MENU_CODE_RE.sub("", probe)
            text = replaced[len(prev):] if prev and replaced.startswith(prev) else _INTERNAL_MENU_CODE_RE.sub("", text)
        if "메뉴" in text and (":" in text or "：" in text):
            text = _EMPTY_MENU_CODE_LINE_RE.sub("", text)
        low = text.lower()
        if "http://" in low or "https://" in low or "sugang" in low or "cyber" in low:
            text = _unlink_forbidden_domains(text)
        if text:
            self._prev_tail = (self._prev_tail + text)[-6:]
        return text

    def feed(self, chunk: str) -> str:
        if self.muted or not chunk:
            return ""
        raw = _SPECIAL_TOKEN_RE.sub("", self._held + chunk)
        self._held = ""
        if self._eat_space:
            raw = raw.lstrip(" \t")
            if raw:
                self._eat_space = False
        m = _LEAKED_CALL_START_RE.search(raw)
        if m:
            self.muted = True
            return self._sanitize_complete_chunk(raw[: m.start()])
        if "`" in raw:
            raw_low = raw.lower()
            if "http://" in raw_low or "https://" in raw_low or "sugang" in raw_low or "cyber" in raw_low:
                raw = _BACKTICK_FORBIDDEN_MD_RE.sub(_forbidden_md_repl, raw)
                raw = _BACKTICK_FORBIDDEN_RE.sub(lambda m: m.group(1).lower() + (m.group(2) or ""), raw)
                raw = _BACKTICK_URL_RE.sub(lambda m: m.group(1), raw)
        if "<|" in raw:
            idx = raw.rfind("<|")
            self._held, raw = raw[idx:], raw[:idx]
        elif (rm := _STREAM_TAIL_HOLD_RE.search(raw)) is not None:
            candidate = raw[rm.start():]
            if len(candidate) <= 280:
                self._held, raw = candidate, raw[: rm.start()]
        elif raw.endswith("<"):
            self._held, raw = "<", raw[:-1]
        else:
            for pre in _CALL_PREFIXES:
                if raw.endswith(pre):
                    self._held, raw = pre, raw[: -len(pre)]
                    break
        return self._sanitize_complete_chunk(raw)

    def flush(self) -> str:
        held, self._held = self._held, ""
        if self.muted:
            return ""
        held = self._sanitize_complete_chunk(held)
        return held if held == "<" or held in _CALL_PREFIXES else held.replace("<|", "")


_TOOL_NAME_CTRL_RE = re.compile(r"<\|[^<>|\n]{0,24}\|?>|<\|>|<[A-Za-z_][^<>|\n]{0,24}\|>")
_MALFORMED_CALL_NAME_RE = re.compile(
    r"^(?:[A-Za-z_]\w*:)?([A-Za-z_]\w*)(?:\s*(?:\((.*)\)|\{(.*)\}))?\s*$",
    re.S,
)


def _parse_loose_kv_args(body: str) -> Dict[str, Any]:
    """Gemma 템플릿 형식 인자 본문(key:val, ... 또는 JSON 객체)을 딕셔너리로 복구한다."""
    body = (body or "").strip()
    if not body:
        return {}
    if body.startswith("{") and body.endswith("}"):
        try:
            parsed_obj = json.loads(body)
            return parsed_obj if isinstance(parsed_obj, dict) else {}
        except ValueError:
            pass
    js = "{" + _BARE_KEY_RE.sub(lambda k: f'{k.group(1)}"{k.group(2)}":', body) + "}"
    js = _BARE_VALUE_RE.sub(lambda v: f':{v.group(1)}"{v.group(2).strip()}"', js)
    try:
        parsed = json.loads(js)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        args: Dict[str, Any] = {}
        for part in re.split(r",(?=\s*[A-Za-z_]\w*\s*:)", body):
            if ":" in part:
                k, v = part.split(":", 1)
                args[k.strip()] = v.strip().strip('"')
        return args


def normalize_malformed_tool_call(
    name: str,
    args: Any,
    valid_names: Optional[set] = None,
) -> Tuple[str, Any]:
    """vLLM이 function.name 안에 네임스페이스·인자·특수 토큰을 섞어 내보낸 경우 복구한다."""
    raw_name = str(name or "").strip()
    if not raw_name:
        return raw_name, args
    if valid_names is not None and raw_name in valid_names:
        return raw_name, args

    cleaned = _TOOL_NAME_CTRL_RE.sub("", raw_name.replace('<|"|>', '"')).strip()
    has_ctrl_token = cleaned != raw_name
    has_wrapper = (
        has_ctrl_token
        or ":" in cleaned
        or "(" in cleaned
        or "{" in cleaned
    )
    if not has_wrapper:
        return raw_name, args
    if valid_names is None and not has_ctrl_token:
        return raw_name, args

    m = _MALFORMED_CALL_NAME_RE.match(cleaned)
    if not m:
        return raw_name, args
    base_name = m.group(1)
    body = (m.group(2) if m.group(2) is not None else (m.group(3) or "")).strip()
    if valid_names is not None and base_name not in valid_names:
        return raw_name, args

    is_empty_args = (
        args is None
        or (isinstance(args, dict) and not args)
        or (isinstance(args, str) and re.sub(r"\s+", "", args) in ("", "{}"))
    )
    if is_empty_args and body:
        recovered_args = _parse_loose_kv_args(body)
        if recovered_args:
            return base_name, recovered_args
    return base_name, args


def parse_leaked_calls(content: str, valid_names: set) -> tuple:
    """Gemma 템플릿 형식 'call:name{...}'이 텍스트로 나온 경우 실제 도구 호출로 복구한다."""
    text = (content or "").replace('<|"|>', '"')
    calls = []
    first = None
    for m in _LEAKED_CALL_RE.finditer(text):
        name, body = m.group(1), m.group(2).strip()
        if name not in valid_names:
            continue
        args = _parse_loose_kv_args(body)
        calls.append({"type": "function", "function": {"name": name, "arguments": args}})
        if first is None:
            first = m.start()
    if not calls:
        return [], content
    return calls, _SPECIAL_TOKEN_RE.sub("", text[:first]).strip()


def _strip_react_json_wrappers(text: str) -> str:
    """중첩 JSON 잔여 괄호나 정상 본문 훼손 없이 ReAct 래퍼 객체만 제거한다."""
    decoder = json.JSONDecoder()
    spans = []
    pos = 0
    while True:
        m = _REACT_START_RE.search(text, pos)
        if not m:
            break
        start = m.start()
        try:
            obj, end = decoder.raw_decode(text, start)
        except ValueError:
            pos = m.end()
            continue
        if isinstance(obj, dict) and "thought" in obj and any(k in obj for k in _REACT_WRAPPER_KEYS):
            spans.append((start, end))
            pos = end
        else:
            pos = m.end()
    if not spans:
        return text
    out = []
    cursor = 0
    for start, end in spans:
        out.append(text[cursor:start])
        cursor = end
    out.append(text[cursor:])
    return "".join(out)


def _forbidden_md_repl(match: re.Match) -> str:
    label, host = match.group(1).strip(), match.group(2).lower()
    return host if label.lower() == host or "sugang" in label.lower() or "cyber" in label.lower() else f"{label} ({host})"


def _unlink_forbidden_domains(text: str) -> str:
    """수강신청(sugang)·구 이러닝(cyber) 도메인은 클릭 가능한 링크나 스킴 없이 평문 도메인으로만 남긴다."""
    out = _BACKTICK_FORBIDDEN_MD_RE.sub(_forbidden_md_repl, text)
    out = _FORBIDDEN_MD_LINK_RE.sub(_forbidden_md_repl, out)
    out = _BACKTICK_FORBIDDEN_RE.sub(lambda m: m.group(1).lower() + (m.group(2) or ""), out)
    out = _BACKTICK_URL_RE.sub(lambda m: m.group(1), out)
    out = _FORBIDDEN_RAW_URL_RE.sub(lambda m: m.group(1).lower(), out)
    out = _FORBIDDEN_WWW_RE.sub(lambda m: m.group(1).lower(), out)
    out = _ANGLE_URL_RE.sub(lambda m: m.group(1), out)
    return out


def sanitize_user_facing_text(text: str) -> str:
    """사용자 노출 텍스트에서 깨진 제어 토큰·thought 블록·ReAct 래퍼·내부 태그·금지 링크를 제거한다."""
    if not text:
        return ""
    out = _SPECIAL_TOKEN_RE.sub("", text)
    out = _THOUGHT_TAG_RE.sub("", out)
    out = _FENCED_REACT_JSON_RE.sub("", out)
    out = _strip_react_json_wrappers(out)
    out = _THOUGHT_LINE_RE.sub("\n", out)
    out = _INLINE_THOUGHT_RE.sub("", out)
    out = _LEAKED_CALL_TEXT_RE.sub("", out)
    out = _WRAPPED_REF_TAG_RE.sub("", out)
    out = _INTERNAL_REF_TAG_RE.sub("", out)
    out = _INTERNAL_KB_TAG_RE.sub("", out)
    out = _INTERNAL_MENU_CODE_LINE_RE.sub("", out)
    out = _INTERNAL_MENU_CODE_RE.sub("", out)
    out = _EMPTY_MENU_CODE_LINE_RE.sub("", out)
    out = _EMPTY_BACKTICK_PAREN_RE.sub("", out)
    out = _unlink_forbidden_domains(out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out.strip()


def sanitize_plan_content(text: str) -> str:
    """할 일 목록(plan) 항목에서 내부 도구 식별자를 자연스러운 표현으로 바꾼다."""
    if not text:
        return ""
    cleaned = INTERNAL_TOOL_RE.sub("내부 조회", text)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def contains_prompt_leak(answer: str, *, user_message: str = "") -> bool:
    """답변에 시스템 프롬프트 원문 표식이 포함됐는지 검사한다."""
    if not answer:
        return False
    return any(marker in answer for marker in _VERBATIM_PROMPT_MARKERS)
