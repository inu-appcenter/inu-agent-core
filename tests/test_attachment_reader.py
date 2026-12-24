"""첨부파일 텍스트 추출기(PDF, HWPX, HWP v5, DOCX) 및 헤더 파일명 파싱 테스트."""
from __future__ import annotations

import io
import zipfile

from app.crawler.attachment_reader import (
    MAX_ATTACHMENT_BYTES,
    detect_attachment_kind,
    extract_attachment_text,
    extract_filename_from_headers,
)


def _make_hwpx(text: str) -> bytes:
    buf = io.BytesIO()
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<hs:sec xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section" '
        'xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph">'
        f"<hp:p><hp:run><hp:t>{text}</hp:t></hp:run></hp:p>"
        "</hs:sec>"
    )
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Contents/section0.xml", xml.encode("utf-8"))
    return buf.getvalue()


def _make_docx(text: str) -> bytes:
    buf = io.BytesIO()
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body>"
        "</w:document>"
    )
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", xml.encode("utf-8"))
    return buf.getvalue()


def test_extract_filename_from_headers_rfc5987_and_fallback():
    hdr = "attachment; filename=\"fallback.pdf\"; filename*=UTF-8''2026%20%EC%9E%A5%ED%95%99%20%EC%95%88%EB%82%B4.pdf"
    assert extract_filename_from_headers("https://cse.inu.ac.kr/download.do?id=1", hdr) == "2026 장학 안내.pdf"
    assert extract_filename_from_headers("https://cse.inu.ac.kr/files/guide.hwpx", "") == "guide.hwpx"


def test_detect_attachment_kind():
    assert detect_attachment_kind("guide.pdf", "application/octet-stream") == "pdf"
    assert detect_attachment_kind("notice", "application/pdf; charset=utf-8") == "pdf"
    assert detect_attachment_kind("guide.pdf", "text/html; charset=utf-8") is None
    assert detect_attachment_kind("form.hwpx", "") == "hwpx"
    assert detect_attachment_kind("form.hwp", "") == "hwp"
    assert detect_attachment_kind("notice", "application/x-hwp") == "hwp"
    assert detect_attachment_kind("plan.docx", "") == "docx"
    assert detect_attachment_kind("index.html", "text/html") is None


def test_decode_hwp_para_text_skips_16b_inline_control_and_lone_surrogate():
    import struct
    from app.crawler.attachment_reader import _decode_hwp_para_text

    # '안' + inline control 9 (tab, 16 bytes total) + lone high surrogate + '녕'
    payload = struct.pack("<H", ord("안"))
    payload += struct.pack("<H", 9) + b"\x41\x00" * 7
    payload += struct.pack("<H", 0xD800)
    payload += struct.pack("<H", ord("녕"))
    assert _decode_hwp_para_text(payload) == "안\t녕"


def test_extract_hwpx_and_docx_text():
    hwpx = _make_hwpx("2026학년도 1학기 국가장학금 신청 기간 안내")
    res_hwpx = extract_attachment_text(hwpx, "notice.hwpx")
    assert res_hwpx.skipped_reason == ""
    assert res_hwpx.kind == "hwpx"
    assert "국가장학금" in res_hwpx.text

    docx = _make_docx("컴퓨터공학부 졸업작품 발표 일정")
    res_docx = extract_attachment_text(docx, "schedule.docx")
    assert res_docx.skipped_reason == ""
    assert res_docx.kind == "docx"
    assert "졸업작품" in res_docx.text


def test_extract_skips_roster_and_oversized_and_trims_appendix():
    res_roster = extract_attachment_text(b"fake", "2026_장학생_선발자 명단.pdf", "application/pdf")
    assert "명단" in res_roster.skipped_reason

    res_big = extract_attachment_text(b"x" * (MAX_ATTACHMENT_BYTES + 1), "big.pdf", "application/pdf")
    assert "10MB" in res_big.skipped_reason

    body = "가" * 3100 + "\n붙임 1. 개인정보 수집 동의서\n성명: ____"
    res_trim = extract_attachment_text(_make_hwpx(body), "guide.hwpx")
    assert "개인정보 수집 동의서" not in res_trim.text
    assert len(res_trim.text) == 3100


def test_extract_unsupported_returns_skipped_reason():
    res = extract_attachment_text(b"abc", "archive.zip", "application/zip")
    assert res.skipped_reason != ""
