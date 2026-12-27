"""학생 로그인 토큰(인팁 앱 JWT)을 꺼내는 규칙 한 곳.

요청 헤더(Authorization/Auth)와 clientContext가 여러 이름으로 토큰을 싣기 때문에,
API 입구·런타임·앱 API 도구가 모두 이 함수 하나로 같은 토큰을 찾는다.
"""
from typing import Any, Mapping, Optional

# 앞에 있는 이름이 먼저 쓰인다. state.SECRET_CONTEXT_KEYS도 이 목록을 쓴다(저장소에 남기지 않을 키).
TOKEN_KEYS = ("auth", "authorization", "accessToken", "access_token", "authToken", "token", "jwt")


def clean_token(raw: Any) -> str:
    """'Bearer xxx' 또는 'xxx'에서 토큰만 꺼낸다."""
    if not raw:
        return ""
    text = str(raw).strip()
    if text[:7].lower() == "bearer ":
        text = text[7:]
    return text.strip()


def extract_token(ctx: Optional[Mapping[str, Any]]) -> str:
    """clientContext·실행 컨텍스트에서 토큰을 찾는다. 없으면 빈 문자열."""
    for key in TOKEN_KEYS:
        token = clean_token((ctx or {}).get(key))
        if token:
            return token
    return ""


def first_token(*candidates: Any) -> str:
    """헤더 값 여러 개 중 처음으로 비어 있지 않은 토큰."""
    for raw in candidates:
        token = clean_token(raw)
        if token:
            return token
    return ""
