"""포스터·안내 이미지 선택적 비전(Vision) 텍스트 추출 도구."""
from __future__ import annotations

import base64
import json
from typing import Optional

import httpx

from app.agent.dates import annotate_dates
from app.core.anonymizer import sanitize_text
from app.core.config import settings
from app.core.http_client import http_client_manager
from app.core.logging import logger
from app.tools.campus_web_fetch import fetch_inu_url_bounded, validate_inu_url

MAX_IMAGE_BYTES = 5 * 1024 * 1024
IMAGE_FETCH_TIMEOUT = 12.0
VISION_TIMEOUT = 35.0
_REAL_ASYNC_CLIENT = httpx.AsyncClient

_DEFAULT_PROMPT = (
    "이 인천대학교 공지·포스터 이미지 안의 텍스트를 빠짐없이 정확히 읽어 주세요. "
    "특히 제목, 일정/마감일, 대상/자격, 장소, 혜택/금액, 신청 방법, 문의처(전화·이메일)를 "
    "원문 그대로 정리하고, 보이지 않는 내용은 추측하지 마세요."
)

_FETCH_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; INU-Agent/1.0; +https://inu-agent.inuappcenter.kr)",
    "Accept": "image/avif,image/webp,image/png,image/jpeg,image/*,*/*;q=0.5",
}


def _err_json(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False)


def _detect_image_mime_from_magic(raw: bytes) -> Optional[str]:
    """Content-Type만 믿지 않고 매직 바이트로 실제 이미지 포맷을 확인한다."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


async def inspect_page_image(url: str, question: Optional[str] = None) -> str:
    """INU 도메인의 공개 이미지를 내려받아 멀티모달 LLM으로 핵심 텍스트를 추출한다."""
    target_url = (url or "").strip()
    ok, err = validate_inu_url(target_url)
    if not ok:
        return _err_json(f"학교 밖 이미지는 읽을 수 없습니다 ({err}).")

    try:
        async with httpx.AsyncClient(timeout=IMAGE_FETCH_TIMEOUT, follow_redirects=False) as client:
            status_code, final_url, _, _, raw = await fetch_inu_url_bounded(
                client,
                target_url,
                headers=_FETCH_HEADERS,
                max_bytes=MAX_IMAGE_BYTES + 1,
            )
    except ValueError as exc:
        return _err_json(f"이미지를 불러오지 못했습니다 ({exc}).")
    except Exception as exc:
        logger.warning(f"[VISION] image fetch failed ({target_url}): {exc}")
        return _err_json(f"이미지를 내려받지 못했습니다 ({type(exc).__name__}).")

    ok, err = validate_inu_url(final_url)
    if not ok:
        return _err_json(f"학교 밖 경로로 이동하여 중단했습니다 ({err}).")
    if status_code >= 400:
        return _err_json(f"이미지 응답 오류 (HTTP {status_code}).")
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        return _err_json("이미지 크기가 제한(5MB)을 초과했거나 비어 있습니다.")

    mime = _detect_image_mime_from_magic(raw)
    if mime is None:
        return _err_json("지원하지 않는 이미지 형식입니다 (PNG/JPEG/WebP/GIF만 지원).")

    encoded = base64.b64encode(raw).decode("ascii")
    prompt = _DEFAULT_PROMPT
    if question and question.strip():
        prompt = f"{_DEFAULT_PROMPT}\n\n추가 확인 질문: {question.strip()[:300]}"

    endpoint = f"{settings.LLM_BASE_URL.rstrip('/')}/chat/completions"
    req_headers = {
        "Content-Type": "application/json",
        "User-Agent": "inu-agent-core/0.1.0",
    }
    if settings.LLM_API_KEY:
        req_headers["Authorization"] = f"Bearer {settings.LLM_API_KEY}"

    payload = {
        "model": settings.LLM_MODEL_NAME,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}},
                ],
            }
        ],
        "max_tokens": 1200,
        "temperature": 0.0,
    }

    try:
        if httpx.AsyncClient is not _REAL_ASYNC_CLIENT:
            async with httpx.AsyncClient(timeout=VISION_TIMEOUT) as client:
                resp = await client.post(endpoint, json=payload, headers=req_headers)
        else:
            resp = await http_client_manager.get_client().post(
                endpoint, json=payload, headers=req_headers, timeout=VISION_TIMEOUT
            )
    except Exception as exc:
        logger.warning(f"[VISION] LLM call failed ({final_url}): {exc}")
        return _err_json(f"이미지 분석 요청에 실패했습니다 ({type(exc).__name__}).")

    if resp.status_code != 200:
        logger.warning(f"[VISION] LLM returned HTTP {resp.status_code}: {resp.text[:200]}")
        return _err_json(f"이미지 분석 서버 오류 (HTTP {resp.status_code}).")

    try:
        data = resp.json()
        content = str(data["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError, ValueError):
        return _err_json("이미지 분석 응답을 해석하지 못했습니다.")

    if not content:
        return "이미지에서 읽을 수 있는 텍스트를 찾지 못했습니다."
    body = annotate_dates(sanitize_text(content))
    return f"[이미지 분석 결과]\nURL: {final_url}\n\n{body}"
