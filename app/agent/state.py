"""
Agent Task 상태 모델
"""
from typing import Any, Dict, List, Literal, Optional
import time
from uuid import uuid4

from app.core.auth_token import TOKEN_KEYS
from pydantic import BaseModel, Field

from app.llm.schemas import PlanItemPayload

TaskStatus = Literal[
    "running",
    "awaiting_user",          # ask_user 응답 대기
    "awaiting_confirmation",  # request_confirmation 승인 대기
    "awaiting_action",        # 단말기(확장/앱) 클라이언트 액션 결과 대기
    "completed",
    "failed",
]

InterruptKind = Literal["user_input", "confirmation", "client_action"]

# 상태 → 해당 상태에서 기다리는 인터럽트 종류
AWAITING_STATUS_BY_KIND: Dict[str, TaskStatus] = {
    "user_input": "awaiting_user",
    "confirmation": "awaiting_confirmation",
    "client_action": "awaiting_action",
}

# client_context에서 서버 저장소에 절대 남기지 않을 키 (요청마다 헤더로 다시 받음)
SECRET_CONTEXT_KEYS = set(TOKEN_KEYS)


def new_task_id() -> str:
    # 추측 불가능한 전체 길이 UUID (task_id 자체가 접근 키 역할)
    return f"task_{uuid4().hex}"


def strip_secrets(ctx: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return {k: v for k, v in (ctx or {}).items() if k not in SECRET_CONTEXT_KEYS}


class PendingInterrupt(BaseModel):
    kind: InterruptKind
    tool_call_id: str
    tool_name: str
    payload: Dict[str, Any] = Field(default_factory=dict)


class AgentTask(BaseModel):
    task_id: str = Field(default_factory=new_task_id)
    status: TaskStatus = "running"
    client: str = "WEB"
    client_context: Dict[str, Any] = Field(default_factory=dict)
    # LLM 대화 기록 (system 프롬프트 제외). OpenAI chat 메시지 형식.
    messages: List[Dict[str, Any]] = Field(default_factory=list)
    plan: List[PlanItemPayload] = Field(default_factory=list)
    pending: Optional[PendingInterrupt] = None
    # 사용자가 승인한 변경 작업 서명 (tool_name + 정규화된 인자)
    approved_signatures: List[str] = Field(default_factory=list)
    # 작업 중 한 번이라도 쓴 도메인 도구 → 다음 스텝에서도 계속 노출
    pinned_tools: List[str] = Field(default_factory=list)
    # 에이전트 브라우저 상태 (현재 페이지, 요소 번호, 방문 기록). app/agent/browser 참고
    browser: Dict[str, Any] = Field(default_factory=dict)
    # 이번 턴의 브라우저 조작 이력 (Playbook 추출용, 입력값 제외)
    browser_trace: List[Dict[str, Any]] = Field(default_factory=list)
    # 이번 턴 프롬프트에 힌트로 주입된 Playbook ID 목록
    injected_playbooks: List[str] = Field(default_factory=list)
    # 출처 단계(source_tiers.py): {"turn", "kind", "stage": fast|canonical, "offered", "accepted_offer"}
    source_tier: Dict[str, Any] = Field(default_factory=dict)
    # 이번 턴 기록용 메타(시작 시각, 검토 전 초안 길이, 반복 방지 작동 여부, 힌트로 준 경로 ID). episodes.py 참고
    turn_meta: Dict[str, Any] = Field(default_factory=dict)
    # 사용자가 승인 카드를 거절한 사용자 턴 번호 → 그 턴의 계획은 완료로 표시하지 않는다
    declined_turn: Optional[int] = None
    # 사용자가 거절한 작업 원장: [{"turn": int, "tool": str, "sig": str}]
    rejected_calls: List[Dict[str, Any]] = Field(default_factory=list)
    # 이번 턴에 승인 후 실제 실행까지 성공한 변경 작업의 사용자 턴 번호
    approved_mutations_turn: Optional[int] = None
    step_count: int = 0
    turn_count: int = 0
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)

    def latest_user_message(self) -> str:
        for msg in reversed(self.messages):
            if msg.get("role") == "user" and isinstance(msg.get("content"), str):
                return msg["content"]
        return ""

    def public_view(self) -> Dict[str, Any]:
        """클라이언트에 돌려줄 수 있는 요약 (대화 원문/개인 데이터 제외)."""
        return {
            "task_id": self.task_id,
            "status": self.status,
            "plan": [p.model_dump() for p in self.plan],
            "pending": (
                {"kind": self.pending.kind, "tool_name": self.pending.tool_name, "payload": self.pending.payload}
                if self.pending
                else None
            ),
            "browser_url": self.browser.get("url"),
            "step_count": self.step_count,
            "turn_count": self.turn_count,
            "updated_at": self.updated_at,
        }
