"""
Client Action Tool implementation
Wraps Action Rules into LLM-callable tools that dispatch P2P ClientActionInstructions to mobile apps.
"""
import re
from typing import Dict, Any, List, Optional
from urllib.parse import quote
from uuid import uuid4

from app.tools.base import BaseTool
from app.rules.models import ActionRule
from app.llm.schemas import ClientActionInstruction, ClientActionRequest

# 자주 쓰는 SSV 본문 컬럼의 사람이 읽는 설명 (모델이 형식을 맞추도록)
BODY_COLUMN_HINTS = {
    "startDt": "시작일 (YYYYMMDD, 예: 20261212)",
    "endDt": "종료일 (YYYYMMDD, 예: 20261213)",
    "reason": "사유 (예: 귀가, 가족 행사)",
    "yy": "조회할 연도 4자리 (예: 2025). 비우면 현재 학기 기준",
    "tmGbn": "조회할 학기 코드: 10=1학기, 20=2학기, 30=여름 계절학기, 40=겨울 계절학기. 비우면 현재 학기",
    "subjectCode": "교과목 코드",
}

# 단말기가 직접 채우거나 고정값인 인자: 모델에게 보이지 않고, 모델이 넣어도 버린다
INTERNAL_ARG_KEYS = {
    "menuId", "pgmId", "stuno", "korNm", "gbn", "colgGrscCd", "colgCd", "earnMintStom",
    "_method", "smufMethodCode",
}

_TERM_CODES = {
    "1": "10", "10": "10", "1학기": "10",
    "2": "20", "20": "20", "2학기": "20",
    "30": "30", "여름": "30", "여름학기": "30", "하계": "30", "여름계절": "30", "여름계절학기": "30",
    "40": "40", "겨울": "40", "겨울학기": "40", "동계": "40", "겨울계절": "40", "겨울계절학기": "40",
}


def _normalize_term_args(arguments: Dict[str, Any]) -> None:
    """모델이 '2025년', '2학기', 2 처럼 넣은 연도·학기 값을 ERP 형식(2025, 20)으로 맞춘다."""
    yy = arguments.get("yy")
    if yy is not None:
        digits = re.sub(r"\D", "", str(yy))
        if len(digits) == 4:
            arguments["yy"] = digits
        elif not digits:
            arguments.pop("yy")
    tm = arguments.get("tmGbn")
    if tm is not None:
        key = re.sub(r"\s", "", str(tm))
        if key in _TERM_CODES:
            arguments["tmGbn"] = _TERM_CODES[key]
        elif not key:
            arguments.pop("tmGbn")


_INT_FIELDS = frozenset({"seatId", "roomId", "seatCharge", "companionCnt", "roomUseSectionId", "chargeId"})


