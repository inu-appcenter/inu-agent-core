import asyncio
from datetime import date

from app.agent import dates as agent_dates
from app.agent.campus_sites import STATIC_PAGES
from app.agent.policy import (
    find_date_weekday_mismatch,
    has_date_reference,
    is_factual_campus_query,
    needs_factual_tool_check,
)
from app.tools.notification_tools import ManageReminderTool


def test_static_pages_include_job_and_certificate_urls():
    urls_by_kw = {}
    for keywords, _title, url in STATIC_PAGES:
        for kw in keywords:
            urls_by_kw.setdefault(kw, set()).add(url)

    assert "https://job.inu.ac.kr/job/11789/subview.do" in urls_by_kw["채용공고"]
    assert "https://job.inu.ac.kr/job/11783/subview.do" in urls_by_kw["취업"]
    assert "https://job.inu.ac.kr/job/11779/subview.do" in urls_by_kw["현장실습"]
    assert "https://job.inu.ac.kr/job/11792/subview.do" in urls_by_kw["취업박람회"]
    assert "https://www.inu.ac.kr/inu/638/subview.do" in urls_by_kw["자동발급기"]


def test_factual_campus_query_and_unverified_claim_detection():
    assert is_factual_campus_query("이러닝 접속 어떻게 해?")
    assert is_factual_campus_query("인천대입구역 몇 번 출구로 나가야 해?")
    assert is_factual_campus_query("자동발급기 어디 있어?")
    assert not is_factual_campus_query("안녕하세요")

    assert needs_factual_tool_check("https://lms.inu.ac.kr 로 접속하세요.")
    assert needs_factual_tool_check("인천대입구역 4번 출구로 나오면 됩니다.")
    assert needs_factual_tool_check("송도동 113 주소로 보내시면 됩니다.")
    assert needs_factual_tool_check("자동발급기는 학생회관 1층에 있습니다.")
    assert not needs_factual_tool_check("확인해 드릴까요?")


def test_find_date_weekday_mismatch_catches_errors_and_allows_valid():
    today = date(2026, 12, 14)

    err1 = find_date_weekday_mismatch("12월 26일(금)에 알려드릴까요?", today=today)
    assert err1 is not None and "토요일" in err1

    err2 = find_date_weekday_mismatch("12월 25일(목)로 설정할까요?", today=today)
    assert err2 is not None and "금요일" in err2

    err3 = find_date_weekday_mismatch("이번 주 일요일(12월 21일(일))에 알림", today=today)
    assert err3 is not None and "월요일" in err3

    assert find_date_weekday_mismatch("12월 20일(일)과 2026-12-25(금)입니다.", today=today) is None
    assert has_date_reference("다음 주 금요일에 리마인더 걸어줘")
    assert not has_date_reference("학식 메뉴 알려줘")


def test_manage_reminder_rejects_past_target_date(monkeypatch):
    monkeypatch.setattr(agent_dates, "today_kst", lambda: date(2026, 12, 14))
    tool = ManageReminderTool()
    res = asyncio.run(
        tool.execute(
            {
                "action": "CREATE",
                "title": "과제 제출",
                "repeatType": "ONCE",
                "targetDate": "2026-12-13",
                "targetTime": "09:00",
                "targetTool": "REMINDER",
            },
            {"auth": "dummy-token"},
        )
    )
    assert "error" in res
    assert "이미 지난 날짜" in res["error"]
