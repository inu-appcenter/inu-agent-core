"""
Authenticated Client Background Browse Tool
Dispatches a BROWSER_SNAPSHOT ClientActionInstruction so the user's Chrome extension
or mobile WebView can visit login-protected INU sites (e.g., STARinU) in the background
using the user's own session and return a sanitized page snapshot.
"""
from typing import Any, Dict, Literal
from urllib.parse import urlparse
from uuid import uuid4

from app.llm.schemas import ClientActionInstruction, ClientActionRequest
from app.tools.base import BaseTool
from app.tools.campus_web_fetch import validate_inu_url

AuthDomainType = Literal["LIBRARY", "PORTAL", "LMS", "DORM", "STARINU", "NONE"]


def infer_auth_domain(url: str) -> AuthDomainType:
    """Infer INU auth domain from a validated *.inu.ac.kr URL."""
    hostname = (urlparse(url).hostname or "").lower()
    if hostname == "starinu.inu.ac.kr" or hostname.endswith(".starinu.inu.ac.kr"):
        return "STARINU"
    if hostname == "lms.inu.ac.kr":
        return "LMS"
    if hostname == "lib.inu.ac.kr":
        return "LIBRARY"
    if hostname in ("portal.inu.ac.kr", "erp.inu.ac.kr"):
        return "PORTAL"
    return "PORTAL"


class CampusClientBrowseTool(BaseTool):
    name: str = "campus_client_browse"
    description: str = (
        "로그인이 필요한 인천대학교 사이트(STARinU 비교과/마일리지, 포털, 이러닝, 도서관, 취업경력개발원 등)를 "
        "사용자 단말기(Chrome 확장/앱)의 백그라운드 브라우저로 열어 본문과 링크 스냅샷을 조회합니다."
    )
    category: str = "CAMPUS_BROWSE"

    def get_schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "url": {
                            "type": "string",
                            "description": "백그라운드로 탐색할 인천대학교 공식 URL (예: https://starinu.inu.ac.kr/index.do?paramStart=paramStart)",
                        },
                        "goal": {
                            "type": "string",
                            "description": "해당 페이지에서 확인해야 할 구체적 정보 (예: '모집 중인 비교과 프로그램 목록과 내 마일리지 확인')",
                        },
                    },
                    "required": ["url", "goal"],
                },
            },
        }

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Any:
        url = str(arguments.get("url") or "").strip()
        goal = str(arguments.get("goal") or "페이지 주요 정보 확인").strip()

        ok, err_msg = validate_inu_url(url)
        if not ok:
            return {"error": err_msg, "url": url}

        auth_domain = infer_auth_domain(url)
        unique_action_id = f"act_browse_{auth_domain.lower()}_{uuid4().hex[:8]}"

        return ClientActionInstruction(
            action_id=unique_action_id,
            auth_domain=auth_domain,
            protocol="BROWSER_SNAPSHOT",
            action_type="BROWSE",
            requires_confirmation=False,
            browse_goal=goal,
            request=ClientActionRequest(
                url=url,
                method="GET",
            ),
        )
