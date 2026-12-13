"""
성공 탐색 경로(Playbook) 기억 및 재사용 저장소

브라우저 탐색(browser_*)으로 성공 완료된 작업의 경로를 개인정보 없이 추상화해 저장하고,
유사한 후속 요청이 들어오면 임베딩 유사도로 참고 경로를 프롬프트에 주입합니다.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
import time
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import urlparse
from uuid import uuid4

from pydantic import BaseModel, Field
import redis.asyncio as aioredis

from app.core.anonymizer import sanitize_text
from app.core.config import settings
from app.core.logging import logger
from app.llm.embeddings import get_embeddings

PLAYBOOK_REDIS_KEY = "inu_agent:playbooks"
DEFAULT_PLAYBOOK_FILE = Path(__file__).resolve().parents[2] / "data" / "playbooks.json"
MAX_PLAYBOOKS = 300
MIN_SEARCH_SCORE = 0.72
MERGE_SIMILARITY = 0.88
MENU_MERGE_SIMILARITY = 0.72

_STUDENT_ID_RE = re.compile(r"\b(?:19|20)\d{7}\b")
# 공지·게시글 하나를 가리키는 주소. 학기가 바뀌면 낡아서(예: 2022년 학점교류 공지가 계속 쓰임) 경로로 저장하지 않는다.
_VOLATILE_PATH_RE = re.compile(r"artclView|/bulletins/|boardView|/view\.do\b|/bbs/[^/]+/\d+/\d+", re.I)


def is_volatile_path(url_path: str) -> bool:
    return bool(_VOLATILE_PATH_RE.search(str(url_path or "")))
_FAIL_ANSWER_RE = re.compile(
    r"찾지\s*못했|확인하지\s*못했|로그인이\s*필요|대신\s*처리할\s*수\s*없|오류가\s*발생",
)


def _mask_intent(text: str) -> str:
    cleaned = _STUDENT_ID_RE.sub("[학번]", sanitize_text(str(text or "")))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:120]


def _normalize_url_path(url: str) -> str:
    """쿼리 값/민감 파라미터를 제거하고 호스트+경로(+포털 #menu=...)만 남긴다."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.port and parsed.port not in (80, 443):
        host = f"{host}:{parsed.port}"
    path = parsed.path or "/"
    frag = parsed.fragment or ""
    if frag.startswith("menu="):
        return f"{host}{path}#{frag.split('&', 1)[0]}"
    return f"{host}{path}"


def _extract_menu_id(url: str) -> Optional[str]:
    frag = urlparse(str(url or "")).fragment or ""
    m = re.search(r"menu=(M\d+)", frag)
    return m.group(1) if m else None


def _cosine_similarity(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


class PlaybookStep(BaseModel):
    op: Literal["open", "click", "type", "select", "back"]
    url_path: str
    element_kind: Optional[str] = None
    element_label: Optional[str] = None


class NavigationPlaybook(BaseModel):
    playbook_id: str = Field(default_factory=lambda: f"pb_{uuid4().hex[:12]}")
    intent_text: str
    domain: str
    entry_url: str
    menu_id: Optional[str] = None
    steps: List[PlaybookStep] = Field(default_factory=list)
    success_count: int = 1
    fail_count: int = 0
    created_at: float = Field(default_factory=time.time)
    last_used_at: float = Field(default_factory=time.time)
    embedding: List[float] = Field(default_factory=list)

    def reliability(self) -> float:
        return self.success_count / (self.success_count + self.fail_count + 0.5)

    def is_expired(self) -> bool:
        total = self.success_count + self.fail_count
        return self.fail_count >= 3 and (self.fail_count / max(total, 1)) > 0.5


def extract_playbook_from_task(task: Any) -> Optional[NavigationPlaybook]:
    """완료된 Task의 browser_trace에서 개인정보 없는 탐색 Playbook을 추출한다."""
    if getattr(task, "status", None) != "completed":
        return None
    if getattr(task, "declined_turn", None) == sum(
        1 for m in getattr(task, "messages", []) if m.get("role") == "user"
    ):
        return None

    trace = list(getattr(task, "browser_trace", None) or [])
    ok_steps = [t for t in trace if isinstance(t, dict) and t.get("ok") is True]
    if not ok_steps:
        return None

    last_assistant = ""
    for m in reversed(getattr(task, "messages", [])):
        if m.get("role") == "assistant" and isinstance(m.get("content"), str):
            last_assistant = m["content"]
            break
    if last_assistant and _FAIL_ANSWER_RE.search(last_assistant):
        return None

    user_msg = task.latest_user_message() if hasattr(task, "latest_user_message") else ""
    intent = _mask_intent(user_msg)
    if not intent:
        return None

    steps: List[PlaybookStep] = []
    first_url = ""
    last_url = ""
    for item in ok_steps:
        op = str(item.get("op") or "")
        if op not in ("open", "click", "type", "select", "back"):
            continue
        url = str(item.get("url") or "")
        if is_volatile_path(url):
            continue
        if url and not first_url:
            first_url = url
        if url:
            last_url = url
        label = item.get("element_label")
        safe_label = _mask_intent(str(label))[:60] if label else None
        steps.append(
            PlaybookStep(
                op=op,  # type: ignore[arg-type]
                url_path=_normalize_url_path(url),
                element_kind=str(item.get("element_kind")) if item.get("element_kind") else None,
                element_label=safe_label,
            )
        )

    if not steps:
        return None

    target_url = last_url or first_url
    parsed = urlparse(first_url or target_url)
    domain = (parsed.hostname or "").lower()
    if not domain:
        return None

    entry_parsed = urlparse(first_url or target_url)
    entry_url = f"{entry_parsed.scheme or 'https'}://{entry_parsed.netloc}{entry_parsed.path or '/'}"
    menu_id = _extract_menu_id(target_url)

    return NavigationPlaybook(
        intent_text=intent,
        domain=domain,
        entry_url=entry_url,
        menu_id=menu_id,
        steps=steps[:15],
    )


def format_playbook_hints(playbooks: List[NavigationPlaybook]) -> str:
    if not playbooks:
        return ""
    lines = ["[과거 성공 경로 참고 — 화면이 달라졌으면 일반 탐색으로 전환하세요]"]
    for idx, pb in enumerate(playbooks, 1):
        step_parts = []
        for s in pb.steps:
            if s.op == "open":
                step_parts.append(f"열기({s.url_path})")
            elif s.element_label:
                kind = {"button": "버튼", "select": "선택", "input": "입력", "link": "링크"}.get(
                    s.element_kind or "", "요소"
                )
                step_parts.append(f"[{kind}] {s.element_label}")
            else:
                step_parts.append(s.op)
        target_url = f"{pb.entry_url}#menu={pb.menu_id}" if pb.menu_id and "#menu=" not in pb.entry_url else pb.entry_url
        lines.append(
            f"{idx}. (성공 {pb.success_count}회) \"{pb.intent_text}\" → {target_url}\n"
            f"   경로: {' → '.join(step_parts)}"
        )
    return "\n".join(lines)


class PlaybookStore:
    def __init__(self, file_path: Optional[Path] = None) -> None:
        self._redis: Optional[aioredis.Redis] = None
        self._redis_unavailable = False
        self._file_path = file_path or DEFAULT_PLAYBOOK_FILE
        self._cache: Optional[Dict[str, NavigationPlaybook]] = None

    async def _get_redis(self) -> Optional[aioredis.Redis]:
        if self._redis_unavailable:
            return None
        if self._redis is None:
            try:
                client = aioredis.Redis(
                    host=settings.REDIS_HOST,
                    port=settings.REDIS_PORT,
                    password=settings.REDIS_PASSWORD or None,
                    db=settings.REDIS_DB,
                    decode_responses=True,
                    socket_connect_timeout=1.5,
                    socket_timeout=1.5,
                )
                await client.ping()
                self._redis = client
            except Exception as e:
                self._redis_unavailable = True
                logger.warning(f"[PlaybookStore] Redis unavailable ({type(e).__name__}); using local JSON fallback.")
                return None
        return self._redis

    def _load_local(self) -> Dict[str, NavigationPlaybook]:
        if self._cache is not None:
            return self._cache
        loaded: Dict[str, NavigationPlaybook] = {}
        if self._file_path.exists():
            try:
                raw = json.loads(self._file_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    for item in raw:
                        pb = NavigationPlaybook.model_validate(item)
                        loaded[pb.playbook_id] = pb
            except Exception as e:
                logger.warning(f"[PlaybookStore] Failed to load local file: {e}")
        self._cache = loaded
        return loaded

    def _save_local(self, items: Dict[str, NavigationPlaybook]) -> None:
        self._cache = items
        try:
            self._file_path.parent.mkdir(parents=True, exist_ok=True)
            data = [pb.model_dump() for pb in items.values()]
            self._file_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            logger.warning(f"[PlaybookStore] Failed to write local file: {e}")

    async def list_all(self) -> List[NavigationPlaybook]:
        """저장된 경로. 게시글 하나를 가리키는 예전 기록은 빼고 돌려준다(쓰지도 갱신하지도 않는다)."""
        return [pb for pb in await self._list_raw() if not any(is_volatile_path(s.url_path) for s in pb.steps)]

    async def _list_raw(self) -> List[NavigationPlaybook]:
        r = await self._get_redis()
        if r is not None:
            try:
                raw_map = await r.hgetall(PLAYBOOK_REDIS_KEY)
                out: List[NavigationPlaybook] = []
                for val in raw_map.values():
                    try:
                        out.append(NavigationPlaybook.model_validate_json(val))
                    except Exception:
                        continue
                return out
            except Exception as e:
                logger.warning(f"[PlaybookStore] Redis hgetall failed ({type(e).__name__}); using local.")
        return list(self._load_local().values())

    async def _save_item(self, pb: NavigationPlaybook) -> None:
        r = await self._get_redis()
        if r is not None:
            try:
                await r.hset(PLAYBOOK_REDIS_KEY, pb.playbook_id, pb.model_dump_json())
                return
            except Exception as e:
                logger.warning(f"[PlaybookStore] Redis hset failed ({type(e).__name__}); using local.")
        items = self._load_local()
        items[pb.playbook_id] = pb
        if len(items) > MAX_PLAYBOOKS:
            victim = min(
                items.values(),
                key=lambda x: (x.reliability(), x.last_used_at),
            )
            items.pop(victim.playbook_id, None)
        self._save_local(items)

    async def purge_volatile(self) -> int:
        """게시글 하나를 가리키는 예전 기록을 저장소에서 지운다. 지운 개수."""
        n = 0
        for pb in await self._list_raw():
            if any(is_volatile_path(s.url_path) for s in pb.steps) and await self.delete(pb.playbook_id):
                n += 1
        return n

    async def delete(self, playbook_id: str) -> bool:
        r = await self._get_redis()
        if r is not None:
            try:
                removed = await r.hdel(PLAYBOOK_REDIS_KEY, playbook_id)
                return bool(removed)
            except Exception:
                pass
        items = self._load_local()
        if playbook_id in items:
            del items[playbook_id]
            self._save_local(items)
            return True
        return False

    async def record_success(self, candidate: NavigationPlaybook) -> NavigationPlaybook:
        if not candidate.embedding:
            embs = await get_embeddings([candidate.intent_text])
            if embs:
                candidate.embedding = embs[0]

        existing = await self.list_all()
        target_path = candidate.steps[-1].url_path if candidate.steps else ""
        for pb in existing:
            if pb.domain != candidate.domain:
                continue
            same_target = (
                (candidate.menu_id and pb.menu_id == candidate.menu_id)
                or (target_path and pb.steps and pb.steps[-1].url_path == target_path)
            )
            if not same_target:
                continue
            sim = _cosine_similarity(pb.embedding, candidate.embedding)
            threshold = MENU_MERGE_SIMILARITY if (candidate.menu_id and pb.menu_id == candidate.menu_id) else MERGE_SIMILARITY
            if sim >= threshold:
                pb.success_count += 1
                pb.last_used_at = time.time()
                pb.steps = candidate.steps
                if candidate.menu_id:
                    pb.menu_id = candidate.menu_id
                await self._save_item(pb)
                return pb

        await self._save_item(candidate)
        return candidate

    async def record_failure(self, playbook_ids: List[str]) -> None:
        if not playbook_ids:
            return
        items = {pb.playbook_id: pb for pb in await self.list_all()}
        now = time.time()
        for pid in playbook_ids:
            pb = items.get(pid)
            if pb is None:
                continue
            pb.fail_count += 1
            pb.last_used_at = now
            await self._save_item(pb)

    async def search(
        self,
        query: str,
        top_k: int = 2,
        min_score: float = MIN_SEARCH_SCORE,
    ) -> List[NavigationPlaybook]:
        q = _mask_intent(query)
        if not q:
            return []
        all_items = [pb for pb in await self.list_all() if not pb.is_expired()]
        if not all_items:
            return []
        embs = await get_embeddings([q])
        if not embs or not embs[0]:
            return []
        q_vec = embs[0]

        scored: List[tuple[float, NavigationPlaybook]] = []
        for pb in all_items:
            sim = _cosine_similarity(q_vec, pb.embedding)
            eff = sim * pb.reliability()
            if eff >= min_score:
                scored.append((eff, pb))
        scored.sort(key=lambda x: -x[0])
        return [pb for _, pb in scored[:top_k]]


playbook_store = PlaybookStore()
