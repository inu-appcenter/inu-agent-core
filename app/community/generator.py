"""커뮤니티 트랙 1 에이전트 주도 2단계 글·댓글 생성기 (실시간 브리핑 + 선택적 RAG + 하드 필터 + KURE-v1 중복 차단)."""
from __future__ import annotations

import json
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Tuple

import httpx

from app.community.campus_briefing import LiveCampusBriefing, lookup_inu_fact
from app.community.filters import (
    ALLOWED_CATEGORIES,
    EMBED_MODEL,
    SIM_THRESHOLD,
    cosine_similarity,
    inspect_post,
    inspect_reply,
)
from app.community.runtime_config import CategorySpec, format_category_prompt_block
from app.community.seed_picker import STYLE_SLOTS
from app.core.config import settings
from app.core.logging import logger
from app.proactive.gpu_gate import batch_llm_slot

MAX_REGEN_ATTEMPTS = 2
_THINK_TAG_RE = re.compile(r"<(?:think|thought|reasoning)>.*?</(?:think|thought|reasoning)>", re.S | re.I)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.S | re.I)
_JSON_OBJ_RE = re.compile(r"\{.*\}", re.S)
_QUESTION_HINT_RE = re.compile(
    r"(\?|나요|까요|어때|어디|언제|얼마|가능|추천|규정|신청|기숙사|긱|장학|수강|학식|근로|성적|계절학기|도서관|전과|복전|공모전|졸업)"
)

PLANNER_SYSTEM_PROMPT = """너는 인천대학교 커뮤니티 익명 게시판의 주제 기획 에이전트다.
주어진 [실시간 캠퍼스 현황], [최근 게시판 글], [쿨다운 주제 키], [봇 페르소나], [목표 모드]를 보고
지금 시점·현재 시각에 실제 인천대 학생이 올릴 법한 게시글 기획 1건을 JSON으로 결정해라.

[인천대 고정 사실]
- 송도캠퍼스 단일 캠퍼스다.
- 기숙사(생활원)는 제1기숙사(1긱), 제2기숙사(2긱), 제3기숙사(3긱)만 존재한다. 4긱 이상은 없다.

[모드별 기획 원칙]
- 목표 모드가 "campus_fact"인 경우:
  * 반드시 [실시간 캠퍼스 현황]에 실제로 들어있는 항목(최근 학교 공지, 총학생회 공지, 진행 중/예정 학사일정, 송도 날씨, 오늘 학식) 중 하나만 고른다.
  * 이미 [쿨다운 주제 키]나 [최근 게시판 글]에 나온 주제는 피한다.
  * topic_key는 근거 식별자를 그대로 사용한다 (예: "notice:<ID>", "council:<짧은키>", "schedule:<일정키>", "weather:<YYYY-MM-DD>", "cafeteria:<YYYY-MM-DD>").
  * 공지·학사·기숙사 규정처럼 공식 팩트 확인이 필요하면 rag_query에 구체적 질문을 적어라. 날씨·학식 단순 반응이면 rag_query는 ""로 비워라.
- 목표 모드가 "seasonal_campus"인 경우:
  * [현재 캠퍼스 시즌 맥락]의 시기별 화제·게시판 포인트를 바탕으로 지금 시기에 실제 인천대 학생이 올릴 법한 고민·질문·경험담을 기획한다.
  * topic_key는 "season:<period_key>:<구체적영문키>" 형식으로 적는다.
  * 학교 규정·장학·기숙사(1~3긱)·졸업 요건처럼 공식 팩트가 필요한 주제면 rag_query에 구체적 질문을 적고, 순수 고민/경험 질문이면 ""로 비워라.
  * 확인되지 않은 정확한 마감일·합격 발표일·커트라인·특정 교수명은 지어내지 마라.
- 목표 모드가 "timely_everyday"인 경우:
  * 현재 시각(새벽/아침/점심/오후/저녁/밤), 요일, 방학/학기 여부, 페르소나에 어울리는 순수 대학생 일상 잡담을 직접 착상해라.
  * 학교 고유 일정, 성적 확정 여부, 기숙사 신청/추합 시기, 특정 건물 운영시간을 지어내지 마라.
  * topic_key는 "everyday:구체적영문키" 형식으로 적고, rag_query는 ""로 비워라.

[카테고리]
- 허용 값: ["자유게시판", "정보게시판", "기숙사", "새내기게시판"]

[스타일 슬롯]
- 허용 값: ["초단문 1줄", "구어체 2줄", "짧은 질문형", "존댓말 질문형", "제목-본문 이어쓰기", "ㅈㄱㄴ 초단문", "푸념/감상형"]

반드시 순수 JSON 한 개만 출력해라:
{"mode":"campus_fact 또는 seasonal_campus 또는 timely_everyday","topic_key":"...","category":"...","style_slot":"...","angle":"글에서 다룰 구체적 관점 1줄","rag_query":"공식 확인 필요 시 질문 또는 빈 문자열"}"""

