"""Tests for issue #261 (ambient hint budget 1400 and streaming internal menu code guard)."""
import pytest

from app.agent.loop_step import _build_ambient_site_hint
from app.agent.output_guard import _TokenSanitizer, sanitize_user_facing_text
from app.agent.state import AgentTask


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
@pytest.mark.parametrize(
    "snippet",
    [
        "(메뉴 ID: M001964)",
        "(메뉴 코드: M003360)",
        "(메뉴 번호: M001234)",
        "메뉴 ID: M001964",
        "메뉴 코드: M003360",
        "(또는 M001964)",
        "M003899",
    ],
)
def test_token_sanitizer_strips_menu_code_variants_without_partial_leak(chunk_size: int, snippet: str):
    raw = f"경로: 조회 {snippet} 링크: https://erp.inu.ac.kr:8443/nx/#menu=M001964"
    out = _stream_sanitize(raw, chunk_size)
    assert "메뉴 ID" not in out
    assert "메뉴 코드" not in out
    assert "메뉴 번호" not in out
    assert "(또는" not in out
    assert "M003899" not in out
    assert "M001234" not in out
    assert "M003360" not in out
    assert "M001964)" not in out
    assert "https://erp.inu.ac.kr:8443/nx/#menu=M001964" in out


def test_sanitize_user_facing_text_matches_streaming_menu_code_guard():
    raw = "경로: 졸업유예취소신청 (메뉴 코드: M003360) https://erp.inu.ac.kr:8443/nx/#menu=M003360"
    out = sanitize_user_facing_text(raw)
    assert "M003360)" not in out
    assert "메뉴 코드" not in out
    assert "https://erp.inu.ac.kr:8443/nx/#menu=M003360" in out


def test_ambient_site_hint_retains_portal_site_and_guide_excerpt():
    t_adv = AgentTask(
        task_id="t1",
        user_id="u1",
        messages=[{"role": "user", "content": "내 담임교수님 누구고 연구실 어디야"}],
    )
    h_adv = _build_ambient_site_hint(t_adv)
    assert "인천대학교 통합정보시스템" in h_adv
    assert "action_portal_get_academic_record" in h_adv

    t_defer = AgentTask(
        task_id="t2",
        user_id="u1",
        messages=[
            {"role": "user", "content": "혹시 졸업유예 하려면 어디로 들어가?"},
            {"role": "user", "content": "신청했다가 취소하는 메뉴도 따로 있음?"},
        ],
    )
    h_defer = _build_ambient_site_hint(t_defer)
    assert len(h_defer) > 900
    assert len(h_defer) <= 1400
    assert "인천대학교 통합정보시스템" in h_defer
    assert "[portal 가이드 발췌]" in h_defer
    assert "졸업유예취소신청" in h_defer
