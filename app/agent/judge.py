"""
근거 대조 판정: 운영 에피소드의 답이 그 턴에 찾은 근거와 맞는지 따로 판정한다(개선 배치가 쓴다).

답을 쓴 호출과 분리된 짧은 호출이고, 판정 모델은 JUDGE_MODEL로 바꿀 수 있다(기본은 같은 모델).
판정은 '근거에 비춰 맞는가'만 본다. 근거 자체가 틀렸거나 낡았는지는 모른다. 그건 👎와 평가 채점이 잡는다.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Optional

from app.llm.client import llm_client

JUDGE_SYSTEM = """당신은 인천대학교 학생 도우미 챗봇의 답변을 채점합니다. 학생 질문, 챗봇이 이번에 도구로 찾은 근거, 챗봇의 최종 답이 주어집니다.
근거만 기준으로 판단하세요. 당신이 따로 아는 학교 정보로 판단하지 마세요.
근거는 길이 제한으로 잘릴 수 있습니다("…(이하 생략)"이나 문장이 끊긴 곳). 답의 내용이 잘린 부분에 있었을 수 있으면 FAIL로 치지 말고,
근거에 남은 부분과 어긋나는 내용만 FAIL로 판단하세요. 그 판단이 답의 핵심을 좌우하면 UNSURE를 쓰세요.

판정:
- PASS: 질문에 직접 답했고, 답의 숫자·날짜·조건·절차·장소가 모두 근거에 있다.
- FAIL: 근거에 없는 숫자·날짜·조건·절차를 지어냈거나, 근거와 다르게 말했거나, 근거에 답이 있는데 "없다/모르겠다"고 했거나, 질문에 답하지 않았다.
- UNSURE: 근거가 잘려 있어 판단할 수 없다.

원인(FAIL일 때):
- evidence_missing: 근거에 질문의 답이 없다(검색·탐색이 맞는 자료를 못 찾았거나 학교 자료에 없다).
- answer: 근거에는 답이 있는데 답을 잘못 썼다(지어냄·누락·왜곡).
- none: PASS 또는 UNSURE.

JSON 하나만 출력하세요: {"verdict": "PASS|FAIL|UNSURE", "cause": "evidence_missing|answer|none", "unsupported": ["근거에 없는 내용", ...], "reason": "한두 문장"}"""

_JSON_RE = re.compile(r"\{.*\}", re.S)


def build_judge_messages(question: str, evidence: str, answer: str) -> list:
    return [
        {"role": "system", "content": JUDGE_SYSTEM},
        {"role": "user", "content": f"[학생 질문]\n{question}\n\n[찾은 근거]\n{evidence or '(없음)'}\n\n[챗봇 답]\n{answer}"},
    ]


def parse_verdict(text: str) -> Optional[Dict[str, Any]]:
    m = _JSON_RE.search(text or "")
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except Exception:
        return None
    verdict = str(data.get("verdict") or "").upper()
    if verdict not in ("PASS", "FAIL", "UNSURE"):
        return None
    cause = str(data.get("cause") or "none")
    if cause not in ("evidence_missing", "answer", "none"):
        cause = "none"
    unsupported = [str(x)[:200] for x in (data.get("unsupported") or []) if x][:5]
    return {"verdict": verdict, "cause": cause if verdict == "FAIL" else "none",
            "unsupported": unsupported, "reason": str(data.get("reason") or "")[:300]}


async def judge_answer(question: str, evidence: str, answer: str) -> Optional[Dict[str, Any]]:
    chunks = []
    async for tok in llm_client.stream_chat(
        messages=build_judge_messages(question, evidence, answer),
        model=os.getenv("JUDGE_MODEL") or None, temperature=0.0, max_tokens=600,
    ):
        chunks.append(tok)
    return parse_verdict("".join(chunks))
