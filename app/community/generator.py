"""커뮤니티 트랙 1 LLM 글·댓글 생성기 (Round 7 프롬프트 + 필터 + KURE-v1 중복 차단)."""
from __future__ import annotations

import json
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

import httpx

from app.community.filters import (
    EMBED_MODEL,
    SIM_THRESHOLD,
    cosine_similarity,
    inspect_post,
    inspect_reply,
)
from app.community.seed_picker import CommunitySeed
from app.core.config import settings
from app.core.logging import logger
from app.proactive.gpu_gate import batch_llm_slot

MAX_REGEN_ATTEMPTS = 2
_THINK_TAG_RE = re.compile(r"<(?:think|thought|reasoning)>.*?</(?:think|thought|reasoning)>", re.S | re.I)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.S | re.I)
_JSON_OBJ_RE = re.compile(r"\{.*\}", re.S)

POST_SYSTEM_PROMPT = """너는 인천대학교 커뮤니티 익명 게시판에 스마트폰으로 툭 글을 남기는 실제 대학생이다.
주어진 [단일 소재] 하나만 가지고, 페르소나·스타일 슬롯에 맞는 짧은 글 1개를 써라.

[문체 참고 (내용 복사 금지, 리듬과 길이만 참고)]
- {"category":"자유게시판","title":"본가 오니까 진짜 편하네","content":"여기 오니까 하루에 10시간은 기본으로 자는듯"}
- {"category":"정보게시판","title":"보통 복수전공 필수과목 같은거","content":"증원 요청하면 잘 해주시나요? 기교랑 겹쳐서 애매하네요"}
- {"category":"기숙사","title":"3긱 2학년 추합 대부분 얼마나 도나요?","content":"ㅈㄱㄴ"}
- {"category":"새내기게시판","title":"입학 전 기숙사 신청 질문","content":"1긱이랑 3긱 중에 통금이나 분위기 차이 많이 나나요?"}

[절대 규칙]
1. AI/홍보/공지 말투 금지: "안녕하세요", "학우", "여러분", "참고하세요", "하시길 바랍니다", "응원합니다", "도움이 되셨", "소중한", "추천드립니다".
2. 템플릿 꼬리말·오용 금지: "불안하네", "걱정돼서요", "궁금해요", "놓칠까봐", "실화냐", "질문있나요" 금지.
3. 백과사전/보고서식 명사형 제목 금지: "OO 준비 시기", "OO 발급 기간"처럼 쓰지 말고 실제 말투처럼 써라.
4. 비속어(존나, 시발, 병신, 지랄 등), 이모지, 해시태그, 불릿 목록, 마크다운(**) 절대 금지.
5. 마침표 강박 금지: 문장마다 마침표(.) 찍지 말고 모바일 커뮤니티처럼 자연스럽게 끝내라.
6. 환각/단정 금지: 입력에 없는 특정 교수명·과목명·휴강·단수·정전·현장 줄 길이·남은 좌석 수·음식 맛 평가를 지어내지 마라.
7. 제목 6~22자, 본문 15~110자. 단, 스타일 슬롯이 "ㅈㄱㄴ 초단문"이면 제목에 질문을 10자 이상 완결해서 쓰고 본문은 "ㅈㄱㄴ" 한 단어로 써라.
8. 스타일 다양화: 정보·학사·새내기·기숙사 질문 글에서는 존댓말(~나요?, ~해요, ~되나요?)을 반말과 적극 섞어라. "제목-본문 이어쓰기" 슬롯에서는 제목에 앞부분만 쓰고 본문으로 자연스럽게 이어라.
9. 맥락에 맞을 때 인천대 학생 줄임말(1긱~4긱, 기교, 핵교, OCU, 추합, 증원, 재수강, 복전)을 자연스럽게 써도 된다.
10. 지정된 [단일 소재] 밖의 딴 얘기나 페르소나와 모순되는 설정을 쓰지 마라.
11. 허용 카테고리: ["자유게시판", "정보게시판", "기숙사", "새내기게시판"].
12. 순수 JSON 한 개만 출력해라:
{"category":"...","title":"...","content":"..."}"""

