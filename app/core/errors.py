"""
공통 예외 메시지 안전 변환 유틸리티
"""
from app.core.config import settings


def safe_stream_error(exc: Exception) -> str:
    """프로덕션 환경에서는 내부 예외 상세를 숨기고 일반 오류 문구를 반환한다."""
    if settings.APP_ENV == "production" and not settings.DEBUG:
        return "일시적인 처리 오류가 발생했습니다."
    return str(exc)
