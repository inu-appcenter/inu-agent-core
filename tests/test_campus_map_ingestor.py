"""공식 캠퍼스맵(/inu/739/subview.do) JSON API 수집기 단위 테스트."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.crawler.campus_map_ingestor import (
    extract_ctgr_seqs,
    format_campus_map_body,
    ingest_official_campus_map,
    is_official_campus_map_url,
    parse_facility_html,
)

SAMPLE_FACILITY_HTML = """
<dl> <dt>BF01</dt> <dd>
<ul>
<li><span>B101</span>종합상황실</li>
<li><span>B103</span>기사대기실</li>
</ul> </dd> </dl>
<dl> <dt>FL01</dt> <dd>
<ul>
<li><span>101</span>입학관리과</li>
<li><span>104</span>학사과</li>
</ul> </dd> </dl>
"""


def test_parse_facility_html_formats_floors_and_rooms():
    lines = parse_facility_html(SAMPLE_FACILITY_HTML)
    assert lines == [
        "지하 1층: B101호 종합상황실, B103호 기사대기실",
        "1층: 101호 입학관리과, 104호 학사과",
    ]


def test_extract_ctgr_seqs_and_url_matching():
    html = '<a class="ctgr-btn" data-ctgr-seq="8">송도</a><a class="ctgr-btn" data-ctgr-seq="10">미추홀</a>'
    assert extract_ctgr_seqs(html) == ["8", "10"]
    assert extract_ctgr_seqs("<html></html>") == ["8", "10", "9"]

    assert is_official_campus_map_url("https://www.inu.ac.kr/inu/739/subview.do") is True
    assert is_official_campus_map_url("https://law.inu.ac.kr/inu/739/subview.do") is False
    assert is_official_campus_map_url("https://www.inu.ac.kr/inu/739/subview.do?artclSeq=9") is False


def test_format_campus_map_body_includes_metadata_and_rooms():
    item = {"artclSeq": 9, "artclNm": "01.대학본부", "latitude": "37.3768", "longitude": "126.6347"}
    detail = {
        "artclNm": "01.대학본부",
        "ctgrNm": "송도캠퍼스",
        "artclPlc": "송도 1호관",
        "telno": "032-835-8114",
        "artclCn": "<p>본부 건물</p>",
        "facilityCn": SAMPLE_FACILITY_HTML,
    }
    title, headings, body = format_campus_map_body(item, detail)
    assert title == "[캠퍼스맵] 01.대학본부 (송도캠퍼스)"
    assert "01.대학본부" in headings
    assert "위치: 송도 1호관" in body
    assert "전화번호: 032-835-8114" in body
    assert "좌표: 37.3768, 126.6347" in body
    assert "1층: 101호 입학관리과, 104호 학사과" in body


class _FakeNestedTx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, site):
        self._site = site
        self.committed = False
        self.added = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def begin_nested(self):
        return _FakeNestedTx()

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        return None

    async def execute(self, stmt):
        sql_text = str(stmt)
        if "crawl_frontier" in sql_text:
            return SimpleNamespace(scalar_one_or_none=lambda: None)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [self._site]))

    async def commit(self):
        self.committed = True


@pytest.mark.asyncio
async def test_ingest_official_campus_map_indexes_and_skips_unchanged():
    site = SimpleNamespace(site_id="www", site_name="인천대학교", host="www.inu.ac.kr", enabled=True)
    fake_session = _FakeSession(site)

    async def fake_get(url, headers=None):
        return httpx.Response(200, text='<a data-ctgr-seq="8">송도</a>')

    async def fake_post(url, data=None, headers=None):
        if url.endswith("/8/artclList.do"):
            return httpx.Response(
                200,
                json=[{"artclSeq": 9, "ctgrSeq": 8, "artclNm": "01.대학본부", "latitude": "37.37", "longitude": "126.63"}],
            )
        if url.endswith("/9/artclDetailView.do"):
            return httpx.Response(
                200,
                json={
                    "ctgrNm": "송도캠퍼스",
                    "artclNm": "01.대학본부",
                    "artclPlc": None,
                    "telno": None,
                    "artclCn": "<p><br></p>",
                    "facilityCn": SAMPLE_FACILITY_HTML,
                },
            )
        return httpx.Response(404)

    fake_client = SimpleNamespace(get=fake_get, post=fake_post)
    fake_embedder = SimpleNamespace(embed=AsyncMock(return_value=[[0.1, 0.2]]))

    with patch(
        "app.crawler.campus_map_ingestor.index_html_page",
        new=AsyncMock(
            side_effect=[
                SimpleNamespace(changed=True),
                SimpleNamespace(changed=False),
            ]
        ),
    ) as mock_idx:
        stats1 = await ingest_official_campus_map(
            lambda: fake_session,
            embedder=fake_embedder,
            http_client=fake_client,
        )
        stats2 = await ingest_official_campus_map(
            lambda: fake_session,
            embedder=fake_embedder,
            http_client=fake_client,
        )

    assert stats1 == {"total": 1, "indexed": 1, "unchanged": 0, "failed": 0}
    assert stats2 == {"total": 1, "indexed": 0, "unchanged": 1, "failed": 0}
    assert fake_session.committed is True
    called_kwargs = mock_idx.call_args_list[0].kwargs
    assert called_kwargs["frontier_item"].canonical_url == "https://www.inu.ac.kr/inu/739/subview.do?artclSeq=9"
    assert "101호 입학관리과" in called_kwargs["extracted"].body_text
