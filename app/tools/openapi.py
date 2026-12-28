"""
Remote OpenAPI Connector for inu-portal-server
Dynamically syncs endpoints from Spring Boot /v3/api-docs and transforms them into callable AI Tools.
"""
from typing import Dict, Any, List, Optional
import re
from urllib.parse import quote
import httpx

from app.core.config import settings
from app.core.logging import logger
from app.tools.base import BaseTool

# 하위 호환을 위해 symbol은 유지하되, 개인화 INTIP API(/api/timetables, /api/grades 등)는 더 이상 마운트하지 않는다.
FULL_LIST_TOOLS: frozenset[str] = frozenset()
FULL_LIST_MAX_ITEMS = 120

_PUBLIC_CAMPUS_EXACT_PATHS = frozenset({
    "/api/cafeterias",
    "/api/weathers",
    "/api/semesters",
    "/api/departments",
    "/api/syllabus",
    "/api/search/unified",
    "/api/notices",
    "/api/councilNotices",
    "/api/schedules",
    "/api/buses",
    "/api/directory",
    "/api/lost",
    "/api/clubs",
    "/api/course-offerings",
    "/api/campus-map/places",
    "/api/petitions",
    "/api/books",
    "/api/items",
})

_PUBLIC_CAMPUS_PREFIX_PATHS = (
    "/api/notices/",
    "/api/councilNotices/",
    "/api/schedules/",
    "/api/buses/",
    "/api/directory/",
    "/api/lost/",
    "/api/clubs/",
    "/api/course-offerings/",
    "/api/syllabus/",
    "/api/campus-map/places/",
    "/api/petitions/",
    "/api/books/",
    "/api/items/",
    "/api/reservations/quantity/",
)

_BLOCKED_PATH_SUBSTRINGS = (
    "/admin/",
    "/internal/",
    "/images/",
    "/actuator/",
    "/error",
    "/agent/",
    "/mcp",
)


def is_public_campus_openapi_path(path: str) -> bool:
    """inu-portal-server에서 비로그인(permitAll)으로 허용된 공개 캠퍼스 GET 엔드포인트인지 판별한다."""
    normalized = (path or "").strip()
    if not normalized or normalized == "/api/search":
        return False
    if normalized == "/api/schedules/my-department":
        return False
    if any(b in normalized for b in _BLOCKED_PATH_SUBSTRINGS):
        return False
    if normalized in _PUBLIC_CAMPUS_EXACT_PATHS:
        return True
    return any(normalized.startswith(prefix) for prefix in _PUBLIC_CAMPUS_PREFIX_PATHS)