class ClientActionTool(BaseTool):
    """
    A tool that emits a ClientActionInstruction for on-device scraping (Coocon model).
    """
    def __init__(self, rule: ActionRule):
        self.rule = rule
        self.name = f"action_{rule.action_id.lower()}"
        self.description = f"[{rule.domain}] {rule.title} - {rule.description}"
        self.category = rule.domain

    def _allowed_arg_keys(self) -> set:
        keys = set(re.findall(r"\{(\w+)\}", self.rule.target.url))
        for k in self.rule.target.params.keys():
            if k not in INTERNAL_ARG_KEYS:
                keys.add(k)
        for field_name in getattr(self.rule.target, "body_fields", {}).keys():
            keys.add(field_name)
        for col in self._body_columns():
            if col not in INTERNAL_ARG_KEYS:
                keys.add(col)
        return keys

    def _required_keys(self) -> List[str]:
        seen: List[str] = []
        for path_key in re.findall(r"\{(\w+)\}", self.rule.target.url):
            if path_key not in seen:
                seen.append(path_key)
        for req_key in getattr(self.rule.target, "required_fields", []) or []:
            if req_key not in INTERNAL_ARG_KEYS and req_key not in seen:
                seen.append(req_key)
        return seen

    def get_schema(self) -> Dict[str, Any]:
        """
        Produce function calling schema for LLM
        """
        # Dynamic parameter properties based on rule target params
        properties = {}
        required = self._required_keys()
        for path_key in re.findall(r"\{(\w+)\}", self.rule.target.url):
            properties[path_key] = {
                "type": "integer" if (path_key.endswith("Id") or path_key in _INT_FIELDS) else "string",
                "description": f"URL 경로 식별자: {path_key}",
            }
        for k, v in self.rule.target.params.items():
            if k in INTERNAL_ARG_KEYS:
                continue
            properties[k] = {
                "type": "string" if isinstance(v, str) else "number",
                "description": f"Parameter: {k}",
            }
        for field_name, field_desc in getattr(self.rule.target, "body_fields", {}).items():
            properties[field_name] = {
                "type": "integer" if field_name in _INT_FIELDS else "string",
                "description": field_desc,
            }
        # 변경 작업(SSV 데이터셋 본문)에 들어갈 컬럼도 인자로 노출
        for col in self._body_columns():
            if col in INTERNAL_ARG_KEYS:
                continue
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
                    "required": required,
                },
            },
        }

    def validate_and_normalize_args(self, arguments: Dict[str, Any]) -> tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        """필수 인자 누락·정수 타입 오류·미정의 인자 누출을 검증한다."""
        allowed = self._allowed_arg_keys()
        raw = {k: v for k, v in dict(arguments or {}).items() if k not in INTERNAL_ARG_KEYS and k in allowed}
        if "tmGbn" in self._body_columns():  # ERP SSV 조회만 10/20 코드. 강의계획서 다운로드는 1/2를 쓴다
            _normalize_term_args(raw)
        if isinstance(raw.get("hopeDate"), str):
            hd = raw["hopeDate"].strip()
            if len(hd) == 8 and hd.isdigit():
                raw["hopeDate"] = f"{hd[:4]}-{hd[4:6]}-{hd[6:8]}"

        missing: List[str] = []
        for req_key in self._required_keys():
            val = raw.get(req_key)
            if val is None or (isinstance(val, str) and not val.strip()):
                missing.append(req_key)

        invalid: Dict[str, str] = {}
        for k in list(raw.keys()):
            if k in _INT_FIELDS or k.endswith("Id"):
                val = raw[k]
                if val is None or val == "":
                    raw.pop(k, None)
                    continue
                if isinstance(val, bool):
                    invalid[k] = "정수여야 합니다."
                    continue
                if isinstance(val, int):
                    continue
                try:
                    s = str(val).strip()
                    if re.fullmatch(r"-?\d+", s):
                        raw[k] = int(s)
                    else:
                        invalid[k] = f"정수 형식이 아닙니다: {val}"
                except (TypeError, ValueError):
                    invalid[k] = f"정수 형식이 아닙니다: {val}"

        if missing or invalid:
            return raw, {
                "ok": False,
                "executed": False,
                "error": "INVALID_ARGUMENTS",
                "missing": missing,
                "invalid": invalid,
                "message": (
                    "필수 인자가 누락되었거나 형식이 올바르지 않아 실행하지 않았습니다. "
                    + (f"누락: {', '.join(missing)}. " if missing else "")
                    + (f"형식 오류: {invalid}" if invalid else "")
                ).strip(),
            }
        return raw, None

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Any:
        """
        Produce instruction packet for the mobile app Action Runner
        """
        unique_action_id = f"act_{self.rule.action_id.lower()}_{uuid4().hex[:8]}"

        arguments, validation_err = self.validate_and_normalize_args(arguments)
        if validation_err is not None:
            return validation_err
        url = self.rule.target.url
        path_keys = set(re.findall(r"\{(\w+)\}", url))
        for pk in path_keys:
            if pk in arguments and arguments[pk] is not None:
                raw_pk = arguments.pop(pk)
                encoded_pk = str(raw_pk) if isinstance(raw_pk, int) else quote(str(raw_pk), safe="")
                url = url.replace(f"{{{pk}}}", encoded_pk)

        body = self.rule.target.body_template
        body_columns = self._body_columns()
        row = {col: arguments[col] for col in body_columns if col in arguments}
        if row and isinstance(body, dict):
            body = {**body, "rows": [row]}
        elif (
            self.rule.protocol == "HTTP_REST"
            and self.rule.target.method in ("POST", "PUT", "PATCH")
            and isinstance(body, dict)
            and not body_columns
        ):
            body = {**body, **{k: v for k, v in arguments.items() if v is not None}}
            final_params = dict(self.rule.target.params)
            return ClientActionInstruction(
                action_id=unique_action_id,
                auth_domain="PORTAL" if self.rule.domain in ["PORTAL", "DORM"] else self.rule.domain,
                protocol="HTTP_REST",
                action_type=getattr(self.rule, "action_type", "QUERY"),
                requires_confirmation=getattr(self.rule, "requires_confirmation", False),
                confirmation_message=getattr(self.rule, "confirmation_message", None),
                download_metadata=getattr(self.rule, "download_metadata", None),
                request=ClientActionRequest(
                    url=url,
                    method=self.rule.target.method,
                    headers=self.rule.target.headers if self.rule.target.headers else None,
                    params=final_params if final_params else None,
                    body=body,
                ),
            )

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
                url=url,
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
