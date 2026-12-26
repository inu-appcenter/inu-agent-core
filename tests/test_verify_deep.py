"""2단계 자율 Tool-Calling 심층 검증기 단위 테스트."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.verify.corpus import deduplicate_pages
from app.verify.deep_verifier import (
    is_allowed_deep_url,
    run_deep_verification,
    select_deep_verify_targets,
)
from app.verify.schemas import (
    DeepVerifyConfig,
    SourceSpec,
    VerifyEvidence,
    VerifyJobRequest,
    VerifyProposal,
)

SAMPLE_SCHEMA = {
    "type": "object",
    "required": ["name", "locationLabel"],
    "properties": {
        "name": {"type": "string", "minLength": 1},
        "locationLabel": {"type": "string", "minLength": 1},
        "roomNumber": {"type": ["string", "null"]},
        "recommendation": {"type": ["string", "null"]},
    },
    "additionalProperties": False,
}


def _make_req(**overrides) -> VerifyJobRequest:
    base = {
        "jobId": "job-deep-1",
        "domain": "CAMPUS_MAP",
        "mode": "BOTH",
        "callbackUrl": "http://localhost:8080/internal/data-proposals/callback",
        "source": SourceSpec(pathPatterns=["%/inu/642/subview.do"]),
        "itemSchema": SAMPLE_SCHEMA,
        "instructions": "기존 매장과 공식 원문을 비교하세요.",
        "currentItems": [
            {"id": 53, "name": "Café Dream 도서관", "locationLabel": "6호관"},
            {"id": 60, "name": "쉐푸드", "locationLabel": "11호관"},
            {"id": 70, "name": "GS25 공대점", "locationLabel": "8호관"},
        ],
        "deepVerify": DeepVerifyConfig(enabled=True, maxItems=2, maxTurnsPerItem=3, timeoutPerItemSeconds=5.0),
    }
    base.update(overrides)
    return VerifyJobRequest(**base)


def _make_proposal(
    target_id: str,
    *,
    quote_verified: bool = True,
    recommendation: str | None = None,
    dedup_key: str = "k1",
) -> VerifyProposal:
    pv = {"name": "매장", "locationLabel": "6호관", "roomNumber": None, "recommendation": recommendation}
    return VerifyProposal(
        action="UPDATE",
        targetId=target_id,
        previousValue={"id": int(target_id), "name": "매장", "locationLabel": "6호관"},
        proposedValue=pv,
        evidence=VerifyEvidence(
            sourceUrl="https://www.inu.ac.kr/inu/642/subview.do",
            contentHash="h0",
            quote="원문",
            quoteVerified=quote_verified,
        ),
        reason="1단계 제안",
        confidence="LOW" if not quote_verified else "MEDIUM",
        dedupKey=dedup_key,
    )


def test_is_allowed_deep_url_allows_official_and_blocks_ssrf():
    approved = {"www.official-partner.kr"}
    extra = {"coop.example.org"}

    assert is_allowed_deep_url("https://www.inu.ac.kr/inu/642/subview.do", approved, extra)[0] is True
    assert is_allowed_deep_url("https://inucoop.com/menu", approved, extra)[0] is True
    assert is_allowed_deep_url("https://www.inugbcenter.org/", approved, extra)[0] is True
    assert is_allowed_deep_url("https://www.official-partner.kr/info", approved, extra)[0] is True
    assert is_allowed_deep_url("https://coop.example.org/cafe", approved, extra)[0] is True

    # SSRF / 비허용 도메인 차단
    assert is_allowed_deep_url("https://evil.example.com/a", approved, extra)[0] is False
    assert is_allowed_deep_url("http://127.0.0.1:8080/internal", approved, extra)[0] is False
    assert is_allowed_deep_url("http://169.254.169.254/latest/meta-data/", approved, extra)[0] is False
    assert is_allowed_deep_url("http://localhost:8000/health", approved, extra)[0] is False
    assert is_allowed_deep_url("https://user:pass@www.inu.ac.kr/a", approved, extra)[0] is False
    assert is_allowed_deep_url("file:///etc/passwd", approved, extra)[0] is False


def test_select_deep_verify_targets_prioritizes_and_caps():
    req = _make_req(deepVerify=DeepVerifyConfig(enabled=True, maxItems=2, includeUnmentionedCurrentItems=True))
    proposals = [
        _make_proposal("53", quote_verified=True, recommendation="APPLY_PROPOSED", dedup_key="k53"),
        _make_proposal("60", quote_verified=False, recommendation="NEEDS_REVIEW", dedup_key="k60"),
    ]
    targets = select_deep_verify_targets(proposals, req, req.deepVerify)
    assert len(targets) == 2
    assert targets[0]["targetId"] == "60"
    assert targets[1]["kind"] == "CURRENT_ITEM"
    assert targets[1]["targetId"] == "70"


@pytest.mark.asyncio
async def test_deep_verify_search_fetch_submit_verdict_upgrades_proposal():
    base_page = deduplicate_pages(
        [
            SimpleNamespace(
                id=1,
                canonical_url="https://www.inu.ac.kr/inu/642/subview.do",
                host="www.inu.ac.kr",
                title="복지",
                body_text="학생식당 안내",
                content_hash="h0",
                crawled_at=datetime(2026, 12, 25, tzinfo=timezone.utc),
            )
        ]
    )
    req = _make_req(deepVerify=DeepVerifyConfig(enabled=True, maxItems=1, maxTurnsPerItem=3, timeoutPerItemSeconds=5.0))
    stage1 = [_make_proposal("53", quote_verified=False, recommendation="NEEDS_REVIEW", dedup_key="k53")]

    responses = [
        {
            "content": "",
            "tool_calls": [{"id": "t1", "name": "verify_campus_search", "arguments": {"query": "카페ING 도서관점"}}],
            "raw_message": {"role": "assistant", "content": None, "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "verify_campus_search", "arguments": "{}"}}]},
        },
        {
            "content": "",
            "tool_calls": [{"id": "t2", "name": "verify_fetch_url", "arguments": {"url": "https://www.inu.ac.kr/bbs/ui/999/artclView.do"}}],
            "raw_message": {"role": "assistant", "content": None, "tool_calls": [{"id": "t2", "type": "function", "function": {"name": "verify_fetch_url", "arguments": "{}"}}]},
        },
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "t3",
                    "name": "submit_verdict",
                    "arguments": {
                        "action": "UPDATE",
                        "proposedValue": {"name": "카페ING 도서관점", "locationLabel": "6호관 도서관", "roomNumber": "104호", "recommendation": "APPLY_PROPOSED"},
                        "quote": "카페ING 도서관점 6호관 도서관 104호 신규 오픈",
                        "sourceUrl": "https://www.inu.ac.kr/bbs/ui/999/artclView.do",
                        "reason": "공식 공지 원문 확인",
                        "confidence": "HIGH",
                    },
                }
            ],
            "raw_message": {"role": "assistant", "content": None, "tool_calls": [{"id": "t3", "type": "function", "function": {"name": "submit_verdict", "arguments": "{}"}}]},
        },
    ]
    idx = 0

    async def fake_llm(messages, tools):
        nonlocal idx
        out = responses[idx]
        idx += 1
        return out

    fake_search = AsyncMock(
        return_value={"results": [{"title": "오픈 안내", "url": "https://www.inu.ac.kr/bbs/ui/999/artclView.do", "score": 0.9}]}
    )
    fake_fetch = AsyncMock(
        return_value=("https://www.inu.ac.kr/bbs/ui/999/artclView.do", "오픈 안내", "카페ING 도서관점 6호관 도서관 104호 신규 오픈", "h999")
    )

    merged = await run_deep_verification(
        stage1,
        base_page,
        req,
        approved_hosts=set(),
        tool_llm_fn=fake_llm,
        search_fn=fake_search,
        fetch_fn=fake_fetch,
    )
    assert len(merged) == 1
    assert merged[0].deepVerified is True
    assert merged[0].deepTraceSteps == 3
    assert merged[0].deepTrace == [
        "검색: 카페ING 도서관점 (1건)",
        "조회: https://www.inu.ac.kr/bbs/ui/999/artclView.do",
        "판정: UPDATE",
    ]
    assert merged[0].evidence.quoteVerified is True
    assert merged[0].evidence.sourceUrl == "https://www.inu.ac.kr/bbs/ui/999/artclView.do"
    assert merged[0].proposedValue["name"] == "카페ING 도서관점"


@pytest.mark.asyncio
async def test_deep_verify_rejects_unvisited_url_and_fake_quote_preserving_stage1():
    base_page = deduplicate_pages(
        [
            SimpleNamespace(
                id=1,
                canonical_url="https://www.inu.ac.kr/inu/642/subview.do",
                host="www.inu.ac.kr",
                title="복지",
                body_text="실제 본문 내용",
                content_hash="h0",
                crawled_at=datetime(2026, 12, 25, tzinfo=timezone.utc),
            )
        ]
    )
    req = _make_req(deepVerify=DeepVerifyConfig(enabled=True, maxItems=1, maxTurnsPerItem=2, timeoutPerItemSeconds=5.0))
    stage1 = [_make_proposal("53", quote_verified=False, recommendation="NEEDS_REVIEW", dedup_key="k53")]

    responses = [
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "t1",
                    "name": "submit_verdict",
                    "arguments": {
                        "action": "UPDATE",
                        "proposedValue": {"name": "가짜카페", "locationLabel": "6호관", "roomNumber": None, "recommendation": "APPLY_PROPOSED"},
                        "quote": "방문하지 않은 URL",
                        "sourceUrl": "https://www.inu.ac.kr/never-visited",
                        "reason": "근거 없음",
                        "confidence": "HIGH",
                    },
                }
            ],
            "raw_message": {"role": "assistant", "content": None},
        },
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "t2",
                    "name": "submit_verdict",
                    "arguments": {
                        "action": "UPDATE",
                        "proposedValue": {"name": "가짜카페", "locationLabel": "6호관", "roomNumber": None, "recommendation": "APPLY_PROPOSED"},
                        "quote": "본문에 전혀 없는 지어낸 문장",
                        "sourceUrl": "https://www.inu.ac.kr/inu/642/subview.do",
                        "reason": "위조 인용",
                        "confidence": "HIGH",
                    },
                }
            ],
            "raw_message": {"role": "assistant", "content": None},
        },
    ]
    idx = 0

    async def fake_llm(messages, tools):
        nonlocal idx
        out = responses[idx]
        idx += 1
        return out

    merged = await run_deep_verification(
        stage1,
        base_page,
        req,
        approved_hosts=set(),
        tool_llm_fn=fake_llm,
    )
    assert len(merged) == 1
    assert merged[0].deepVerified is False
    assert merged[0].dedupKey == "k53"


@pytest.mark.asyncio
async def test_deep_verify_timeout_preserves_stage1():
    req = _make_req(deepVerify=DeepVerifyConfig(enabled=True, maxItems=1, maxTurnsPerItem=2, timeoutPerItemSeconds=5.0))
    stage1 = [_make_proposal("53", quote_verified=False, dedup_key="k53")]

    async def slow_llm(messages, tools):
        await asyncio.sleep(10.0)
        return {}

    # 테스트 속도 위해 timeout을 직접 낮춘 설정 대신 model_construct 사용
    fast_cfg = DeepVerifyConfig.model_construct(
        enabled=True,
        maxItems=1,
        maxTurnsPerItem=2,
        timeoutPerItemSeconds=0.05,
        includeUnmentionedCurrentItems=False,
        allowBrowserFallback=False,
        extraAllowedHosts=[],
    )
    req_fast = req.model_copy(update={"deepVerify": fast_cfg})

    merged = await run_deep_verification(
        stage1,
        [],
        req_fast,
        approved_hosts=set(),
        tool_llm_fn=slow_llm,
    )
    assert len(merged) == 1
    assert merged[0].dedupKey == "k53"
    assert merged[0].deepVerified is False


@pytest.mark.asyncio
async def test_deep_verify_rejects_create_on_existing_target_and_wrong_page_quote():
    page0 = deduplicate_pages(
        [
            SimpleNamespace(
                id=1,
                canonical_url="https://www.inu.ac.kr/inu/642/subview.do",
                host="www.inu.ac.kr",
                title="기준",
                body_text="첫 번째 페이지 본문",
                content_hash="h0",
                crawled_at=datetime(2026, 12, 25, tzinfo=timezone.utc),
            )
        ]
    )[0]
    page1 = deduplicate_pages(
        [
            SimpleNamespace(
                id=2,
                canonical_url="https://www.inu.ac.kr/bbs/ui/2/artclView.do",
                host="www.inu.ac.kr",
                title="공지",
                body_text="다른 페이지에만 있는 진짜 문장",
                content_hash="h1",
                crawled_at=datetime(2026, 12, 25, tzinfo=timezone.utc),
            )
        ]
    )[0]
    req = _make_req(deepVerify=DeepVerifyConfig(enabled=True, maxItems=1, maxTurnsPerItem=2, timeoutPerItemSeconds=5.0))
    stage1 = [_make_proposal("53", quote_verified=False, recommendation="NEEDS_REVIEW", dedup_key="k53")]

    responses = [
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "t1",
                    "name": "submit_verdict",
                    "arguments": {
                        "action": "CREATE",
                        "proposedValue": {"name": "새카페", "locationLabel": "6호관", "roomNumber": None, "recommendation": "APPLY_PROPOSED"},
                        "quote": "첫 번째 페이지 본문",
                        "sourceUrl": "https://www.inu.ac.kr/inu/642/subview.do",
                        "reason": "CREATE 오용",
                        "confidence": "HIGH",
                    },
                }
            ],
            "raw_message": {"role": "assistant", "content": None},
        },
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "t2",
                    "name": "submit_verdict",
                    "arguments": {
                        "action": "UPDATE",
                        "proposedValue": {"name": "변경카페", "locationLabel": "6호관", "roomNumber": None, "recommendation": "APPLY_PROPOSED"},
                        "quote": "다른 페이지에만 있는 진짜 문장",
                        "sourceUrl": "https://www.inu.ac.kr/inu/642/subview.do",
                        "reason": "URL 불일치",
                        "confidence": "HIGH",
                    },
                }
            ],
            "raw_message": {"role": "assistant", "content": None},
        },
    ]
    idx = 0

    async def fake_llm(messages, tools):
        nonlocal idx
        out = responses[idx]
        idx += 1
        return out

    merged = await run_deep_verification(
        stage1,
        [page0, page1],
        req,
        approved_hosts=set(),
        tool_llm_fn=fake_llm,
    )
    assert len(merged) == 1
    assert merged[0].action == "UPDATE"
    assert merged[0].deepVerified is False
    assert merged[0].dedupKey == "k53"


@pytest.mark.asyncio
async def test_deep_verify_browser_read_blocks_disallowed_redirect_final_url():
    req = _make_req(
        deepVerify=DeepVerifyConfig(
            enabled=True,
            maxItems=1,
            maxTurnsPerItem=2,
            timeoutPerItemSeconds=5.0,
            allowBrowserFallback=True,
        )
    )
    stage1 = [_make_proposal("53", quote_verified=False, recommendation="NEEDS_REVIEW", dedup_key="k53")]
    tool_outputs = []

    responses = [
        {
            "content": "",
            "tool_calls": [{"id": "t1", "name": "verify_browser_read", "arguments": {"url": "https://www.inu.ac.kr/start"}}],
            "raw_message": {"role": "assistant", "content": None},
        },
        {
            "content": "",
            "tool_calls": [],
            "raw_message": {"role": "assistant", "content": "done"},
        },
    ]
    idx = 0

    async def fake_llm(messages, tools):
        nonlocal idx
        if len(messages) > 2:
            tool_outputs.append(messages[-1]["content"])
        out = responses[idx]
        idx += 1
        return out

    fake_browser = AsyncMock(return_value=("http://169.254.169.254/latest/meta-data/", "meta", "secret"))
    merged = await run_deep_verification(
        stage1,
        [],
        req,
        approved_hosts=set(),
        tool_llm_fn=fake_llm,
        browser_fn=fake_browser,
    )
    assert len(tool_outputs) == 1
    assert "차단됨" in tool_outputs[0]
    assert merged[0].deepVerified is False


@pytest.mark.asyncio
async def test_deep_verify_parses_openai_nested_tool_calls_format():
    """llm_client.chat_with_tools()의 실제 반환 포맷(function.name/arguments)을 정상 파싱하는지 검증."""
    import json

    base_page = deduplicate_pages(
        [
            SimpleNamespace(
                id=1,
                canonical_url="https://www.inu.ac.kr/inu/642/subview.do",
                host="www.inu.ac.kr",
                title="편의/복지",
                body_text="쿱스켓(복지회관점)_생협 | 11호관 복지회관 1층 | 834-4704",
                content_hash="h642",
                crawled_at=datetime(2026, 12, 25, tzinfo=timezone.utc),
            )
        ]
    )
    req = _make_req(
        currentItems=[{"id": 61, "name": "CU 복지회관점", "locationLabel": "11호관"}],
        deepVerify=DeepVerifyConfig(enabled=True, maxItems=1, maxTurnsPerItem=3, timeoutPerItemSeconds=5.0),
    )

    responses = [
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "verify_fetch_url",
                        "arguments": json.dumps({"url": "https://www.inu.ac.kr/inu/642/subview.do"}),
                    },
                }
            ],
            "raw_message": {"role": "assistant", "content": None},
        },
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "call_2",
                    "type": "function",
                    "function": {
                        "name": "submit_verdict",
                        "arguments": {
                            "action": "UPDATE",
                            "proposedValue": {
                                "name": "쿱스켓(복지회관점)_생협",
                                "locationLabel": "11호관 복지회관 1층",
                                "roomNumber": "1층",
                                "recommendation": "APPLY_PROPOSED",
                            },
                            "quote": "쿱스켓(복지회관점)_생협 | 11호관 복지회관 1층 | 834-4704",
                            "sourceUrl": "https://www.inu.ac.kr/inu/642/subview.do",
                            "reason": "상호 변경 확인",
                            "confidence": "HIGH",
                        },
                    },
                }
            ],
            "raw_message": {"role": "assistant", "content": None},
        },
    ]
    idx = 0

    async def fake_llm(messages, tools):
        nonlocal idx
        out = responses[idx]
        idx += 1
        return out

    fake_fetch = AsyncMock(
        return_value=(
            "https://www.inu.ac.kr/inu/642/subview.do",
            "편의/복지",
            "쿱스켓(복지회관점)_생협 | 11호관 복지회관 1층 | 834-4704",
            "h642",
        )
    )

    merged = await run_deep_verification(
        [],
        base_page,
        req,
        approved_hosts=set(),
        tool_llm_fn=fake_llm,
        fetch_fn=fake_fetch,
    )
    assert fake_fetch.await_count == 1
    assert len(merged) == 1
    assert merged[0].deepVerified is True
    assert merged[0].deepTraceSteps == 2
    assert merged[0].targetId == "61"
    assert merged[0].proposedValue["name"] == "쿱스켓(복지회관점)_생협"
    assert merged[0].evidence.quoteVerified is True


def test_deep_verify_config_default_timeout_is_90():
    cfg = DeepVerifyConfig(enabled=True)
    assert cfg.timeoutPerItemSeconds == 90.0
    cfg_max = DeepVerifyConfig(enabled=True, timeoutPerItemSeconds=120.0)
    assert cfg_max.timeoutPerItemSeconds == 120.0


@pytest.mark.asyncio
async def test_deep_verify_injects_base_pages_context_and_closure_rule():
    from app.verify.corpus import CorpusPage
    from datetime import datetime, timezone

    req = _make_req(
        deepVerify=DeepVerifyConfig(enabled=True, maxItems=1, maxTurnsPerItem=2, includeUnmentionedCurrentItems=True),
        currentItems=[{"id": "65", "category": "RESTAURANT", "name": "공씨네주먹밥", "locationLabel": "17호관"}],
    )
    base_page = [
        CorpusPage(
            id=1,
            canonical_url="https://www.inu.ac.kr/inu/642/subview.do",
            path_key="/inu/642/subview.do",
            host="www.inu.ac.kr",
            title="편의/복지",
            body_text="17호관 학생회관 식당: 토마토도시락, 고집",
            content_hash="h642",
            crawled_at=datetime.now(timezone.utc),
            published_at=None,
            source_role="SOURCE",
        )
    ]

    captured = {}

    async def fake_llm(messages, tools):
        captured["system"] = messages[0]["content"]
        captured["user"] = messages[1]["content"]
        return {
            "content": "",
            "tool_calls": [
                {
                    "id": "t1",
                    "name": "submit_verdict",
                    "arguments": {
                        "action": "ARCHIVE",
                        "quote": "17호관 학생회관 식당: 토마토도시락, 고집",
                        "sourceUrl": "https://www.inu.ac.kr/inu/642/subview.do",
                        "reason": "17호관 공식 목록에 공씨네주먹밥이 없음",
                        "confidence": "HIGH",
                    },
                }
            ],
            "raw_message": {"role": "assistant", "content": None},
        }

    merged = await run_deep_verification(
        [],
        base_page,
        req,
        approved_hosts=set(),
        tool_llm_fn=fake_llm,
    )
    assert "폐점·이전 확인 규칙" in captured["system"]
    assert "참고 공식 기준 페이지" in captured["user"]
    assert "17호관 학생회관 식당: 토마토도시락, 고집" in captured["user"]
    assert len(merged) == 1
    assert merged[0].action == "ARCHIVE"
    assert merged[0].targetId == "65"


@pytest.mark.asyncio
async def test_runner_entity_driven_loads_base_pages_and_discovers_create(monkeypatch):
    from datetime import datetime, timezone
    from app.verify import runner
    from app.verify.corpus import CorpusPage
    from app.verify.schemas import SourceSpec

    page = CorpusPage(
        id=1,
        canonical_url="https://www.inu.ac.kr/inu/642/subview.do",
        path_key="/inu/642/subview.do",
        host="www.inu.ac.kr",
        title="편의/복지",
        body_text="11호관 복지회관 1층 신규카페 오픈",
        content_hash="h642",
        crawled_at=datetime.now(timezone.utc),
        published_at=None,
        source_role="SOURCE",
    )

    monkeypatch.setattr(runner, "fetch_corpus_pages_multi", AsyncMock(return_value=[page]))
    monkeypatch.setattr(runner, "_save_job_status", AsyncMock())
    monkeypatch.setattr(runner, "post_callback", AsyncMock())

    req = VerifyJobRequest(
        jobId="job-entity-create",
        domain="CAMPUS_MAP",
        strategy="ENTITY_DRIVEN",
        mode="BOTH",
        callbackUrl="https://portal-dev.inuappcenter.kr/internal/data-proposals/callback",
        sources=[SourceSpec(pathPatterns=["%/inu/642/subview.do"], maxPages=1)],
        itemSchema={
            "type": "object",
            "required": ["name", "locationLabel"],
            "properties": {
                "name": {"type": "string"},
                "locationLabel": {"type": "string"},
                "roomNumber": {"type": ["string", "null"]},
                "recommendation": {"type": "string"},
            },
        },
        instructions="검증",
        currentItems=[{"id": "65", "name": "공씨네주먹밥", "locationLabel": "17호관"}],
    )

    async def fake_tool_llm(messages, tools):
        return {
            "content": "",
            "tool_calls": [
                {
                    "id": "t1",
                    "name": "submit_verdict",
                    "arguments": {
                        "action": "ARCHIVE",
                        "quote": "11호관 복지회관 1층 신규카페 오픈",
                        "sourceUrl": "https://www.inu.ac.kr/inu/642/subview.do",
                        "reason": "목록 미등재",
                        "confidence": "HIGH",
                    },
                }
            ],
            "raw_message": {"role": "assistant", "content": None},
        }

    async def fake_llm(system_prompt, user_prompt):
        return json.dumps(
            {
                "proposals": [
                    {
                        "action": "CREATE",
                        "targetId": None,
                        "pageIndex": 0,
                        "proposedValue": {"name": "신규카페", "locationLabel": "11호관 복지회관 1층"},
                        "quote": "11호관 복지회관 1층 신규카페 오픈",
                        "reason": "신규 매장",
                        "confidence": "HIGH",
                    }
                ]
            },
            ensure_ascii=False,
        )

    payload = await runner.execute_verify_job(
        req,
        session_override=object(),
        llm_fn=fake_llm,
        tool_llm_fn=fake_tool_llm,
    )
    assert payload.status == "COMPLETED"
    actions = {p.action for p in payload.proposals}
    assert actions == {"ARCHIVE", "CREATE"}