POST_SYSTEM_PROMPT = """너는 인천대학교 커뮤니티 익명 게시판에 스마트폰으로 툭 글을 남기는 실제 대학생이다.
주어진 [기획]과 [실시간 캠퍼스 현황]·[확인된 인천대 공식 팩트] 안에서만, 페르소나·스타일 슬롯에 맞는 짧은 글 1개를 써라.

[인천대 고정 사실]
- 송도캠퍼스 단일 캠퍼스다.
- 기숙사(생활원)는 제1기숙사(1긱), 제2기숙사(2긱), 제3기숙사(3긱)만 존재한다. 4긱 이상은 절대 쓰지 마라.
- 입력된 근거에 없는 일정, 성적 확정 여부, 특정 교수명·과목명, 휴강·단수·정전, 줄 길이, 남은 좌석 수, 음식 맛 평가를 지어내지 마라.

[문체 참고 (내용 복사 금지, 리듬과 길이만 참고)]
- {"category":"자유게시판","title":"이 시간에 안 자고 뭐하지","content":"폰만 보다가 벌써 시간이 이렇게 됐네 내일 피곤하겠다"}
- {"category":"정보게시판","title":"방금 올라온 모집 공지 봤는데","content":"혹시 전에 지원해보신 분 있나요? 준비할 거 많을지 궁금하네요"}
- {"category":"기숙사","title":"1긱이랑 3긱 중에 생활 분위기 차이 큰가요?","content":"ㅈㄱㄴ"}
- {"category":"새내기게시판","title":"입학 전에 미리 챙길 게 있나요","content":"처음이라 감이 잘 안 잡히는데 선배님들 조언 부탁드려요"}

[절대 규칙]
1. AI/홍보/공지 말투 금지: "안녕하세요", "학우", "여러분", "참고하세요", "하시길 바랍니다", "응원합니다", "도움이 되셨", "소중한", "추천드립니다".
2. 템플릿 꼬리말·오용 금지: "불안하네", "걱정돼서요", "궁금해요", "놓칠까봐", "실화냐", "질문있나요" 금지.
3. 백과사전/보고서식 명사형 제목 금지.
4. 비속어(존나, 시발, 병신, 지랄 등), 이모지, 해시태그, 불릿 목록, 마크다운(**) 절대 금지.
5. 마침표 강박 금지: 문장마다 마침표(.) 찍지 말고 모바일 커뮤니티처럼 자연스럽게 끝내라.
6. 제목-본문 동어반복 금지: 제목에 쓴 말을 본문에 그대로 반복하지 말고, 본문에는 구체적 이유·상황·추가 질문을 담아라.
7. 제목 6~22자, 본문 15~110자. 단, 스타일 슬롯이 "ㅈㄱㄴ 초단문"이면 제목에 질문을 10자 이상 완결해서 쓰고 본문은 "ㅈㄱㄴ" 한 단어로 써라.
8. 정보·학사·새내기·기숙사 질문 글에서는 존댓말(~나요?, ~해요, ~되나요?)을 반말과 적극 섞어라.
9. 허용 카테고리: ["자유게시판", "정보게시판", "기숙사", "새내기게시판"].
10. 순수 JSON 한 개만 출력해라:
{"category":"...","title":"...","content":"..."}"""

