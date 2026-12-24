"""단독 앱용 인천대 포털 직접 인증 검증기 및 로그인 Rate Limiter.

보안 원칙:
- 비밀번호는 로그·예외 메시지·DB 어디에도 저장하거나 출력하지 않는다.
- production 환경에서는 dev_seed 모드를 강제로 차단한다.
- IP 및 identity_hash 기준 15분 내 실패 5회 초과 시 429로 차단한다.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import threading
import time
from collections import defaultdict, deque
from typing import Deque, Dict

from fastapi import HTTPException

from app.core.config import settings
from app.core.logging import logger

RATE_LIMIT_WINDOW_SECONDS = 15 * 60
RATE_LIMIT_MAX_FAILURES = 5


class LoginRateLimiter:
    """인메모리 슬라이딩 윈도우 기반 로그인 실패 제한기."""

    def __init__(self, window_seconds: int = RATE_LIMIT_WINDOW_SECONDS, max_failures: int = RATE_LIMIT_MAX_FAILURES) -> None:
        self._window = window_seconds
        self._max_failures = max_failures
        self._failures: Dict[str, Deque[float]] = defaultdict(deque)
        self._last_gc: float = 0.0

    def _gc_stale_keys(self, now: float) -> None:
        """메모리 누수 방지를 위해 일정 주기마다 만료된 버킷을 일괄 정리한다."""
        if now - self._last_gc < 60.0:
            return
        self._last_gc = now
        cutoff = now - self._window
        stale_keys = [k for k, q in self._failures.items() if not q or q[-1] <= cutoff]
        for k in stale_keys:
            self._failures.pop(k, None)

    def _prune(self, key: str, now: float) -> Deque[float]:
        self._gc_stale_keys(now)
        q = self._failures[key]
        cutoff = now - self._window
        while q and q[0] <= cutoff:
            q.popleft()
        if not q:
            self._failures.pop(key, None)
            return deque()
        return q

    def check_allowed(self, *keys: str) -> None:
        now = time.monotonic()
        for key in keys:
            if not key:
                continue
            q = self._prune(key, now)
            if len(q) >= self._max_failures:
                raise HTTPException(
                    status_code=429,
                    detail="로그인 시도가 너무 많아요. 15분 뒤에 다시 시도해 주세요.",
                )

    def record_failure(self, *keys: str) -> None:
        now = time.monotonic()
        for key in keys:
            if not key:
                continue
            q = self._prune(key, now)
            q.append(now)
            self._failures[key] = q

    def reset(self, *keys: str) -> None:
        for key in keys:
            if key:
                self._failures.pop(key, None)


login_rate_limiter = LoginRateLimiter()


def _verify_dev_seed(student_id: str, password: str) -> bool:
    if settings.APP_ENV.lower() == "production":
        logger.error("[PORTAL_AUTH] dev_seed mode is strictly forbidden in production")
        raise HTTPException(status_code=503, detail="인증 서버 설정이 올바르지 않습니다.")
    raw = (settings.PORTAL_DEV_SEED_USERS or "").strip()
    if not raw:
        return False
    try:
        users = json.loads(raw)
    except ValueError:
        logger.warning("[PORTAL_AUTH] invalid PORTAL_DEV_SEED_USERS JSON")
        return False
    if not isinstance(users, dict):
        return False
    expected = users.get(student_id)
    if not isinstance(expected, str):
        return False
    return hmac.compare_digest(expected.encode("utf-8"), password.encode("utf-8"))


_oracle_client_lock = threading.Lock()
_oracle_client_initialized = False


def _init_oracle_thick_mode(oracledb_mod) -> None:
    """ORACLE_CLIENT_LIB_DIR가 지정된 환경(운영 컨테이너)에서 Thick 모드를 1회 초기화한다."""
    global _oracle_client_initialized
    if _oracle_client_initialized:
        return
    lib_dir = (os.environ.get("ORACLE_CLIENT_LIB_DIR") or "").strip()
    if not lib_dir or not os.path.isdir(lib_dir):
        return
    with _oracle_client_lock:
        if _oracle_client_initialized:
            return
        try:
            oracledb_mod.init_oracle_client(lib_dir=lib_dir)
            _oracle_client_initialized = True
            logger.info(f"[PORTAL_AUTH] Oracle Thick mode initialized (lib_dir={lib_dir})")
        except Exception as exc:
            # 이미 초기화되었거나 중복 호출된 경우 무시하고 진행
            if "already been initialized" in str(exc).lower():
                _oracle_client_initialized = True
            else:
                logger.warning(f"[PORTAL_AUTH] Oracle Thick mode init failed ({type(exc).__name__})")


def _verify_oracle(student_id: str, password: str) -> bool:
    if not (settings.PORTAL_ORACLE_DSN and settings.PORTAL_ORACLE_USER and settings.PORTAL_ORACLE_PASSWORD):
        logger.warning("[PORTAL_AUTH] Oracle DSN/credentials not configured")
        raise HTTPException(status_code=503, detail="포털 인증 서버가 아직 연결되지 않았습니다.")
    try:
        import oracledb  # type: ignore[import-not-found]
    except ImportError:
        logger.error("[PORTAL_AUTH] oracledb package not installed")
        raise HTTPException(status_code=503, detail="포털 인증 드라이버가 설치되지 않았습니다.")

    _init_oracle_thick_mode(oracledb)

    try:
        with oracledb.connect(
            user=settings.PORTAL_ORACLE_USER,
            password=settings.PORTAL_ORACLE_PASSWORD,
            dsn=settings.PORTAL_ORACLE_DSN,
            tcp_connect_timeout=5.0,
        ) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT F_LOGIN_CHECK(:1, :2) FROM DUAL", [student_id, password])
                row = cur.fetchone()
                return bool(row and str(row[0]) == "Y")
    except Exception as exc:
        codes = list(dict.fromkeys(re.findall(r"\b(?:DPY|ORA)-\d{4,5}\b", str(exc))))
        code = "/".join(codes) if codes else type(exc).__name__
        logger.warning(f"[PORTAL_AUTH] Oracle login check failed (type={type(exc).__name__}, code={code})")
        raise HTTPException(status_code=503, detail=f"포털 인증 서버 연결에 실패했어요. ({code})")


def verify_portal_credentials(student_id: str, password: str) -> bool:
    """인천대 포털 계정 본인 확인. 실패 사유·비밀번호는 절대 반환/로깅하지 않는다."""
    sid = (student_id or "").strip()
    pw = password or ""
    if not sid or not pw:
        return False
    mode = (settings.PORTAL_AUTH_MODE or "oracle").strip().lower()
    if mode == "dev_seed":
        return _verify_dev_seed(sid, pw)
    if mode == "oracle":
        return _verify_oracle(sid, pw)
    raise HTTPException(status_code=503, detail="지원하지 않는 포털 인증 모드입니다.")
