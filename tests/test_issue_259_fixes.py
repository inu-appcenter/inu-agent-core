"""Tests for issue #259 (backtick URL guard, Korean suffix stemming, proximity site matching, ERP hint, mid-stream fallback guard)."""
from unittest.mock import AsyncMock

import pytest

from app.agent.loop_step import _build_ambient_site_hint, stream_model_step
from app.agent.output_guard import _TokenSanitizer, sanitize_user_facing_text
from app.agent.skills import match_skill_excerpts
from app.agent.state import AgentTask
from app.tools.campus_site_directory import CampusSiteDirectoryTool


def _stream_sanitize(raw: str, chunk_size: int) -> str:
    sanitizer = _TokenSanitizer()
    chunks = []
    for i in range(0, len(raw), chunk_size):
        out = sanitizer.feed(raw[i : i + chunk_size])
        if out:
            chunks.append(out)
    tail = sanitizer.flush()
    if tail:
        chunks.append(tail)
    return "".join(chunks)


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 5, 7, 13, 50])
def test_token_sanitizer_unwraps_backtick_urls_and_forbidden_domains(chunk_size: int):
    raw = (
        "수강신청 사이트(`sugang.inu.ac.kr`)와 `https://sugang.inu.ac.kr/login`, "
        "`<https://sugang.inu.ac.kr>`, `<HTTPS://SUGANG.INU.AC.KR/LOGIN>`, "
        "`www.sugang.inu.ac.kr`, `sugang.inu.ac.kr.`, "
        "`[수강신청](https://sugang.inu.ac.kr)`, `[sugang.inu.ac.kr](https://sugang.inu.ac.kr)`, "
        "구 이러닝(`cyber.inu.ac.kr`)은 제외하고, "
        "통합정보시스템(`https://erp.inu.ac.kr:8443/nx/`)을 이용하세요."
    )
    result = _stream_sanitize(raw, chunk_size)

    assert "`sugang" not in result
    assert "https://sugang" not in result.lower()
    assert "www.sugang" not in result.lower()
    assert "`cyber" not in result
    assert "https://cyber" not in result.lower()
    assert "`[수강신청]" not in result
    assert "`https://erp" not in result
    assert "(sugang.inu.ac.kr)" in result
    assert "sugang.inu.ac.kr." in result
    assert "(cyber.inu.ac.kr)" in result
    assert "https://erp.inu.ac.kr:8443/nx/" in result


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 5, 7, 13, 50])
def test_token_sanitizer_strips_fenced_and_double_backtick_forbidden_urls(chunk_size: int):
    for sample in ("```https://sugang.inu.ac.kr```", "``https://sugang.inu.ac.kr``"):
        assert "https://" not in _stream_sanitize(sample, chunk_size).lower()
        assert "sugang.inu.ac.kr" in _stream_sanitize(sample, chunk_size)
        assert "https://" not in sanitize_user_facing_text(sample).lower()


def test_sanitize_user_facing_text_preserves_evil_lookalike_and_strips_backticks():
    text = (
        "주의: `https://sugang.inu.ac.kr.evil.com` 와 "
        "`[수강신청](https://sugang.inu.ac.kr)` 및 "
        "`https://lms.inu.ac.kr`, `www.cyber.inu.ac.kr`, `sugang.inu.ac.kr.` 확인"
    )
    out = sanitize_user_facing_text(text)
    assert "https://sugang.inu.ac.kr.evil.com" in out
    assert "[수강신청]" not in out
    assert "`sugang" not in out
    assert "www.cyber" not in out
    assert "sugang.inu.ac.kr." in out
    assert "https://lms.inu.ac.kr" in out
    assert "`https://lms.inu.ac.kr`" not in out