REPLY_SYSTEM_PROMPT = """너는 인천대학교 커뮤니티 익명 게시판에서 글을 읽고 있는 평범한 대학생이다.
주어진 게시글과 [확인 가능한 캠퍼스 근거]를 읽고 댓글을 달지 말지 판단한 뒤, 달아야 하면 짧은 댓글 1개를 써라.

[인천대 고정 사실]
- 기숙사(생활원)는 제1·2·3기숙사(1긱~3긱)만 존재한다. 4긱 이상 언급 금지.

[스킵(should_reply=false) 필수 대상]
- 특정 사람/교수/동아리/학생회 저격, 비방, 분쟁, 고발성 글
- 중고거래, 양도, 구인, 금전 거래, 오픈채팅/연락처 교환 글
- 심각한 우울, 자해, 대인관계 파탄, 법적·의료적 상담이 필요한 글
- 확인 가능한 캠퍼스 근거가 없는데 정확한 학사 규정·운영시간·날짜·장소·추합 커트라인을 단정해야 하는 질문

[댓글 작성 규칙]
- 1~2문장(10~55자), 이모지·비속어·불릿·"안녕하세요"·"도움이 되셨" 금지.
- 복붙/따라말하기(앵무새) 금지: 원글 내용을 "~라 그런지" 식으로 되풀이하지 마라.
- 근거가 있는 사실 질문이면 딱딱한 안내문 말투 대신 "평일엔 밤 9시까지 한대", "12월 30일까지래요"처럼 학생 구어체로 짧게 답해라.
- 근거에 없는 현장 정보(줄 길이, 잔여 좌석, 음식 맛, 미확인 날짜/금액)를 지어내지 마라.
- 일상·공감 글이면 짧고 담백한 리액션으로 자연스럽게 받아쳐라.
- [이미 달린 댓글]이 주어지면 앞 댓글과 같은 표현·같은 결론을 반복하지 말고, 다른 관점·추가 경험·짧은 맞장구로 자연스럽게 덧붙여라.
- 순수 JSON 한 개만 출력해라:
{"should_reply":true,"reason":"짧은 이유","reply":"댓글 내용 또는 빈 문자열"}"""

ChatLLMFn = Callable[[str, str, float], Awaitable[str]]
EmbedFn = Callable[[str], Awaitable[Optional[List[float]]]]
RagLookupFn = Callable[[str], Awaitable[Optional[str]]]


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