def compact_record(value: Any) -> Any:
    """빈 값(None, "", [], {})을 지워 길이를 줄인다. 값이 있는 필드는 그대로 둔다."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            cv = compact_record(v)
            if cv is None or cv == "" or cv == [] or cv == {}:
                continue
            out[k] = cv
        return out
    if isinstance(value, list):
        return [compact_record(v) for v in value]
    return value


def full_list_payload(data: Any) -> Any:
    """FULL_LIST_TOOLS 결과: 자르지 않고 빈 값만 지운다(아주 길면 FULL_LIST_MAX_ITEMS에서 멈추고 알린다)."""
    data = compact_record(data)
    if isinstance(data, list) and len(data) > FULL_LIST_MAX_ITEMS:
        return {
            "total_count": len(data),
            "records": data[:FULL_LIST_MAX_ITEMS],
            "notice": f"기록이 많아 앞의 {FULL_LIST_MAX_ITEMS}건만 표시합니다. (전체 {len(data)}건)",
        }
    return data


class OpenApiTool(BaseTool):
    """
    A dynamic tool instance backed by a remote OpenAPI REST endpoint.
    """
    def __init__(
        self,
        name: str,
        description: str,
        method: str,
        path: str,
        parameters_schema: Dict[str, Any],
        category: str = "GENERAL",
        requires_auth: bool = False,
    ):
        self.name = name
        self.description = description
        self.method = method.upper()
        self.path = path
        self.parameters_schema = parameters_schema
        self.category = category
        self.requires_auth = requires_auth

    @property
    def input_schema(self) -> Dict[str, Any]:
        """Provides uniform MCP-compatible schema property access."""
        return self.parameters_schema

    def get_schema(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters_schema,
            },
        }

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Any:
        """
        Execute HTTP request against inu-portal-server with Token Relay.
        """
        base_url = settings.INU_PORTAL_SERVER_URL.rstrip("/")
        url_path = self.path

        # 1. Parameter schema coercion
        from app.tools.coercer import SchemaCoercer
        coerced_arguments = SchemaCoercer.coerce(self.parameters_schema, arguments)

        # 2. Path parameter substitution (e.g. /api/timetables/{timeTableId})
        path_vars = re.findall(r"\{([a-zA-Z0-9_]+)\}", self.path)
        declared_props = (self.parameters_schema or {}).get("properties") or {}
        query_params = {}
        for k, v in coerced_arguments.items():
            if k in path_vars:
                raw_val = str(v)
                if "/" in raw_val or "\\" in raw_val or ".." in raw_val:
                    return {"error": f"유효하지 않은 경로 파라미터입니다: {k}"}
                url_path = url_path.replace(f"{{{k}}}", quote(raw_val, safe=""))
            elif not declared_props or k in declared_props:
                query_params[k] = v

        full_url = f"{base_url}{url_path}"

        # 2. 공개 캠퍼스 API 전용 호출 (INTIP 사용자 토큰을 전달하지 않는다)
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "inu-agent-core/0.1.0",
        }
        if settings.INU_INTERNAL_S2S_SECRET:
            headers["X-Internal-Secret"] = settings.INU_INTERNAL_S2S_SECRET

        logger.info(f"Executing OpenApiTool [{self.name}]: {self.method} {full_url}")

        timeout_sec = 20.0 if (self.category == "SEARCH" or "unified" in self.name.lower()) else 15.0
        async with httpx.AsyncClient(timeout=timeout_sec) as client:
            try:
                async def _send(req_headers: Dict[str, str]) -> httpx.Response:
                    if self.method == "GET":
                        return await client.get(full_url, params=query_params, headers=req_headers)
                    elif self.method == "POST":
                        return await client.post(full_url, json=query_params, headers=req_headers)
                    return await client.request(self.method, full_url, params=query_params, headers=req_headers)

                try:
                    response = await _send(headers)
                except (httpx.ReadTimeout, httpx.ConnectTimeout) as timeout_err:
                    if self.method == "GET":
                        logger.warning(f"OpenApiTool [{self.name}] timed out ({type(timeout_err).__name__}), retrying once...")
                        response = await _send(headers)
                    else:
                        raise

                # Fallback: if /api/course-offerings returns 400 on deptName, retry once via keyword
                if (
                    self.method == "GET"
                    and self.path == "/api/course-offerings"
                    and response.status_code == 400
                    and query_params.get("deptName")
                ):
                    logger.info(f"OpenApiTool [{self.name}] got 400 on deptName={query_params.get('deptName')}, retrying via keyword...")
                    retry_params = dict(query_params)
                    bad_dept = retry_params.pop("deptName")
                    if not retry_params.get("keyword"):
                        retry_params["keyword"] = bad_dept
                    response = await client.get(full_url, params=retry_params, headers=headers)

                if response.status_code >= 400:
                    logger.warning(f"OpenApiTool [{self.name}] failed with status {response.status_code}: {response.text}")
                    return {
                        "error": f"API request failed with status {response.status_code}",
                        "status_code": response.status_code,
                    }

                data = response.json()
                # If wrapped in standard ResponseDto(data=..., message=..., status=...)
                if isinstance(data, dict) and "data" in data:
                    data = data["data"]

                if self.name in FULL_LIST_TOOLS:
                    return full_list_payload(data)

                # Extract list if inside ListResponseDto or Spring Page (e.g. {"content": [...]} or {"items": [...]})
                list_payload = None
                if isinstance(data, list):
                    list_payload = data
                elif isinstance(data, dict):
                    if "content" in data and isinstance(data["content"], list):
                        list_payload = data["content"]
                    elif "contents" in data and isinstance(data["contents"], list):
                        list_payload = data["contents"]
                    elif "items" in data and isinstance(data["items"], list):
                        list_payload = data["items"]

                # Guardrail: truncate large arrays to prevent context window exhaustion
                if list_payload is not None:
                    if len(list_payload) > 6:
                        return {
                            "total_count": len(list_payload),
                            "items": list_payload[:6],
                            "content": list_payload[:6],
                            "contents": list_payload[:6],
                            "notice": f"결과가 많아 상위 6개 항목만 표시합니다. (전체 {len(list_payload)}건)",
                        }
                    elif isinstance(data, dict):
                        if "content" in data:
                            data["content"] = list_payload
                            data["items"] = list_payload
                        elif "contents" in data:
                            data["contents"] = list_payload
                            data["items"] = list_payload

                # Guardrail for Unified Search: truncate each section's items to top 3 to prevent token exhaustion
                if isinstance(data, dict) and any(k in data for k in ["notices", "departmentNotices", "directory", "schedules", "courses", "clubs", "posts"]):
                    compact_data = {}
                    for k, v in data.items():
                        if isinstance(v, dict) and "items" in v and isinstance(v["items"], list):
                            items_list = v["items"]
                            compact_data[k] = {
                                "totalCount": v.get("totalCount", len(items_list)),
                                "items": items_list[:3],
                            }
                        else:
                            compact_data[k] = v
                    return compact_data

                return data
            except Exception as e:
                err_msg = str(e).strip()
                err_detail = f"{type(e).__name__}: {err_msg}" if err_msg else type(e).__name__
                logger.error(f"Failed to execute OpenApiTool [{self.name}]: {err_detail}", exc_info=True)
                return {"error": f"통신 오류가 발생했습니다: {err_detail}"}


class OpenApiConnector:
    """
    Parser and manager that pulls /v3/api-docs from inu-portal-server
    and registers tools dynamically.
    """
    def __init__(self, base_url: Optional[str] = None):
        self.base_url = (base_url or settings.INU_PORTAL_SERVER_URL).rstrip("/")

    async def fetch_spec(self) -> Optional[Dict[str, Any]]:
        """Fetch OpenAPI 3.0 spec from remote /v3/api-docs"""
        url = f"{self.base_url}/v3/api-docs"
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(url)
                if resp.status_code == 200:
                    return resp.json()
        except Exception as e:
            logger.warning(f"Could not reach {url} to fetch OpenAPI spec: {e}")
        return None

    def parse_spec(self, spec: Dict[str, Any]) -> List[OpenApiTool]:
        """Convert OpenAPI 3.0 paths into OpenApiTool objects"""
        tools: List[OpenApiTool] = []
        paths = spec.get("paths", {})
        root_security = spec.get("security", [])

        for path, path_item in paths.items():
            for method, op in path_item.items():
                if method.lower() not in ["get"]:
                    # Guardrail: Only safe GET methods for automatic agent exposure
                    continue

                op_id = op.get("operationId") or self._generate_op_id(method, path)
                summary = (op.get("summary") or op.get("description") or f"API for {path}").strip()
                detail_desc = (op.get("description") or "").strip()

                tags = op.get("tags", [])
                category = self._infer_category(path, tags)

                # Only expose verified public (permitAll) campus data GET endpoints.
                # SwaggerConfig attaches a global root SecurityRequirement, so do not reject
                # verified public paths based on root_security inheritance.
                if not is_public_campus_openapi_path(path):
                    continue

                # Canonical naming and clean descriptions for high-traffic student life domains
                clean_summary = summary
                if "\ufffd" in summary or not summary.strip():
                    if path == "/api/lost":
                        tool_name = "api_getLostProperties"
                        clean_summary = "학내 분실물 습득/신고 목록 조회"
                    elif path == "/api/lost/{lostId}":
                        tool_name = "api_getLostPropertyDetail"
                        clean_summary = "학내 분실물 상세 정보 조회"
                    elif path == "/api/clubs":
                        tool_name = "api_getAllClubs"
                        clean_summary = "교내 동아리 목록 및 분과별 동아리 정보 조회"
                    elif path == "/api/clubs/{clubId}":
                        tool_name = "api_getClubDetail"
                        clean_summary = "동아리 상세 정보 및 모집 요강 조회"
                    elif path == "/api/councilNotices":
                        tool_name = "api_getCouncilNotices"
                        clean_summary = "총학생회 공식 공지사항 목록 조회"
                    elif path == "/api/councilNotices/{councilNoticeId}":
                        tool_name = "api_getCouncilNoticeDetail"
                        clean_summary = "총학생회 공지사항 상세 내용 조회"
                    elif path == "/api/notices/department":
                        tool_name = "api_getDepartmentNotices"
                        clean_summary = "단과대/학과별 공식 공지사항 목록 조회"
                    elif path == "/api/syllabus":
                        tool_name = "api_getSyllabus"
                        clean_summary = "교과목 강의계획서 (수업 개요, 주차별 계획, 평가 비율) 조회"
                    elif path == "/api/course-offerings":
                        tool_name = "api_getCourseOfferings"
                        clean_summary = "학기별/학과별 개설 강의 목록 및 수업 정보 조회"
                    else:
                        tool_name = self._sanitize_tool_name(op_id, path)
                else:
                    tool_name = self._sanitize_tool_name(op_id, path)

                p_lower = path.lower()
                if any(blk in p_lower for blk in ["/api/members", "/api/admin"]) or "getallmember" in tool_name.lower():
                    continue

                if path == "/api/books" or path.startswith("/api/books/"):
                    clean_summary += (
                        " (주의: 교내 중고책 거래 게시판 전용입니다. "
                        "학산도서관 소장 도서·청구기호·대출 가능 여부는 이 도구가 아니라 "
                        "browser_open('https://lib.inu.ac.kr', use_device=true)로 검색하세요.)"
                    )

                params_schema = self._build_params_schema(op.get("parameters", []), path=path)

                tool = OpenApiTool(
                    name=tool_name,
                    description=clean_summary,
                    method=method,
                    path=path,
                    parameters_schema=params_schema,
                    category=category,
                    requires_auth=False,
                )
                tool.detail_desc = detail_desc
                tools.append(tool)

        logger.info(f"Parsed {len(tools)} OpenApiTools from OpenAPI specification")
        return tools

    def _generate_op_id(self, method: str, path: str) -> str:
        cleaned = re.sub(r"[^a-zA-Z0-9]", "_", path).strip("_")
        return f"{method}_{cleaned}"

    def _sanitize_tool_name(self, op_id: str, path: str) -> str:
        # Create clear tool name e.g. api_cafeterias_getMenu
        name = re.sub(r"[^a-zA-Z0-9_]", "_", op_id)
        if not name.startswith("api_"):
            name = f"api_{name}"
        return name[:64]

    def _infer_category(self, path: str, tags: List[str]) -> str:
        p = path.lower()
        tags_lower = [t.lower() for t in tags]

        # Prioritize keyword/fcm/alarm notification endpoints first
        if "/keyword" in p or "/fcm" in p or "/alarm" in p or "/notification" in p:
            return "KEYWORD"

        # Prioritize specific subdomains first
        if "/directory" in p or "contact" in p or any("directory" in t for t in tags_lower):
            return "DIRECTORY"
        if "/cafeteria" in p or any("cafeteria" in t for t in tags_lower):
            return "CAFETERIA"
        if "/bus" in p or "buses" in p or "shuttle" in p or any(t in ["bus", "buses", "shuttle"] for t in tags_lower):
            return "BUS"
        if "/timetable" in p or any("timetable" in t for t in tags_lower):
            return "TIMETABLE"
        if "/syllabus" in p or any("syllabus" in t for t in tags_lower):
            return "COURSE"
        if "/notice" in p or "councilnotice" in p or any("notice" in t for t in tags_lower):
            return "NOTICE"
        if "/schedule" in p or "/calendar" in p or "/semester" in p or any("schedule" in t for t in tags_lower):
            return "SCHEDULE"
        if "/reservation" in p or any("reservation" in t for t in tags_lower):
            return "RESERVATION"
        if "/weather" in p or any("weather" in t for t in tags_lower):
            return "WEATHER"
        if "/grade" in p or any("grade" in t for t in tags_lower):
            return "PORTAL"
        if "/course" in p or any("course" in t for t in tags_lower):
            return "COURSE"
        if "/club" in p or any("club" in t for t in tags_lower):
            return "CLUB"
        if "/lost" in p or any("lost" in t for t in tags_lower):
            return "LOST_PROPERTY"
        if "/search" in p or any("search" in t for t in tags_lower):
            return "SEARCH"
        return "INTIP"


    def _check_auth_required(self, op: Dict[str, Any], root_security: Optional[List[Dict[str, Any]]] = None) -> bool:
        op_security = op.get("security")
        if op_security is not None:
            return len(op_security) > 0
        if root_security:
            return len(root_security) > 0
        return False

    def _build_params_schema(self, parameters: List[Dict[str, Any]], path: str = "") -> Dict[str, Any]:
        properties = {}
        required = []

        is_course_offerings = path == "/api/course-offerings"

        for p in parameters:
            p_name = p.get("name")
            if not p_name or p_name in ["member"]:
                continue

            p_schema = p.get("schema", {})
            p_type = p_schema.get("type", "string")
            p_desc = p.get("description") or f"Parameter {p_name}"

            # Canonical parameter schema overrides for course-offerings to eliminate OpenAPI encoding corruption
            if is_course_offerings:
                if p_name == "deptName":
                    properties["deptName"] = {
                        "type": "string",
                        "description": "개설 학과명 (예: 컴퓨터공학부, 데이터과학과, 경영학부, 전자공학과 등). [주의] 학과별 개설강의 검색 시 필수 입력",
                    }
                    continue
                elif p_name == "hyNames":
                    properties["hyNames"] = {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "대상 학년 목록 (예: ['1'], ['2'], ['3'], ['4'])",
                    }
                    continue
                elif p_name == "keyword":
                    properties["keyword"] = {
                        "type": "string",
                        "description": "교과목명 또는 교수명 검색어 ([주의] 학과명은 keyword가 아닌 deptName에 넣어야 합니다)",
                    }
                    continue
                elif p_name == "year":
                    properties["year"] = {
                        "type": "integer",
                        "description": "개설 연도 (예: 2026)",
                    }
                    required.append("year")
                    continue
                elif p_name == "term":
                    properties["term"] = {
                        "type": "string",
                        "enum": ["FIRST", "SECOND", "SUMMER", "WINTER"],
                        "description": "개설 학기 (FIRST: 1학기, SECOND: 2학기, SUMMER: 여름계절학기, WINTER: 겨울계절학기)",
                    }
                    required.append("term")
                    continue

            prop_def: Dict[str, Any] = {
                "type": p_type,
                "description": p_desc.replace("\ufffd", "").strip(),
            }
            if "enum" in p_schema:
                clean_enum = [e for e in p_schema["enum"] if "\ufffd" not in str(e)]
                if clean_enum:
                    prop_def["enum"] = clean_enum
                    if not any(kw in p_desc for kw in ["허용 값", "Enum", "중 하나", "옵션"]):
                        prop_def["description"] = f"{prop_def['description']} (허용 값: {', '.join(map(str, clean_enum[:10]))})".strip()
            if "default" in p_schema:
                prop_def["default"] = p_schema["default"]
            for constraint_key in ("minimum", "maximum", "minLength", "maxLength"):
                if constraint_key in p_schema:
                    prop_def[constraint_key] = p_schema[constraint_key]

            properties[p_name] = prop_def
            if p.get("required") and p_name not in required:
                required.append(p_name)

        return {
            "type": "object",
            "properties": properties,
            "required": required,
        }