REPLY_SYSTEM_PROMPT = """너는 인천대학교 커뮤니티 익명 게시판에서 글을 읽고 있는 평범한 대학생이다.
주어진 게시글을 읽고 댓글을 달지 말지 판단한 뒤, 달아야 하면 짧은 댓글 1개를 써라.

[스킵(should_reply=false) 필수 대상]
- 특정 사람/교수/동아리/학생회 저격, 비방, 분쟁, 고발성 글
- 중고거래, 양도, 구인, 금전 거래, 오픈채팅/연락처 교환 글
- 심각한 우울, 자해, 대인관계 파탄, 법적·의료적 상담이 필요한 글
- 확인 가능한 캠퍼스 근거가 없는데 정확한 학사 규정·운영시간·날짜·장소를 단정해야 하는 질문

[댓글 작성 규칙]
- 1~2문장(10~55자), 이모지·비속어·불릿·"안녕하세요"·"도움이 되셨" 금지.
- 복붙/따라말하기(앵무새) 금지: 원글 내용을 "~라 그런지" 식으로 그대로 되풀이하지 마라. 제3자 입장에서 새로운 짧은 리액션이나 현실적인 대안으로 짧게 받아쳐라.
- 메뉴를 나열할 때 "A랑 B랑 C 나온대"처럼 기계적으로 다 읊지 말고 자연스럽게 말해라.
- 입력된 근거에 없는 현장 정보(줄 길이, 대기 시간, 잔여 좌석, 음식 맛 평가, 날짜, 금액)를 절대 지어내지 마라.
- 근거가 있는 사실 질문이면 "운영함", "진행함" 같은 딱딱한 안내문 말투 대신 "평일엔 밤 9시까지 한대", "9시까지 열어"처럼 실제 학생이 알려주는 짧은 구어체로 답해라.
- 마침표(.)를 억지로 다 찍지 말고 자연스러운 구어체로 짧게 끝내라.
- 반드시 순수 JSON 한 개만 출력해라:
{"should_reply":true,"reason":"짧은 이유","reply":"댓글 내용 또는 빈 문자열"}"""

ChatLLMFn = Callable[[str, str, float], Awaitable[str]]
EmbedFn = Callable[[str], Awaitable[Optional[List[float]]]]


def _parse_json_obj(raw: str) -> Optional[Dict[str, Any]]:
    text = (raw or "").strip()
    text = _THINK_TAG_RE.sub("", text).strip()
    m = _CODE_FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    m2 = _JSON_OBJ_RE.search(text)
    if m2:
        try:
            parsed = json.loads(m2.group(0))
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            pass
    return None


async def default_chat_llm(system_prompt: str, user_prompt: str, temperature: float) -> str:
    url = f"{settings.LLM_BASE_URL.rstrip('/')}/chat/completions"
    headers = {"Content-Type": "application/json", "User-Agent": "inu-agent-core-community/1.0"}
    if settings.LLM_API_KEY:
        headers["Authorization"] = f"Bearer {settings.LLM_API_KEY}"
    payload = {
        "model": settings.LLM_MODEL_NAME,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "max_tokens": 500,
        "stream": False,
    }
    async with batch_llm_slot():
        async with httpx.AsyncClient(timeout=httpx.Timeout(45.0)) as client:
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            msg = (resp.json().get("choices") or [{}])[0].get("message") or {}
            content = str(msg.get("content") or "").strip()
            return content if content else str(msg.get("reasoning_content") or "").strip()


async def default_embed_fn(text: str) -> Optional[List[float]]:
    url = f"{settings.LLM_BASE_URL.rstrip('/')}/embeddings"
    headers = {"Content-Type": "application/json", "User-Agent": "inu-agent-core-community/1.0"}
    if settings.LLM_API_KEY:
        headers["Authorization"] = f"Bearer {settings.LLM_API_KEY}"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(12.0)) as client:
            resp = await client.post(url, headers=headers, json={"model": EMBED_MODEL, "input": [text]})
            if resp.status_code != 200:
                return None
            data = resp.json().get("data") or []
            vec = data[0].get("embedding") if data else None
            return vec if isinstance(vec, list) and vec else None
    except Exception as exc:
        logger.debug(f"[COMMUNITY_BOT] embedding skipped ({type(exc).__name__})")
        return None


