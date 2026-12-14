import asyncio
from datetime import date

from app.agent.campus_sites import STATIC_PAGES
from app.agent.observation import enrich_tool_observation
from app.agent.output_guard import sanitize_user_facing_text
from app.agent.policy import tool_auth_kind
from app.agent.prompts import build_agent_system_prompt
from app.agent.skills import ReadSiteGuideTool, guide_exists, guide_index


def test_lms_guide_registered_and_readable():
    assert guide_exists("lms")
    ids = {g["site_id"] for g in guide_index()}
    assert "lms" in ids

    tool = ReadSiteGuideTool()
    res = asyncio.run(tool.execute({"site_id": "lms"}, {}))
    guide = res["guide"]
    assert "cyber.inu.ac.kr" in guide
    assert "032-835-9597" in guide
    assert "코스모스" in guide


def test_updated_site_guides_contain_key_paths():
    tool = ReadSiteGuideTool()
    job_guide = asyncio.run(tool.execute({"site_id": "job"}, {}))["guide"]
    campus_guide = asyncio.run(tool.execute({"site_id": "campus_places"}, {}))["guide"]
    cafeteria_guide = asyncio.run(tool.execute({"site_id": "cafeteria"}, {}))["guide"]

    assert "/job/11792/subview.do" in job_guide
    assert "/inu/857/subview.do" in campus_guide
    assert "/inu/1475/subview.do" in campus_guide
    assert "/inu/8007/subview.do" in campus_guide
    assert "032-835-9798" in cafeteria_guide
    assert "제1기숙사식당" in cafeteria_guide


def test_static_pages_cover_health_directions_and_parking():
    urls_by_kw = {}
    for keywords, _title, url in STATIC_PAGES:
        for kw in keywords:
            urls_by_kw.setdefault(kw, set()).add(url)

    assert "https://www.inu.ac.kr/inu/857/subview.do" in urls_by_kw["보건진료소"]
    assert "https://www.inu.ac.kr/inu/8007/subview.do" in urls_by_kw["도로명주소"]
    assert "https://www.inu.ac.kr/inu/1475/subview.do" in urls_by_kw["미추홀캠퍼스"]
    assert "https://www.inu.ac.kr/inu/642/subview.do" in urls_by_kw["주차"]
    assert "https://www.inu.ac.kr/inu/642/subview.do" in urls_by_kw["생협"]


def test_system_prompt_includes_two_week_calendar():
    prompt = build_agent_system_prompt("WEB", True)
    assert "이번 주 달력:" in prompt
    assert "다음 주 달력:" in prompt
    for line in prompt.splitlines():
        if line.startswith("- 이번 주 달력:") or line.startswith("- 다음 주 달력:"):
            assert len(line.split(",")) == 7


def test_cafeteria_observation_adds_operating_hours_hint_on_empty_or_weekend():
    out_empty = enrich_tool_observation("api_cafeteria", {"day": 3}, "[]", today=date(2026, 12, 14))
    assert "[식단 날짜 기준]" in out_empty
    assert "[운영시간 확인]" in out_empty

    out_weekend = enrich_tool_observation(
        "api_cafeteria",
        {"day": 7},
        '{"menus": ["백반"]}',
        today=date(2026, 12, 14),
    )
    assert "[운영시간 확인]" in out_weekend

    out_weekday = enrich_tool_observation(
        "api_cafeteria",
        {"day": 1},
        '{"menus": ["백반"]}',
        today=date(2026, 12, 14),
    )
    assert "[식단 날짜 기준]" in out_weekday
    assert "[운영시간 확인]" not in out_weekday


def test_intip_auth_tools_include_my_settings_and_report_list():
    assert tool_auth_kind("api_action_my_settings") == "intip"
    assert tool_auth_kind("api_getReportList") == "intip"


def test_output_guard_strips_thought_tokens():
    assert sanitize_user_facing_text(":thought 내부 생각\n안녕하세요") == "안녕하세요"
    assert sanitize_user_facing_text("확인했어요 :thought") == "확인했어요"
    assert sanitize_user_facing_text("thought\n답변입니다") == "답변입니다"
