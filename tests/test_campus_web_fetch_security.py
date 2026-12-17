"""SSRF 리다이렉트 사전 차단 및 스트리밍 바이트 상한 테스트."""
import httpx
import pytest

from app.tools.campus_web_fetch import fetch_inu_url_bounded


@pytest.mark.asyncio
async def test_redirect_to_external_or_private_host_is_blocked_before_request():
    requested_urls = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if request.url.host == "www.inu.ac.kr":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:6379/"})
        raise AssertionError(f"Should never request blocked redirect target: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        with pytest.raises(ValueError, match="허용 범위를 벗어났습니다"):
            await fetch_inu_url_bounded(client, "https://www.inu.ac.kr/notice")

    assert requested_urls == ["https://www.inu.ac.kr/notice"]


@pytest.mark.asyncio
async def test_streaming_response_truncates_at_max_bytes():
    big_payload = b"A" * 5000

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=big_payload, headers={"content-type": "text/html"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
        status, _url, _headers, _enc, raw = await fetch_inu_url_bounded(
            client,
            "https://www.inu.ac.kr/page",
            max_bytes=1024,
        )

    assert status == 200
    assert len(raw) == 1024
