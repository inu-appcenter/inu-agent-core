"""
Client Action Tool implementation
Wraps Action Rules into LLM-callable tools that dispatch P2P ClientActionInstructions to mobile apps.
"""
from typing import Dict, Any, List
from uuid import uuid4

from app.tools.base import BaseTool
from app.rules.models import ActionRule
from app.llm.schemas import ClientActionInstruction, ClientActionRequest

# 자주 쓰는 SSV 본문 컬럼의 사람이 읽는 설명 (모델이 형식을 맞추도록)
BODY_COLUMN_HINTS = {
    "startDt": "시작일 (YYYYMMDD, 예: 20261212)",
    "endDt": "종료일 (YYYYMMDD, 예: 20261213)",
    "reason": "사유 (예: 귀가, 가족 행사)",
}


class ClientActionTool(BaseTool):
    """
    A tool that emits a ClientActionInstruction for on-device scraping (Coocon model).
    """
    def __init__(self, rule: ActionRule):
        self.rule = rule
        self.name = f"action_{rule.action_id.lower()}"
        self.description = f"[{rule.domain}] {rule.title} - {rule.description}"
        self.category = rule.domain

    def get_schema(self) -> Dict[str, Any]:
        """
        Produce function calling schema for LLM
        """
        # Dynamic parameter properties based on rule target params
        properties = {}
        for k, v in self.rule.target.params.items():
            properties[k] = {
                "type": "string" if isinstance(v, str) else "number",
                "description": f"Parameter: {k}",
            }
        # 변경 작업(SSV 데이터셋 본문)에 들어갈 컬럼도 인자로 노출 (예: 외박 startDt/endDt/reason)
        for col in self._body_columns():
            properties.setdefault(col, {
                "type": "string",
                "description": BODY_COLUMN_HINTS.get(col, f"요청 본문 값: {col}"),
            })

        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": [],
                },
            },
        }

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> ClientActionInstruction:
        """
        Produce instruction packet for the mobile app Action Runner
        """
        unique_action_id = f"act_{self.rule.action_id.lower()}_{uuid4().hex[:8]}"

        # 본문 컬럼 값은 body 데이터셋 행(rows)으로도 보낸다.
        # 기존 클라이언트가 params에서 읽는 계약을 깨지 않도록 params에도 그대로 둔다.
        arguments = dict(arguments or {})
        body = self.rule.target.body_template
        body_columns = self._body_columns()
        row = {col: arguments[col] for col in body_columns if col in arguments}
        if row and isinstance(body, dict):
            body = {**body, "rows": [row]}

        # Merge arguments with default params
        final_params = dict(self.rule.target.params)
        final_params.update(arguments)

        return ClientActionInstruction(
            action_id=unique_action_id,
            auth_domain="PORTAL" if self.rule.domain in ["PORTAL", "DORM"] else self.rule.domain,
            protocol="NEXACRO_SSV" if self.rule.protocol == "NEXACRO_SSV" else "HTTP_REST",
            action_type=getattr(self.rule, "action_type", "QUERY"),
            requires_confirmation=getattr(self.rule, "requires_confirmation", False),
            confirmation_message=getattr(self.rule, "confirmation_message", None),
            download_metadata=getattr(self.rule, "download_metadata", None),
            request=ClientActionRequest(
                url=self.rule.target.url,
                method=self.rule.target.method,
                headers=self.rule.target.headers if self.rule.target.headers else None,
                params=final_params if final_params else None,
                body=body,
            ),
        )

    def _body_columns(self) -> List[str]:
        body = self.rule.target.body_template
        if isinstance(body, dict) and isinstance(body.get("columns"), list):
            return [str(c) for c in body["columns"]]
        return []