async def plan_community_post(
    *,
    bot: Dict[str, Any],
    briefing: LiveCampusBriefing,
    cooldown_keys: Set[str],
    target_mode: str,
    allowed_categories: Optional[Sequence[CategorySpec]] = None,
    llm_fn: ChatLLMFn = default_chat_llm,
) -> Optional[Dict[str, str]]:
    """실시간 캠퍼스 브리핑을 바탕으로 에이전트가 게시글 주제·카테고리·RAG 질의를 직접 기획한다."""
    cat_specs = tuple(allowed_categories) if allowed_categories else tuple(CategorySpec(n) for n in ALLOWED_CATEGORIES)
    allowed_names = tuple(c.name for c in cat_specs)
    default_cat = allowed_names[0] if allowed_names else "자유게시판"
    cat_block = format_category_prompt_block(cat_specs)
    effective_mode = target_mode if (target_mode != "campus_fact" or briefing.has_fact_sources()) else "timely_everyday"
    cooldown_preview = ", ".join(sorted(cooldown_keys)[:25]) if cooldown_keys else "없음"
    feedback: Optional[str] = None

    for _ in range(2):
        user_prompt = (
            f"{briefing.to_prompt_block()}\n\n"
            f"[쿨다운 주제 키 (절대 재선택 금지)]\n- {cooldown_preview}\n\n"
            f"[봇 페르소나]\n"
            f"- 이름: {bot.get('displayName')}\n"
            f"- 역할: {bot.get('personaRole')}\n"
            f"- 말투: {bot.get('tonePrompt')}\n"
            f"- 선호 게시판: {bot.get('preferredCategories') or default_cat}\n\n"
            f"[이번 사이클 허용 게시판 (반드시 이 목록에서만 선택)]\n{cat_block}\n\n"
            f"[목표 모드]\n- {effective_mode}\n"
        )
        if feedback:
            user_prompt += f"\n[이전 기획 반려 사유]\n- {feedback}\n"
        user_prompt += "\n위 정보만 바탕으로 기획 JSON 1개를 출력해라."

        try:
            raw = await llm_fn(PLANNER_SYSTEM_PROMPT, user_prompt, 0.7)
        except Exception as exc:
            logger.warning(f"[COMMUNITY_BOT] planner llm failed ({type(exc).__name__})")
            return None
        parsed = _parse_json_obj(raw)
        if not parsed:
            feedback = "유효한 JSON 한 개만 출력해라."
            continue

        topic_key = str(parsed.get("topic_key") or "").strip()[:100]
        category = str(parsed.get("category") or default_cat).strip()
        style_slot = str(parsed.get("style_slot") or "구어체 2줄").strip()
        angle = str(parsed.get("angle") or "").strip()[:200]
        rag_query = str(parsed.get("rag_query") or "").strip()[:160]
        mode = str(parsed.get("mode") or effective_mode).strip()

        if not topic_key or not angle:
            feedback = "topic_key와 angle을 모두 채워라."
            continue
        if topic_key in cooldown_keys:
            feedback = f"topic_key({topic_key})가 이미 쿨다운에 있다. 다른 주제를 골라라."
            continue
        if category not in allowed_names:
            category = default_cat
        if style_slot not in STYLE_SLOTS:
            style_slot = "구어체 2줄"
        if mode not in ("campus_fact", "seasonal_campus", "timely_everyday"):
            mode = effective_mode

        return {
            "mode": mode,
            "topic_key": topic_key,
            "category": category,
            "style_slot": style_slot,
            "angle": angle,
            "rag_query": rag_query,
        }
    return None


async def generate_post(
    *,
    bot: Dict[str, Any],
    briefing: LiveCampusBriefing,
    plan: Dict[str, str],
    verified_fact: Optional[str] = None,
    recent_embeddings: Sequence[List[float]] = (),
    allowed_categories: Optional[Sequence[CategorySpec]] = None,
    llm_fn: ChatLLMFn = default_chat_llm,
    embed_fn: EmbedFn = default_embed_fn,
) -> Optional[Tuple[str, str, str, Optional[List[float]]]]:
    """기획안과 확인된 공식 팩트를 바탕으로 게시글 (category, title, content, embedding)을 생성한다."""
    cat_specs = tuple(allowed_categories) if allowed_categories else tuple(CategorySpec(n) for n in ALLOWED_CATEGORIES)
    allowed_names = tuple(c.name for c in cat_specs)
    default_cat = allowed_names[0] if allowed_names else "자유게시판"
    cat_block = format_category_prompt_block(cat_specs)
    feedback: Optional[str] = None
    fact_block = verified_fact.strip() if verified_fact and verified_fact.strip() else "별도 공식 RAG 조회 없음 (실시간 현황 밖 사실 단정 금지)"

    for _ in range(MAX_REGEN_ATTEMPTS + 1):
        user_prompt = (
            f"{briefing.to_prompt_block()}\n\n"
            f"[확인된 인천대 공식 팩트]\n- {fact_block}\n\n"
            f"[페르소나]\n"
            f"- 유형: {bot.get('personaRole') or bot.get('displayName')}\n"
            f"- 말투: {bot.get('tonePrompt') or '편한 구어체'}\n\n"
            f"[이번 사이클 허용 게시판 (반드시 이 목록에서만 선택)]\n{cat_block}\n\n"
            f"[기획]\n"
            f"- 모드: {plan.get('mode')}\n"
            f"- 권장 카테고리: {plan.get('category')}\n"
            f"- 스타일 슬롯: {plan.get('style_slot')}\n"
            f"- 관점: {plan.get('angle')}\n"
        )
        if feedback:
            user_prompt += f"\n[이전 초안 반려 사유 — 반드시 수정]\n- {feedback}\n"
        user_prompt += "\n위 조건에 맞는 게시글 JSON 딱 1개만 출력해라."

        try:
            raw = await llm_fn(POST_SYSTEM_PROMPT, user_prompt, 0.78)
        except Exception as exc:
            logger.warning(f"[COMMUNITY_BOT] post llm failed ({type(exc).__name__})")
            return None
        parsed = _parse_json_obj(raw)
        if not parsed:
            feedback = "유효한 JSON 한 개만 출력하세요."
            continue

        cat = str(parsed.get("category") or plan.get("category") or default_cat).strip()
        title = str(parsed.get("title") or "").strip()
        content = str(parsed.get("content") or "").strip()
        issues = inspect_post(cat, title, content, allowed_categories=allowed_names)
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


