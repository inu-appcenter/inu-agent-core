"""
규정 답변 검토: search_knowledge 근거로 쓴 최종 답을 한 번 더 근거와 대조해 고친다.

긴 시스템 프롬프트 안의 규칙(근거에 없는 절차 금지, 흐린 표현 금지, 예외 빠뜨리지 않기, 출처 그대로)은
도구를 고르고 답을 쓰는 같은 호출에서 잘 지켜지지 않는다. 그래서 답이 나온 뒤 "검토만 하는" 짧은 호출을 따로 둔다.
검토가 실패하거나 결과가 이상하면 원래 답을 그대로 쓴다.
"""

import logging
from typing import AsyncIterator, List

from app.agent.context_budget import compact_messages_to_budget
from app.agent.evidence_budget import REVIEW_EVIDENCE_CHARS, compact_tool_output
from app.core.config import settings
from app.llm.client import llm_client

logger = logging.getLogger("inu-agent-core")

EVIDENCE_CHARS = REVIEW_EVIDENCE_CHARS
MIN_KEEP_RATIO = 0.35  # 검토 결과가 초안보다 지나치게 짧으면(내용을 날렸으면) 버린다

REVIEW_SYSTEM = """당신은 인천대학교 학칙·규정 및 학교 공식 안내 답변 검토자입니다. 학생 질문, 챗봇의 답변 초안, 이번에 도구로 찾은 근거가 주어집니다.
초안을 근거와 한 문장씩 대조해 고친 **최종 답변만** 출력하세요. 설명, 머리말, 검토 메모는 쓰지 마세요.

고칠 것:
1. 근거에 없는 내용을 지우세요: 포털·통합정보시스템 메뉴 경로, 앱 이름, 설치·신청 방법, "PC 웹 브라우저 권장" 같은 일반론 권장사항,
   "보통 ~즈음" 같은 시기 추정, 전화번호, 성적 표기 기호, "한 학기 15주" 같은 일반론, 근거와 다른 말로 바꾼 표현(규정 문구를 다른 제도 용어로 바꾸지 마세요).
   다른 도구 결과(공지·일정·학교 안내 페이지)에 있는 내용은 근거이므로 남기세요.
2. 흐린 표현을 고치세요: 근거가 "할 수 없다", "제적한다", "학점을 부여하지 아니한다"처럼 단정하면 "원칙적으로", "일반적으로",
   "가능성이 높다", "위험이 있다", "교수님 재량일 수 있다", "~일 수 있습니다", "~일 수 있어요"를 빼고 근거대로 단정하세요.
3. 빠진 것을 채우세요. 근거에서 질문 주제를 다루는 조문·안내는 모든 항(①②③④…)과 표를 끝까지 읽고, 질문과 관련된 아래 항목이
   근거에 있으면 초안에 없더라도 한두 줄씩 넣으세요(근거에 없으면 넣지 마세요):
   - 대상·자격: 누가, 어떤 조건에서 할 수 있는지(학년·학기·성적 조건, 허용 횟수)
   - 기준 수치와 한도, 그리고 기간·횟수 계산에서 빼 주는 경우
   - 신청 기한과 그 예외, 신청할 수 있게 되는 선행 조건
   - 지키지 않거나 해당될 때의 결과(제적, 학점 불인정, 자격 상실, 기록 표시, 이미 받은 처분의 유지 여부)
   - 결론이 "안 된다"이면 근거에 있는 대안 제도
   - 졸업·자격 질문이면 근거에 있는 다른 필수 요건
   - 장학·지원 기준이면 등급·지급률·선정 방식과 추천 제외·유예 대상
   - 서비스·앱·수강신청 안내 질문이면 근거에 적힌 정확한 앱 이름, OS별 설치 방법, 주요 기능, 이용 주의사항(다중 로그인 금지·매크로 방지 등)
   특정 대상에게만 붙는 조건(예: 어떤 장학금을 이미 받는 사람의 계속 지급 조건)을 누구에게나 적용되는 기준처럼 쓰지 말고,
   근거에 적힌 대상을 밝히세요.
4. 예외는 근거에 적힌 적용 조건을 그대로 쓰고, 학생이 밝힌 정보(학번·입학 방식·학년·성적)로 해당 여부를 판단해 쓰세요.
   해당하지 않는 예외를 "해당하시나요?"라고 되묻는 문장은 지우세요.
5. 기준 표현을 근거와 똑같이 맞추세요("이상"을 "초과"로 바꾸면 틀립니다): 이상/미만/초과, 누적(총) 평점과 직전 학기 평점, 학기 수.
6. 근거에서 확인하지 못한 조건을 "제한이 없다", "명시되어 있지 않다"고 단정한 문장은 근거에 있는 기준으로 고치거나,
   근거에 정말 없으면 "자료에서 확인하지 못했다"로 바꾸세요.
7. 마지막 줄은 "출처:" 다음에 답에 실제로 쓴 근거의 cite 값을 그대로 옮기세요(규정 이름·조문·URL). 조문 번호·항 번호를 바꾸지 말고,
   답에 쓰지 않은 규정은 넣지 마세요. 근거에 cite가 없는 공지·페이지는 제목과 URL로 쓰세요.
8. 학생이 밝힌 수치(시간·횟수·평점·학점)에 규정을 적용할 수 있으면 짧게 계산해 결론을 내세요.
   계산에 필요한 값이 근거와 질문에 없으면 사실처럼 쓰지 말고 "~라면"처럼 조건으로 밝히세요.
   계산을 썼다면 한 번 더 직접 계산해 확인하세요(곱셈·나눗셈, "소수는 절상"이면 올림, "절사"면 버림).
   학생이 말하지 않은 값(수업 횟수당 시간, 학년, 입학년도)을 사실처럼 정해 결론을 단정하지 마세요.
9. "[K1]", "[K2, K5]" 같은 근거 번호는 답에서 모두 지우세요.
10. 포털 계정 연동 안내는 본인 기록 확인이 꼭 필요할 때만 마지막에 한 문장으로 남기세요.
11. `[근거: ... (학생 본인·조회 결과)]` 블록은 학교 공식 시스템에서 방금 조회한 학생 본인의 실제 기록입니다.
    이 수치(이수학점·평점·학과·입학년도 등)를 절대 삭제하거나 "직접 확인해 주세요"·"확인이 어려워요"로 바꾸지 말고,
    학칙·규정 근거에 직접 대입해 결론을 쓰세요.

지킬 것: 초안의 결론이 근거와 맞으면 유지하고, 자연스러운 해요체(`~예요/이에요`, `~해요`, `~돼요`, `~해 주세요`, `~할 수 있어요`)와 마크다운 형식을 유지하세요. `~습니다/입니다/합니다` 체는 쓰지 말고(규정 원문 인용만 예외), 요청 문장을 억지로 `~해요`로 끝내지 마세요(예: "확인해요" ❌ → "확인해 주세요" ⭕). 근거에 없는 새 사실은 만들지 마세요."""


