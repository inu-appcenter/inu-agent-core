"""ENTITY_DRIVEN 검증 전략 및 변경 스트림 구독 디스패처 단위 테스트."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.core.config import settings
from app.verify.runner import execute_verify_job
from app.verify.schemas import DeepVerifyConfig, VerifyJobRequest
from app.verify.subscription_dispatcher import ChangedPageEvent, dispatch_verify_subscriptions
from app.verify.subscription_models import VerifySubscription

SAMPLE_SCHEMA = {
    "type": "object",
    "required": ["name", "locationLabel"],
    "properties": {
        "name": {"type": "string", "minLength": 1},
        "locationLabel": {"type": "string", "minLength": 1},
        "roomNumber": {"type": ["string", "null"]},
        "phone": {"type": ["string", "null"]},
    },
    "additionalProperties": False,
}


def test_entity_driven_request_allows_missing_source_but_requires_current_items():
    req = VerifyJobRequest(
        jobId="entity-job-1",
        domain="CAMPUS_MAP",
        strategy="ENTITY_DRIVEN",
        callbackUrl="http://localhost:8080/internal/data-proposals/callback",
        itemSchema=SAMPLE_SCHEMA,
        instructions="항목 변경 여부를 확인하세요.",
        currentItems=[{"id": 61, "name": "CU 복지회관점", "locationLabel": "11호관"}],
        deepVerify=DeepVerifyConfig(enabled=True, maxItems=12, maxTurnsPerItem=3, timeoutPerItemSeconds=20.0),
    )
    assert req.strategy == "ENTITY_DRIVEN"
    assert req.resolved_sources() == []

    with pytest.raises(ValueError):
        VerifyJobRequest(
            jobId="entity-job-empty",
            domain="CAMPUS_MAP",
            strategy="ENTITY_DRIVEN",
            callbackUrl="http://localhost:8080/internal/data-proposals/callback",
            itemSchema=SAMPLE_SCHEMA,
            instructions="항목 변경 여부를 확인하세요.",
            currentItems=[],
        )


@pytest.mark.asyncio
async def test_execute_verify_job_entity_driven_runs_deep_without_source():
    req = VerifyJobRequest(
        jobId="entity-run-1",
        domain="CAMPUS_MAP",
        strategy="ENTITY_DRIVEN",
        callbackUrl="http://localhost:8080/internal/data-proposals/callback",
        itemSchema=SAMPLE_SCHEMA,
        instructions="기존 매장 정보를 확인하세요.",
        currentItems=[{"id": 61, "name": "CU 복지회관점", "locationLabel": "11호관"}],
        deepVerify=DeepVerifyConfig(enabled=True, maxItems=1, maxTurnsPerItem=3, timeoutPerItemSeconds=5.0),
    )

    responses = [
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {
                        "name": "verify_fetch_url",
                        "arguments": {"url": "https://www.inu.ac.kr/inu/642/subview.do"},
                    },
                }
            ],
            "raw_message": {"role": "assistant", "content": None},
        },
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "c2",
                    "type": "function",
                    "function": {
                        "name": "submit_verdict",
                        "arguments": {
                            "action": "UPDATE",
                            "proposedValue": {
                                "name": "쿱스켓(복지회관점)_생협",
                                "locationLabel": "11호관 복지회관 1층",
                                "roomNumber": "1층",
                                "phone": "834-4704",
                            },
                            "quote": "쿱스켓(복지회관점)_생협 11호관 복지회관 1층 834-4704",
                            "sourceUrl": "https://www.inu.ac.kr/inu/642/subview.do",
                            "reason": "공식 페이지 상호 변경 확인",
                            "uncertaintyNote": None,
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
            "쿱스켓(복지회관점)_생협 11호관 복지회관 1층 834-4704",
            "h642",
        )
    )
    posted = {}

    async def fake_post(url, json=None, headers=None, timeout=None):
        posted["body"] = json
        return httpx.Response(200, json={"ok": True})

    fake_client = SimpleNamespace(post=fake_post)

    class _EmptySession:
        async def execute(self, stmt):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))

    with patch("app.verify.runner._save_job_status", new=AsyncMock()), \
         patch.object(settings, "INU_PORTAL_SERVER_URL", "http://localhost:8080"), \
         patch.object(settings, "INU_INTERNAL_S2S_SECRET", "sec"):
        payload = await execute_verify_job(
            req,
            http_client=fake_client,
            session_override=_EmptySession(),
            tool_llm_fn=fake_llm,
            fetch_fn=fake_fetch,
        )

    assert payload.status == "COMPLETED"
    assert payload.latestContentHash is None
    assert len(payload.proposals) == 1
    p = payload.proposals[0]
    assert p.deepVerified is True
    assert p.deepTraceSteps == 2
    assert p.proposedValue["name"] == "쿱스켓(복지회관점)_생협"
    assert posted["body"]["status"] == "COMPLETED"


class _FakeSubResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _FakeSubSession:
    def __init__(self, subs):
        self._subs = subs
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, stmt):
        return _FakeSubResult(self._subs)

    async def commit(self):
        self.committed = True


@pytest.mark.asyncio
async def test_dispatch_verify_subscriptions_filters_similarity_and_respects_daily_cap():
    sub = VerifySubscription(
        subscription_id="campus_stream",
        domain="CAMPUS_MAP",
        callback_url="http://localhost:8080/internal/data-proposals/callback",
        mode="DISCOVER",
        match_topic="교내 카페 식당 편의점 신규 입점",
        item_schema_json=SAMPLE_SCHEMA,
        instructions="신규 입점 매장을 추출하세요.",
        max_jobs_per_day=1,
        enabled=True,
        topic_embedding=[1.0, 0.0],
        jobs_today=0,
        jobs_today_date=None,
    )
    fake_session = _FakeSubSession([sub])

    class _FakeEmbedder:
        async def embed(self, texts):
            out = []
            for t in texts:
                if "입점" in t:
                    out.append([0.98, 0.1])  # high similarity
                else:
                    out.append([0.0, 1.0])   # orthogonal / irrelevant
            return out

    pages = [
        ChangedPageEvent(
            url="https://www.inu.ac.kr/bbs/1/artclView.do",
            title="무관한 에세이 공모전",
            body_text="유학생 에세이 대회 안내",
            content_hash="h_irrel",
        ),
        ChangedPageEvent(
            url="https://www.inu.ac.kr/bbs/2/artclView.do",
            title="신규 카페 입점 안내",
            body_text="메가커피 신규 입점 11호관 113호",
            content_hash="h_rel_1",
        ),
        ChangedPageEvent(
            url="https://www.inu.ac.kr/bbs/3/artclView.do",
            title="추가 카페 입점 안내",
            body_text="스타벅스 신규 입점 1호관 101호",
            content_hash="h_rel_2",
        ),
    ]

    async def fake_llm(messages, schema):
        return json.dumps(
            {
                "proposals": [
                    {
                        "action": "CREATE",
                        "targetId": None,
                        "pageIndex": 0,
                        "proposedValue": {
                            "name": "메가커피",
                            "locationLabel": "11호관",
                            "roomNumber": "113호",
                            "phone": None,
                        },
                        "quote": "메가커피 신규 입점 11호관 113호",
                        "reason": "신규 입점 공지",
                        "confidence": "HIGH",
                    }
                ]
            },
            ensure_ascii=False,
        )

    posted_bodies = []

    async def fake_post(url, json=None, headers=None, timeout=None):
        posted_bodies.append(json)
        return httpx.Response(200, json={"ok": True})

    fake_client = SimpleNamespace(post=fake_post)

    with patch.object(settings, "INU_PORTAL_SERVER_URL", "http://localhost:8080"), \
         patch.object(settings, "INU_INTERNAL_S2S_SECRET", "sec"):
        count = await dispatch_verify_subscriptions(
            lambda: fake_session,
            pages,
            embedder=_FakeEmbedder(),
            llm_fn=fake_llm,
            http_client=fake_client,
        )

    assert count == 1
    assert len(posted_bodies) == 1
    assert posted_bodies[0]["domain"] == "CAMPUS_MAP"
    assert posted_bodies[0]["proposals"][0]["proposedValue"]["name"] == "메가커피"
    assert sub.jobs_today == 1
    assert fake_session.committed is True