@pytest.mark.asyncio
async def test_match_related_sites_and_execute_parity():
    advisor_sites = [s["site_id"] for s in CampusSiteDirectoryTool.match_related_sites("내 담임교수님 누구고 연구실 어디야")]
    assert "portal" in advisor_sites
    assert "family_safetylabs" not in advisor_sites

    assert "fm" not in [s["site_id"] for s in CampusSiteDirectoryTool.match_related_sites("내 다음 수업 강의실 어디야")]
    assert "fm" not in [s["site_id"] for s in CampusSiteDirectoryTool.match_related_sites("강의실이 어딘데 예약 도서관")]
    assert "fm" not in [s["site_id"] for s in CampusSiteDirectoryTool.match_related_sites("강의실이 어디야? 책 빌리고 싶은데")]
    assert "fm" not in [s["site_id"] for s in CampusSiteDirectoryTool.match_related_sites("대여한 우산 강의실에 두고 왔어")]
    assert "family_safetylabs" not in [s["site_id"] for s in CampusSiteDirectoryTool.match_related_sites("연구실 찾아줘 안전하게")]
    assert "starinu" not in [s["site_id"] for s in CampusSiteDirectoryTool.match_related_sites("이거랑 저거랑 비교해")]
    assert "family_safetylabs" not in [s["site_id"] for s in CampusSiteDirectoryTool.match_related_sites("연구로 바빠서 휴학할까")]

    assert "fm" in [s["site_id"] for s in CampusSiteDirectoryTool.match_related_sites("동아리 행사 때문에 빈 강의실 빌리려는데 어디서 예약해?")]
    assert "family_safetylabs" in [s["site_id"] for s in CampusSiteDirectoryTool.match_related_sites("실험실 들어가려면 안전교육 들어야 한다는데 어디서 들음?")]

    tool = CampusSiteDirectoryTool()
    res_cls = await tool.execute({"query": "내 다음 수업 강의실 어디야"}, {"agent_browser": False})
    assert "fm" not in [m["site_id"] for m in res_cls["matches"]]
    res_adv = await tool.execute({"query": "내 담임교수님 누구고 연구실 어디야"}, {"agent_browser": False})
    adv_ids = [m["site_id"] for m in res_adv["matches"]]
    assert "portal" in adv_ids and adv_ids.index("portal") == 0


def test_match_skill_excerpts_ko_stems_and_ambient_erp_hint():
    defer_excerpts = match_skill_excerpts("혹시 졸업유예 하려면 어디로 들어가? 신청했다가 취소하는 메뉴도 따로 있음?", max_lines=2)
    assert all(len(e["lines"]) <= 2 for e in defer_excerpts)
    defer_text = "\n".join("\n".join(e["lines"]) for e in defer_excerpts)
    assert "졸업유예취소신청" in defer_text

    cert_excerpts = match_skill_excerpts("근로내역증명서랑 사회공헌활동확인서 둘 다 같은 메뉴야?")
    cert_text = "\n".join("\n".join(e["lines"]) for e in cert_excerpts)
    assert "근로내역증명서출력" in cert_text
    assert "사회공헌활동확인서발급" in cert_text

    ac_excerpts = match_skill_excerpts("강의실 에어컨 물 새는데 학교에 신고하는 데 있어?")
    ac_text = "\n".join("\n".join(e["lines"]) for e in ac_excerpts)
    assert "시설유지보수고장신고" in ac_text

    task = AgentTask(task_id="t1", user_id="u1", messages=[{"role": "user", "content": "강의실 에어컨 물 새는데 학교에 신고하는 데 있어?"}])
    hint = _build_ambient_site_hint(task)
    assert "https://erp.inu.ac.kr:8443/nx/#menu=<메뉴ID>" in hint


@pytest.mark.asyncio
async def test_stream_model_step_fallback_respects_hold_flag():
    async def _failing_stream(**kwargs):
        yield ("content_chunk", "부분 응답 ")
        raise TimeoutError("mid-stream timeout")

    fallback = AsyncMock(return_value={"content": "대체 응답"})
    with pytest.raises(RuntimeError, match="mid-stream timeout"):
        async for _ in stream_model_step(
            messages=[{"role": "user", "content": "test"}],
            tool_schemas=[],
            hold=False,
            stream_chat_with_tools_fn=_failing_stream,
            chat_with_tools_fn=fallback,
        ):
            pass
    assert fallback.await_count == 0

    fallback_held = AsyncMock(return_value={"content": "대체 응답"})
    results = [
        ev
        async for ev in stream_model_step(
            messages=[{"role": "user", "content": "test"}],
            tool_schemas=[],
            hold=True,
            stream_chat_with_tools_fn=_failing_stream,
            chat_with_tools_fn=fallback_held,
        )
    ]
    assert fallback_held.await_count == 1
    assert any(
        resp == {"content": "대체 응답"} and s_flag is False and h_buf == []
        for _, resp, s_flag, h_buf in results
        if resp is not None
    )