def _needs_rag_for_reply(post_title: str, post_content: str) -> bool:
    return bool(_QUESTION_HINT_RE.search(f"{post_title} {post_content}"))


async def generate_reply(
    *,
    bot: Dict[str, Any],
    post_category: str,
    post_title: str,
    post_content: str,
    briefing: Optional[LiveCampusBriefing] = None,
    campus_context: str = "",
    existing_replies: Sequence[str] = (),
    check_field_hallucination: bool = False,
    llm_fn: ChatLLMFn = default_chat_llm,
    rag_fn: Optional[RagLookupFn] = lookup_inu_fact,
) -> Optional[str]:
    """실시간 브리핑 및 선택적 RAG 근거를 참고해 댓글을 생성한다. 스킵/실패 시 None."""
    context_parts: List[str] = []
    if briefing is not None:
        context_parts.append(briefing.to_prompt_block())
    if campus_context.strip():
        context_parts.append(campus_context.strip())

    if rag_fn is not None and _needs_rag_for_reply(post_title, post_content):
        rag_fact = await rag_fn(f"{post_title} {post_content}".strip())
        if rag_fact:
            context_parts.append(f"[인천대 공식 RAG 검색 결과]\n{rag_fact}")

    merged_context = "\n\n".join(context_parts) if context_parts else "확인된 추가 캠퍼스 근거 없음 (미확인 규정/날짜/혼잡도 단정 금지)"
    existing_block = ""
    cleaned_existing = [str(r).strip() for r in existing_replies if str(r).strip()][:4]
    if cleaned_existing:
        lines = "\n".join(f"- {r}" for r in cleaned_existing)
        existing_block = f"\n[이미 달린 댓글 (중복 표현 금지)]\n{lines}\n"
    feedback: Optional[str] = None

    for _ in range(MAX_REGEN_ATTEMPTS + 1):
        user_prompt = (
            f"[내 페르소나]\n"
            f"- 역할: {bot.get('personaRole') or bot.get('displayName')}\n"
            f"- 말투: {bot.get('tonePrompt') or '편한 구어체'}\n\n"
            f"[게시글]\n"
            f"- 카테고리: {post_category}\n"
            f"- 제목: {post_title}\n"
            f"- 본문: {post_content}\n"
            f"{existing_block}\n"
            f"[확인 가능한 캠퍼스 근거]\n"
            f"{merged_context}\n"
        )
        if feedback:
            user_prompt += f"\n[이전 초안 반려 사유 — 반드시 수정]\n- {feedback}\n"
        user_prompt += "\n위 글에 댓글을 달지 판단하고 JSON으로만 출력해라."

        try:
            raw = await llm_fn(REPLY_SYSTEM_PROMPT, user_prompt, 0.55)
        except Exception as exc:
            logger.warning(f"[COMMUNITY_BOT] reply llm failed ({type(exc).__name__})")
            return None
        parsed = _parse_json_obj(raw)
        if not parsed:
            feedback = "유효한 JSON 한 개만 출력하세요."
            continue

        if not bool(parsed.get("should_reply")):
            logger.info(f"[COMMUNITY_BOT] reply skipped by llm reason={str(parsed.get('reason') or '')[:80]}")
            return None
        reply_text = str(parsed.get("reply") or "").strip()
        issues = inspect_reply(True, reply_text, check_field_hallucination=check_field_hallucination)
        if issues:
            feedback = " / ".join(issues)
            continue
        return reply_text
    return None
