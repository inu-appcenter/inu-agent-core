"""Tests for issue #265 (eliminating empty menu-code label lines, bold-colon variants, and bounding tail-hold regex)."""
import time

import pytest

from app.agent.output_guard import (
    _STREAM_TAIL_HOLD_RE,
    _TokenSanitizer,
    sanitize_user_facing_text,
)


def _stream_sanitize(raw: str, chunk_size: int) -> str:
    san = _TokenSanitizer()
    parts = []
    for i in range(0, len(raw), chunk_size):
        out = san.feed(raw[i : i + chunk_size])
        if out:
            parts.append(out)
    tail = san.flush()
    if tail:
        parts.append(tail)
    return "".join(parts)


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 5, 7, 13, 50])
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("- 포털 메뉴 코드: M003245\n- 직접 이동: 바로가기", "- 직접 이동: 바로가기"),
        ("메뉴명: 졸업유예신청\n포털 메뉴 코드: `M003245`\n직접 이동: 바로가기", "메뉴명: 졸업유예신청\n직접 이동: 바로가기"),
        ("메뉴명: 졸업유예신청\n포털 메뉴 코드:\n직접 이동: 바로가기", "메뉴명: 졸업유예신청\n직접 이동: 바로가기"),
        ("- **ERP 메뉴 ID**: M001964\n- 안내", "- 안내"),
        ("**포털 메뉴 코드:** M003245\n다음", "다음"),
        ("**포털 메뉴 코드:**\n다음", "다음"),
        ("- **포털 메뉴 코드:** `M003245`\n다음", "다음"),
        ("경로: (포털 메뉴 코드: `M003360`) 확인", "경로:  확인"),
        (
            "메뉴명: 졸업유예신청\n- **메뉴 코드**: ``\n직접 이동: https://erp.inu.ac.kr:8443/nx/#menu=M003245",
            "메뉴명: 졸업유예신청\n직접 이동: https://erp.inu.ac.kr:8443/nx/#menu=M003245",
        ),
    ],
)
def test_token_sanitizer_strips_menu_code_labels_and_lines_exact(chunk_size, raw, expected):
    assert _stream_sanitize(raw, chunk_size) == expected


def test_sanitize_user_facing_text_strips_menu_code_labels_and_preserves_valid_lines():
    raw = (
        "- 포털 메뉴 경로: 학사행정\n"
        "- 메뉴명: 졸업유예신청\n"
        "- **포털 메뉴 코드**: `M003245`\n"
        "**포털 메뉴 코드:** M003245\n"
        "**포털 메뉴 코드:**\n"
        "ERP 메뉴 ID:\n"
        "링크: https://erp.inu.ac.kr:8443/nx/#menu=M003245 BM003351\n"
        "포털에 로그인하세요"
    )
    out = sanitize_user_facing_text(raw)
    assert out == (
        "- 포털 메뉴 경로: 학사행정\n"
        "- 메뉴명: 졸업유예신청\n"
        "링크: https://erp.inu.ac.kr:8443/nx/#menu=M003245 BM003351\n"
        "포털에 로그인하세요"
    )


def test_stream_tail_hold_regex_linear_on_whitespace_after_menu():
    for sample in (
        "메뉴" + " " * 4000 + "X",
        "포털" + " " * 4000 + "X",
        "-" + " " * 4000 + "X",
        "*" * 4000 + "X",
    ):
        t0 = time.perf_counter()
        _STREAM_TAIL_HOLD_RE.search(sample)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert elapsed_ms < 20.0