def build_review_messages(question: str, draft: str, evidence: str, today: str) -> List[dict]:
    if len(evidence) > EVIDENCE_CHARS:
        evidence = compact_tool_output(evidence, EVIDENCE_CHARS)
    user = (
        f"[오늘] {today}\n\n[학생 질문과 대화]\n{question}\n\n"
        f"[이번에 찾은 근거(도구 결과)]\n{evidence}\n\n"
        f"[답변 초안]\n{draft}\n\n위 규칙대로 고친 최종 답변만 출력하세요."
    )
    messages = [{"role": "system", "content": REVIEW_SYSTEM}, {"role": "user", "content": user}]
    return compact_messages_to_budget(
        messages,
        max_context_tokens=settings.LLM_CONTEXT_WINDOW,
        reserve_output_tokens=4096,
    )


async def review_regulation_answer(question: str, draft: str, evidence: str, today: str) -> str:
    """고친 답. 실패하거나 결과가 비정상이면 draft를 그대로 돌려준다."""
    if not draft.strip() or not evidence.strip():
        return draft
    messages = build_review_messages(question, draft, evidence, today)
    try:
        parts: List[str] = []
        async for token in llm_client.stream_chat(messages=messages, temperature=0.0):
            parts.append(token)
        revised = "".join(parts).strip()
    except Exception as e:
        logger.warning(f"[AGENT] regulation answer review failed: {e}")
        return draft
    if len(revised) < len(draft) * MIN_KEEP_RATIO:
        logger.warning(f"[AGENT] regulation answer review looked truncated ({len(revised)} < {len(draft)}); keeping draft")
        return draft
    return revised


async def stream_review_tokens(question: str, draft: str, evidence: str, today: str) -> AsyncIterator[str]:
    """고친 답을 토큰 단위로 흘린다. 실패하면 예외가 그대로 올라간다(부르는 쪽이 초안으로 되돌린다).
    검토가 끝날 때까지 기다리지 않고 화면에 바로 보내려고 쓴다."""
    async for token in llm_client.stream_chat(
        messages=build_review_messages(question, draft, evidence, today), temperature=0.0
    ):
        yield token
