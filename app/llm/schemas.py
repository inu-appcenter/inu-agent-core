"""
Data schemas and Pydantic models for LLM, Agent Protocols, and Server-Driven UI Cards
"""
from typing import List, Dict, Any, Optional, Literal, Union
from pydantic import BaseModel, Field


# -----------------------------------------------------------------------------
# 1. Chat & Stream Models
# -----------------------------------------------------------------------------

class ChatMessage(BaseModel):
    role: Literal["user", "assistant", "tool"]
    content: str = Field(..., max_length=16000)
    name: Optional[str] = None
    tool_call_id: Optional[str] = None


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000, description="User prompt or query")
    history: List[ChatMessage] = Field(default_factory=list, max_length=30, description="Recent conversation history")
    session_id: Optional[str] = Field(default=None, max_length=128, description="Client chat session ID for multi-turn callbacks")
    client: Literal["INTIP", "UNIDORM", "WEB"] = Field(default="INTIP", description="Originating client platform")
    client_context: Optional[Dict[str, Any]] = Field(
        default=None,
        alias="clientContext",
        description="Client device context (e.g. linked accounts)",
    )

    model_config = {
        "populate_by_name": True,
        "extra": "ignore",
    }


# -----------------------------------------------------------------------------
# 2. Client Action Protocols (Coocon-style On-Device Scraping/Execution)
# -----------------------------------------------------------------------------

class ClientActionRequest(BaseModel):
    url: str
    method: Literal["GET", "POST", "PUT", "DELETE", "PATCH"] = "GET"
    headers: Optional[Dict[str, str]] = None
    params: Optional[Dict[str, Any]] = None
    body: Optional[Any] = None


class ClientActionInstruction(BaseModel):
    action_id: str
    session_id: Optional[str] = None
    auth_domain: Literal["LIBRARY", "PORTAL", "LMS", "DORM", "STARINU", "NONE"]
    protocol: Literal["HTTP_REST", "NEXACRO_SSV", "BROWSER_SNAPSHOT", "BROWSER_ACTION"] = "HTTP_REST"
    action_type: Literal["QUERY", "MUTATION", "DOWNLOAD", "BROWSE"] = "QUERY"
    requires_confirmation: bool = False
    confirmation_message: Optional[str] = None
    browse_goal: Optional[str] = None
    # 서버 측 request_confirmation 단계에서 사용자가 이미 승인한 변경 작업이면 True (클라이언트 재확인 생략용)
    user_confirmed: bool = False
    request: ClientActionRequest
    extraction_rules: Optional[Dict[str, Any]] = None
    download_metadata: Optional[Dict[str, str]] = None


class ClientActionResult(BaseModel):
    action_id: str
    session_id: Optional[str] = None
    success: bool
    status_code: Optional[int] = None
    data: Optional[Any] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None


class ChatActionCallbackRequest(BaseModel):
    action_id: str
    session_id: Optional[str] = None
    success: bool
    data: Optional[Any] = None
    error_message: Optional[str] = None
    error_code: Optional[str] = None
    original_message: Optional[str] = Field(default="", description="Original user prompt to complete ReAct synthesis")
    client: Literal["INTIP", "UNIDORM", "WEB"] = Field(default="INTIP", description="Client tenant")
    client_context: Optional[Dict[str, Any]] = Field(default=None, alias="clientContext")
    history: List[ChatMessage] = Field(default_factory=list, description="Conversation history")

    model_config = {
        "populate_by_name": True,
        "extra": "ignore",
    }


# -----------------------------------------------------------------------------
# 3. Server-Driven UI (SDUI) 4 Universal Card Templates
# -----------------------------------------------------------------------------

class CardBadge(BaseModel):
    text: str
    theme: Literal["primary", "success", "warning", "danger", "neutral"] = "neutral"


class MetricCardItem(BaseModel):
    label: str
    value: str
    highlight: bool = False


