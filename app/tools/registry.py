"""
Central Tool Registry for inu-agent-core
Manages both OpenAPI-derived tools and Client Action tools (Coocon model).
"""
from typing import Dict, List, Optional
from pathlib import Path
import json

from app.core.logging import logger
from app.tools.base import BaseTool
from app.tools.openapi import OpenApiConnector, OpenApiTool
from app.tools.action_tool import ClientActionTool
from app.rules.registry import action_rule_registry

from app.tools.inuchat import InuAiKnowledgeTool
from app.tools.library import LibrarySeatTool
from app.tools.campus_watch import CampusWatchTool
from app.tools.notification_tools import (
    ManageReminderTool,
    DailyBriefTool,
    NoticeKeywordTool,
    MySettingsTool,
)
from app.tools.mcp_connector import McpConnector, McpRemoteTool
from app.tools.campus_site_directory import CampusSiteDirectoryTool
from app.agent.skills import ReadSiteGuideTool
from app.tools.campus_web_fetch import CampusWebFetchTool
from app.tools.campus_client_browse import CampusClientBrowseTool

class ToolRegistry:
    def __init__(self):
        self._tools: Dict[str, BaseTool] = {}

    def register(self, tool: BaseTool) -> None:
        self._tools[tool.name] = tool
        logger.info(f"Registered tool: {tool.name} (Category: {tool.category})")

    def get_tool(self, name: str) -> Optional[BaseTool]:
        if name in self._tools:
            return self._tools[name]
        # Case-insensitive and prefix-tolerant alias matching
        clean_name = name.replace("api_", "").replace("action_", "").replace("-", "_").lower()
        # 1. Exact match on stripped tool name
        for t_name, t in self._tools.items():
            t_clean = t_name.replace("api_", "").replace("action_", "").replace("-", "_").lower()
            if t_clean == clean_name:
                return t

        # 2. Canonical domain alias mappings (prioritize primary search/query tools)
        if "contact" in clean_name or "directory" in clean_name:
            for preferred in ["api_searchDirectory", "api_getDirectory", "searchDirectory", "getDirectory", "directory"]:
                if preferred in self._tools:
                    return self._tools[preferred]
            for t_name, t in self._tools.items():
                if "directory" in t_name.lower():
                    return t
        elif "search" in clean_name:
            for preferred in ["api_unifiedSearch", "api_search", "unifiedSearch", "search"]:
                if preferred in self._tools:
                    return self._tools[preferred]
            for t_name, t in self._tools.items():
                if "search" in t_name.lower():
                    return t
        elif "club" in clean_name:
            for preferred in ["api_getAllClubs", "getAllClubs", "api_getClubs", "api_club", "getClubs"]:
                if preferred in self._tools:
                    return self._tools[preferred]
            for t_name, t in self._tools.items():
                if "club" in t_name.lower():
                    return t
        elif "lost" in clean_name:
            for preferred in ["api_getLostProperties", "api_getList_1", "getLostProperties", "api_lostProperty"]:
                if preferred in self._tools:
                    return self._tools[preferred]
            for t_name, t in self._tools.items():
                if "lost" in t_name.lower():
                    return t
        elif "syllabus" in clean_name:
            for preferred in ["api_getSyllabus", "getSyllabus"]:
                if preferred in self._tools:
                    return self._tools[preferred]
            for t_name, t in self._tools.items():
                if "syllabus" in t_name.lower():
                    return t
        elif "tuition" in clean_name:
            for preferred in ["action_portal_get_tuition", "PORTAL_GET_TUITION"]:
                if preferred in self._tools:
                    return self._tools[preferred]
        elif "scholarship" in clean_name:
            for preferred in ["action_portal_get_scholarship", "PORTAL_GET_SCHOLARSHIP"]:
                if preferred in self._tools:
                    return self._tools[preferred]
        elif "assignment" in clean_name:
            for preferred in ["action_lms_get_upcoming_assignments", "LMS_GET_UPCOMING_ASSIGNMENTS"]:
                if preferred in self._tools:
                    return self._tools[preferred]
        elif "reminder" in clean_name:
            for preferred in ["action_manage_reminder", "manage_reminder"]:
                if preferred in self._tools:
                    return self._tools[preferred]
        elif "setting" in clean_name:
            for preferred in ["action_my_settings", "my_settings", "action_daily_brief"]:
                if preferred in self._tools:
                    return self._tools[preferred]
        elif "council" in clean_name:
            for preferred in ["api_getCouncilNotices", "api_getAllPost_3", "api_getCouncilNotice_1"]:
                if preferred in self._tools:
                    return self._tools[preferred]
        elif "department" in clean_name and "notice" in clean_name:
            for preferred in ["api_getDepartmentNotices", "getDepartmentNotices"]:
                if preferred in self._tools:
                    return self._tools[preferred]
        elif "syllabus" in clean_name:
            for preferred in ["api_syllabus", "api_getSyllabus", "syllabus"]:
                if preferred in self._tools:
                    return self._tools[preferred]
            for t_name, t in self._tools.items():
                if "syllabus" in t_name.lower():
                    return t
        elif "course" in clean_name:
            for preferred in ["api_course_offerings", "api_getCourseOfferings", "course_offerings", "api_courses", "getCourseOfferings"]:
                if preferred in self._tools:
                    return self._tools[preferred]
            for t_name, t in self._tools.items():
                if "course" in t_name.lower():
                    return t
        elif "timetable" in clean_name:
            for preferred in ["api_timetable", "api_getTimeTables", "api_getTodayTimeTable", "getTodayTimeTable", "timetable"]:
                if preferred in self._tools:
                    return self._tools[preferred]
            for t_name, t in self._tools.items():
                if "timetable" in t_name.lower():
                    return t

        # 3. Fallback to category match only if no name matched
        for t_name, t in self._tools.items():
            if t.category.lower() == clean_name:
                return t
        return None

    def get_tools_by_category(self, category: str) -> List[BaseTool]:
        cat_upper = category.upper()
        return [t for t in self._tools.values() if t.category.upper() == cat_upper]

    def list_tools(self) -> List[BaseTool]:
        return list(self._tools.values())

    def register_client_action_rules(self) -> int:
        """
        Register external action rules (LMS, Library, Portal) as callable LLM tools.
        """
        rules = action_rule_registry.list_rules()
        registered_count = 0
        for rule in rules:
            # Public reading room availability is handled directly by server tool LibrarySeatTool.
            # Personal library seat actions (LIB_GET_MY_SEAT, LIB_RENEW_SEAT) must still be registered.
            if rule.action_id == "LIB_GET_READING_ROOMS":
                continue
            action_tool = ClientActionTool(rule)
            self.register(action_tool)
            registered_count += 1
        logger.info(f"Registered {registered_count} Client Action tools (LMS, Portal).")
        return registered_count

    async def sync_inu_portal_tools(self) -> int:
        """
        Synchronize tools from inu-portal-server.
        Tries remote MCP (Model Context Protocol /mcp) first, and falls back to OpenAPI /v3/api-docs if unreachable.
        """
        mcp_count = 0
        # 1. Try modern MCP Server first
        try:
            mcp_connector = McpConnector()
            mcp_tools = await mcp_connector.fetch_tools()
            if mcp_tools:
                for tool in mcp_tools:
                    self.register(tool)
                mcp_count = len(mcp_tools)
                logger.info(f"Successfully mounted {mcp_count} tools from INU Portal MCP server")
        except Exception as e:
            logger.warning(f"Failed to sync tools via MCP: {e}. Falling back to OpenAPI...")

        # 2. Sync OpenAPI Connector (supplementing any tools not yet in MCP, e.g. course offerings)
        connector = OpenApiConnector()
        spec = await connector.fetch_spec()

        if not spec:
            sample_path = Path(__file__).parent / "schemas" / "inu_portal_sample.json"
            if sample_path.exists():
                with open(sample_path, "r", encoding="utf-8") as f:
                    spec = json.load(f)

        if not spec:
            if mcp_count == 0:
                logger.error("No OpenAPI spec or MCP tools available to sync.")
            return mcp_count

        parsed_tools = connector.parse_spec(spec)
        openapi_count = 0
        for tool in parsed_tools:
            # If not already registered via MCP, register from OpenAPI
            if tool.name not in self._tools:
                self.register(tool)
                openapi_count += 1

        logger.info(f"Successfully synced {openapi_count} supplemental tools from INU Portal OpenAPI spec (MCP: {mcp_count})")
        return mcp_count + openapi_count

    async def initialize_all_tools(self) -> None:
        """Initialize internal OpenAPI tools, INUChat RAG knowledge tool, Library real-time tool, Campus Watch tool, and external Client Action tools."""
        # 1. Register InuChat Knowledge Tool
        self.register(InuAiKnowledgeTool())
        # 2. Register Library Real-time Public Seat Tool
        self.register(LibrarySeatTool())
        # 3. Register Campus Watch / Seat Sniper Tool
        self.register(CampusWatchTool())
        # 4. Register Notification & Settings Tools
        self.register(ManageReminderTool())
        self.register(DailyBriefTool())
        self.register(NoticeKeywordTool())
        self.register(MySettingsTool())
        from app.tools.agent_self_tools import (
            ManageAgentJobsTool,
            ManageAgentMemoryTool,
            ManageAgentOpenLoopsTool,
            ManageAgentProfileTool,
        )
        self.register(ManageAgentProfileTool())
        self.register(ManageAgentMemoryTool())
        self.register(ManageAgentOpenLoopsTool())
        self.register(ManageAgentJobsTool())
        from app.tools.agent_job_tool import ScheduleAgentJobTool
        self.register(ScheduleAgentJobTool())
        # 4-1. Register INU Site Directory & Agentic Browse Tools
        self.register(CampusSiteDirectoryTool())
        self.register(CampusWebFetchTool())
        self.register(CampusClientBrowseTool())
        self.register(ReadSiteGuideTool())
        # 5. Register Client Action Tools
        self.register_client_action_rules()
        # 6. Register OpenAPI Tools
        await self.sync_inu_portal_tools()
        # 7. 앱 API를 묶은 도구(OpenAPI 도구가 있어야 만든다)
        self.register_app_composite_tools()

    def register_app_composite_tools(self) -> int:
        """앱 시간표 목록·상세 API가 있으면 둘을 한 번에 부르는 app_semester_timetable을 등록한다."""
        from app.tools.app_timetable import AppSemesterTimetableTool

        list_tool = self._tools.get("api_getTimeTables")
        detail_tool = self._tools.get("api_getTimeTableDetail")
        if list_tool is None or detail_tool is None:
            return 0
        self.register(AppSemesterTimetableTool(list_tool, detail_tool))
        return 1


tool_registry = ToolRegistry()
