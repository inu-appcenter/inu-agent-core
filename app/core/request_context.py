"""요청 단위 추적 컨텍스트(request_id) 관리."""
from __future__ import annotations

import contextvars
import re
from uuid import uuid4

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{4,64}$")


def normalize_request_id(raw: str | None) -> str:
    if raw:
        candidate = raw.strip()
        if _SAFE_REQUEST_ID_RE.match(candidate):
            return candidate
    return uuid4().hex[:12]