class MetricCard(BaseModel):
    card_type: Literal["METRIC_CARD"] = "METRIC_CARD"
    title: str
    badge: Optional[CardBadge] = None
    main_metric: Optional[MetricCardItem] = None
    sub_details: List[MetricCardItem] = Field(default_factory=list)
    action_link: Optional[Dict[str, str]] = None


class StatusCard(BaseModel):
    card_type: Literal["STATUS_CARD"] = "STATUS_CARD"
    title: str
    status: str
    progress_percent: Optional[int] = None
    time_remaining: Optional[str] = None
    primary_action_label: Optional[str] = None
    action_id: Optional[str] = None


class ListItem(BaseModel):
    title: str
    subtitle: Optional[str] = None
    tag: Optional[str] = None
    link: Optional[str] = None


class ListCard(BaseModel):
    card_type: Literal["LIST_CARD"] = "LIST_CARD"
    title: str
    items: List[ListItem] = Field(default_factory=list)
    footer_text: Optional[str] = None


class ActionCard(BaseModel):
    card_type: Literal["ACTION_CARD"] = "ACTION_CARD"
    title: str
    description: str
    confirm_label: str
    cancel_label: Optional[str] = "취소"
    action_payload: Dict[str, Any]


class CardLink(BaseModel):
    label: str
    route: str


class ComponentCard(BaseModel):
    """
    Dedicated Interactive Component Card for INTIP UI (LIBRARY_SEAT_CONFIRM, LIBRARY_ROOMS, ACADEMIC_INFO, etc.)
    """
    card_type: Literal["COMPONENT_CARD"] = "COMPONENT_CARD"
    type: str
    title: Optional[str] = None
    data: Dict[str, Any] = Field(default_factory=dict)
    link: Optional[CardLink] = None


# Union type for all supported Cards
GenerativeCard = Union[MetricCard, StatusCard, ListCard, ActionCard, ComponentCard]


# -----------------------------------------------------------------------------
# 4. Agent Stream Event
# -----------------------------------------------------------------------------

class AskUserPayload(BaseModel):
    """에이전트가 작업을 멈추고 사용자에게 되묻는 질문 (ask_user 도구)."""
    question: str
    options: List[str] = Field(default_factory=list)
    allow_free_text: bool = True


class ConfirmationDetail(BaseModel):
    label: str
    value: str


class ConfirmationPayload(BaseModel):
    """학교 시스템에 변경을 일으키는 작업 실행 전 사용자 승인 요청 (request_confirmation 도구)."""
    confirmation_id: str
    title: str
    summary: str
    details: List[ConfirmationDetail] = Field(default_factory=list)
    confirm_label: str = "실행"
    cancel_label: str = "취소"
    # 단말기 작업 화면에서 승인 대상 요소를 강조해 보여 주기 위한 정보 (tab_key, ref, label)
    browser_target: Optional[Dict[str, str]] = None


class PlanItemPayload(BaseModel):
    content: str
    status: Literal["pending", "in_progress", "completed"] = "pending"


class AgentStreamEvent(BaseModel):
    event_type: Literal[
        "TOKEN", "ACTION_REQUIRED", "CARD", "ERROR", "DONE", "STATUS", "THINKING", "DEBUG",
        # Agent Task Runtime events
        "TASK", "ASK_USER", "CONFIRM_REQUIRED", "PLAN",
    ]
    content: Optional[str] = None
    action: Optional[ClientActionInstruction] = None
    card: Optional[GenerativeCard] = None
    error: Optional[str] = None
    # Live tool integration & thinking status
    status_id: Optional[str] = None
    status_title: Optional[str] = None
    status_category: Optional[str] = None
    status_state: Optional[Literal["running", "completed", "failed", "empty"]] = None
    thinking: Optional[str] = None
    # Developer diagnostic / debug trace
    debug: Optional[Dict[str, Any]] = None
    # Agent Task Runtime (멀티턴 작업 상태)
    task_id: Optional[str] = None
    task_status: Optional[str] = None
    ask: Optional[AskUserPayload] = None
    confirmation: Optional[ConfirmationPayload] = None
    plan: Optional[List[PlanItemPayload]] = None
