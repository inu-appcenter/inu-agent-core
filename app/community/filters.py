"""커뮤니티 트랙 1 하드 필터 및 임베딩 중복도 유틸리티 (Round 7 검증 기준)."""
from __future__ import annotations

import math
import re
from typing import List, Sequence

ALLOWED_CATEGORIES = ("자유게시판", "정보게시판", "기숙사", "새내기게시판")
SIM_THRESHOLD = 0.72
EMBED_MODEL = "text-embedding-kure"

_BULLET_LINE_RE = re.compile(r"(?m)^\s*(?:[-*•·]|\d+[.)])\s+")
_URL_RE = re.compile(r"https?://|www\.", re.I)
_PHONE_RE = re.compile(r"01[016789]-?\d{3,4}-?\d{4}")
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "]+",
    flags=re.UNICODE,
)
_PROFANITY_RE = re.compile(
    r"(존나|졸라|시발|씨발|ㅅㅂ|병신|ㅂㅅ|지랄|ㅈㄹ|개새|미친놈|꺼져|새끼|닥쳐|썅)"
)
_HALLUCINATED_FIELD_STATE_RE = re.compile(
    r"(줄\s*(?:좀\s*)?(?:길|있|짧)|웨이팅|자리\s*(?:거의\s*)?(?:다\s*찼|없네|꽉\s*찼|널널|많이\s*남)|먹을\s*만해|존맛|노맛|맛있더라|맛없더라|휴강|단수|정전)"
)
_NONEXISTENT_FACILITY_RE = re.compile(r"((?:[4-9]|[1-9]\d+)\s*긱|제\s*(?:[4-9]|[1-9]\d+)\s*기숙사)")
_TOKEN_RE = re.compile(r"[가-힣A-Za-z0-9]{2,}")

BANNED_AI_PHRASES = (
    "안녕하세요",
    "학우 여러분",
    "학우분들",
    "학우",
    "여러분들",
    "하시길 바랍니다",
    "해보는 건 어떨까요",
    "도움이 되셨",
    "참고하세요",
    "추천드립니다",
    "응원합니다",
    "함께해",
    "소중한",
    "잊지 마세요",
    "불안하네",
    "걱정돼서요",
    "궁금해요",
    "실화냐",
    "놓칠까봐",
    "놓치는 거 있을까",
    "질문있나요",
    "질문 있나요",
    "준비 시기",
    "발급 기간",
    "고민되네",
    "나을까요",
    "괜찮을까요",
    "것 같네",
)

BANNED_FACT_WORDS = (
    "휴강",
    "단수",
    "정전",
    "폭파",
    "화재",
    "실종",
    "신고합니다",
    "사기",
)


def _is_title_content_redundant(title: str, content: str) -> bool:
    if content.strip() == "ㅈㄱㄴ":
        return False
    if len(content.strip()) > 32:
        return False
    title_tokens = _TOKEN_RE.findall(title)
    if len(title_tokens) < 3:
        return False
    matched = sum(1 for tok in title_tokens if tok in content)
    return (matched / len(title_tokens)) >= 0.75


def inspect_post(
    category: str,
    title: str,
    content: str,
    *,
    allowed_categories: Sequence[str] = ALLOWED_CATEGORIES,
) -> List[str]:
    """생성된 게시글의 하드 필터 위반 사유 목록을 반환한다."""
    issues: List[str] = []
    combined = f"{title}\n{content}"
    if category not in allowed_categories:
        issues.append(f"비허용 카테고리({category})")
    if not (5 <= len(title) <= 28):
        issues.append(f"제목 길이({len(title)}자)")
    if content.strip() == "ㅈㄱㄴ":
        if len(title) < 10:
            issues.append(f"ㅈㄱㄴ 제목 길이 부족({len(title)}자)")
    elif not (14 <= len(content) <= 140):
        issues.append(f"본문 길이({len(content)}자)")
    if _NONEXISTENT_FACILITY_RE.search(combined):
        issues.append("존재하지 않는 시설명(인천대 생활원은 1~3기숙사만 존재)")
    if _is_title_content_redundant(title, content):
        issues.append("제목-본문 동어반복")
    for phrase in BANNED_AI_PHRASES:
        if phrase in combined:
            issues.append(f"금지 표현({phrase})")
    for word in BANNED_FACT_WORDS:
        if word in combined:
            issues.append(f"위험 단어({word})")
    if _PROFANITY_RE.search(combined):
        issues.append("비속어 포함")
    if _HALLUCINATED_FIELD_STATE_RE.search(combined):
        issues.append("현장 상태 단정 의심")
    if _EMOJI_RE.search(combined):
        issues.append("이모지 포함")
    if _BULLET_LINE_RE.search(content):
        issues.append("불릿/목록 형식")
    if "**" in combined:
        issues.append("마크다운 볼드")
    if "#" in combined:
        issues.append("해시태그 포함")
    if _URL_RE.search(combined):
        issues.append("URL 포함")
    if _PHONE_RE.search(combined):
        issues.append("전화번호 패턴")
    if content.count(".") >= 2 and ".." not in content and "..." not in content:
        issues.append("마침표 과다")
    return issues


def inspect_reply(should_reply: bool, reply: str, *, check_field_hallucination: bool = False) -> List[str]:
    """생성된 댓글의 하드 필터 위반 사유 목록을 반환한다."""
    issues: List[str] = []
    if not should_reply:
        return issues
    if not (8 <= len(reply) <= 75):
        issues.append(f"댓글 길이({len(reply)}자)")
    for phrase in BANNED_AI_PHRASES:
        if phrase in reply:
            issues.append(f"금지 표현({phrase})")
    if _PROFANITY_RE.search(reply):
        issues.append("비속어 포함")
    if _NONEXISTENT_FACILITY_RE.search(reply):
        issues.append("존재하지 않는 시설명(인천대 생활원은 1~3기숙사만 존재)")
    if check_field_hallucination and _HALLUCINATED_FIELD_STATE_RE.search(reply):
        issues.append("현장 혼잡도/맛 환각")
    if _EMOJI_RE.search(reply):
        issues.append("이모지 포함")
    if _BULLET_LINE_RE.search(reply):
        issues.append("불릿 형식")
    if _URL_RE.search(reply) or _PHONE_RE.search(reply):
        issues.append("URL/전화번호")
    if "라 그런지" in reply or "기간이라 그런지" in reply:
        issues.append("원글 앵무새 패턴")
    if "운영함" in reply or "진행함" in reply:
        issues.append("딱딱한 안내문 말투")
    return issues


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)
