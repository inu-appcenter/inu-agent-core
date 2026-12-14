import asyncio
from datetime import date

from app.agent.policy import find_date_weekday_mismatch, is_lms_query
from app.agent.skills import MAX_GUIDE_CHARS, ReadSiteGuideTool


def test_reverse_weekday_date_mismatch_detected():
    today = date(2026, 12, 14)

    err = find_date_weekday_mismatch("이번 주 일요일(12/21)의 과제 내역입니다.", today=today)
    assert err is not None
    assert "월요일" in err

    assert find_date_weekday_mismatch("이번 주 일요일(12/20)의 과제 내역입니다.", today=today) is None


def test_is_lms_query():
    assert is_lms_query("이러닝 접속 어떻게 해?")
    assert is_lms_query("LMS 출석 기준 알려줘")
    assert is_lms_query("사이버캠퍼스 문의처")
    assert not is_lms_query("학식 메뉴 알려줘")


def test_campus_and_dorm_guides_updated_within_limit():
    tool = ReadSiteGuideTool()
    campus_guide = asyncio.run(tool.execute({"site_id": "campus_places"}, {}))["guide"]
    dorm_guide = asyncio.run(tool.execute({"site_id": "dorm"}, {}))["guide"]

    assert "아카데미로 119" in campus_guide
    assert "1·2번 출구" in campus_guide
    assert "23:00" in dorm_guide
    assert "벌점" in dorm_guide
    assert len(campus_guide) <= MAX_GUIDE_CHARS
    assert len(dorm_guide) <= MAX_GUIDE_CHARS
