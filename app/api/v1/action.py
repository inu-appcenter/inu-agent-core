"""
Client Action Reporting & Card Synthesis Endpoint
Receives P2P execution results from mobile app Action Runner and synthesizes SDUI Cards.
"""
from typing import Any, Dict

from fastapi import APIRouter

from app.core.logging import logger
from app.llm.schemas import ClientActionResult
from app.orchestrator.cards.action_report import synthesize_action_report_card

router = APIRouter()


@router.post("/action/report", summary="Report on-device Client Action result and synthesize SDUI Card")
async def report_action_result(report: ClientActionResult) -> Dict[str, Any]:
    logger.info(f"Received Client Action report: action_id={report.action_id}, success={report.success}")

    if not report.success:
        return {
            "status": "error",
            "action_id": report.action_id,
            "message": report.error_message or "학교 시스템 연동 중 오류가 발생했습니다.",
            "card": None,
        }

    card = synthesize_action_report_card(report.action_id, report.data)
    return {
        "status": "success",
        "action_id": report.action_id,
        "message": "데이터를 수신하여 카드를 생성했습니다.",
        "card": card.model_dump(),
    }
