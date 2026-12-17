import hmac
from typing import List, Optional
from fastapi import APIRouter, Header, HTTPException, Query

from app.core.config import settings
from app.rules.models import ActionRule
from app.rules.registry import action_rule_registry
from app.tools.registry import tool_registry
from app.tools.action_tool import ClientActionTool

router = APIRouter()


@router.get("/rules", response_model=List[ActionRule], summary="List all external Action Rules")
async def list_action_rules(domain: Optional[str] = Query(default=None, description="Filter by domain (LMS, LIBRARY, PORTAL)")):
    return action_rule_registry.list_rules(domain=domain)


@router.get("/rules/{action_id}", response_model=ActionRule, summary="Get Action Rule by ID")
async def get_action_rule(action_id: str):
    rule = action_rule_registry.get_rule(action_id)
    if not rule:
        raise HTTPException(status_code=404, detail=f"Action rule '{action_id}' not found")
    return rule


def _require_admin_for_mutation(x_admin_key: str) -> None:
    expected = settings.AGENT_ADMIN_API_KEY
    if not expected:
        if settings.APP_ENV == "production":
            raise HTTPException(status_code=403, detail="운영 환경에서는 규칙 런타임 수정을 위해 AGENT_ADMIN_API_KEY가 필요합니다.")
        return
    if not x_admin_key or not hmac.compare_digest(x_admin_key.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="운영자 키가 필요합니다.")


@router.put("/rules/{action_id}", response_model=ActionRule, summary="Hotfix Action Rule without app deployment")
async def update_action_rule(
    action_id: str,
    rule: ActionRule,
    x_admin_key: str = Header(default="", alias="X-Admin-Key"),
):
    _require_admin_for_mutation(x_admin_key)
    if rule.action_id != action_id:
        raise HTTPException(status_code=400, detail="Path action_id does not match body action_id")

    action_rule_registry.upsert_rule(rule)
    # Re-register corresponding tool
    tool_registry.register(ClientActionTool(rule))
    return rule