async def generate_post(
    *,
    bot: Dict[str, Any],
    seed: CommunitySeed,
    recent_embeddings: Sequence[List[float]] = (),
    llm_fn: ChatLLMFn = default_chat_llm,
    embed_fn: EmbedFn = default_embed_fn,
) -> Optional[Tuple[str, str, str, Optional[List[float]]]]:
    """(category, title, content, embedding) 또는 실패 시 None을 반환한다."""
    feedback: Optional[str] = None
    for _ in range(MAX_REGEN_ATTEMPTS + 1):
        user_prompt = (
            f"[페르소나]\n"
            f"- 유형: {bot.get('personaRole') or bot.get('displayName')}\n"
            f"- 말투: {bot.get('tonePrompt') or '편한 구어체'}\n\n"
            f"[스타일 슬롯]\n"
            f"- 형식: {seed.style_slot}\n"
            f"- 권장 카테고리: {seed.category}\n\n"
            f"[단일 소재]\n"
            f"- {seed.text}\n"
        )
        if feedback:
            user_prompt += f"\n[이전 초안 반려 사유 — 반드시 수정]\n- {feedback}\n"
        user_prompt += "\n위 조건에 맞는 게시글 JSON 딱 1개만 출력해라."

        raw = await llm_fn(POST_SYSTEM_PROMPT, user_prompt, 0.8)
        parsed = _parse_json_obj(raw)
        if not parsed:
            feedback = "유효한 JSON 한 개만 출력하세요."
            continue

        cat = str(parsed.get("category") or seed.category).strip()
        title = str(parsed.get("title") or "").strip()
        content = str(parsed.get("content") or "").strip()
        issues = inspect_post(cat, title, content)
        if issues:
            feedback = " / ".join(issues)
            continue

        vec = await embed_fn(f"{title}\n{content}")
        if vec and recent_embeddings:
            max_sim = max(cosine_similarity(vec, old) for old in recent_embeddings)
            if max_sim >= SIM_THRESHOLD:
                feedback = f"기존 글과 유사도 과다({max_sim:.3f}), 다른 각도나 표현으로 다시 써라"
                continue
        return cat, title, content, vec
    return None


async def generate_reply(
    *,
    bot: Dict[str, Any],
    post_category: str,
    post_title: str,
    post_content: str,
    campus_context: str = "확인된 추가 캠퍼스 근거 없음",
    check_field_hallucination: bool = False,
    llm_fn: ChatLLMFn = default_chat_llm,
) -> Optional[str]:
    """댓글 작성이 적절하면 댓글 문자열, 스킵 또는 실패면 None을 반환한다."""
    feedback: Optional[str] = None
    for _ in range(MAX_REGEN_ATTEMPTS + 1):
        user_prompt = (
            f"[내 페르소나]\n"
            f"- 역할: {bot.get('personaRole') or bot.get('displayName')}\n"
            f"- 말투: {bot.get('tonePrompt') or '편한 구어체'}\n\n"
            f"[게시글]\n"
            f"- 카테고리: {post_category}\n"
            f"- 제목: {post_title}\n"
            f"- 본문: {post_content}\n\n"
            f"[확인 가능한 캠퍼스 근거]\n"
            f"- {campus_context}\n"
        )
        if feedback:
            user_prompt += f"\n[이전 초안 반려 사유 — 반드시 수정]\n- {feedback}\n"
        user_prompt += "\n위 글에 댓글을 달지 판단하고 JSON으로만 출력해라."

        raw = await llm_fn(REPLY_SYSTEM_PROMPT, user_prompt, 0.55)
        parsed = _parse_json_obj(raw)
        if not parsed:
            feedback = "유효한 JSON 한 개만 출력하세요."
            continue

        should_reply = bool(parsed.get("should_reply"))
        if not should_reply:
            return None
        reply_text = str(parsed.get("reply") or "").strip()
        issues = inspect_reply(True, reply_text, check_field_hallucination=check_field_hallucination)
        if issues:
            feedback = " / ".join(issues)
            continue
        return reply_text
    return None
