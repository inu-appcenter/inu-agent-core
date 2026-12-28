"""
경로 기억 v2: "이런 질문은 이 근거에서 답이 나왔다"를 기억하고, 맞았다는 신호가 있을 때만 다음 질문에 힌트로 준다.

playbook.py(브라우저 탐색만, 대화가 끝나면 성공)와 다른 점:
- 모든 도구의 근거 경로를 기억한다: 학칙 조문(law:), 안내 페이지(page:), 공지 게시판+검색어(notice:), 사이트 안내(guide:), 도구(tool:).
- 새 경로는 '후보'다. 힌트로 쓰지 않는다. 👍·판정 PASS가 오거나, 부정 신호 없이 서로 다른 대화 3번에서 같은 경로로 답하면 '확정'이 된다.
- 👎·정정·재질문·판정 FAIL·반복 방지 작동은 감점이다. 확정 경로도 실패가 성공을 따라잡으면 후보로 내려가고, 실패가 쌓이면 지운다.
- 근거 종류마다 수명이 있다. 공지 경로는 학기가 끝나면, 나머지는 1년 동안 다시 쓰이지 않으면 만료된다.
- 평가·테스트 요청은 기억을 바꾸지 않는다(호출하는 쪽에서 source를 보고 거른다).
"""
from __future__ import annotations

import json
import math
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional
from urllib.parse import urlparse
from uuid import uuid4

from pydantic import BaseModel, Field
import redis.asyncio as aioredis

from app.core.anonymizer import sanitize_text
from app.core.config import settings
from app.core.file_io import atomic_write_text
from app.core.logging import logger
from app.core.redis_client import redis_manager
from app.llm.embeddings import get_embeddings

_STUDENT_ID_RE = re.compile(r"\b(?:19|20)\d{7}\b")
_VOLATILE_PATH_RE = re.compile(r"artclView|/bulletins/|boardView|/view\.do\b|/bbs/[^/]+/\d+/\d+", re.I)
_FAIL_ANSWER_RE = re.compile(
    r"찾지\s*못했|확인하지\s*못했|로그인이\s*필요|대신\s*처리할\s*수\s*없|오류가\s*발생",
)


def is_volatile_path(url_path: str) -> bool:
    return bool(_VOLATILE_PATH_RE.search(str(url_path or "")))


def _mask_intent(text: str) -> str:
    cleaned = _STUDENT_ID_RE.sub("[학번]", sanitize_text(str(text or "")))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:120]


def _normalize_url_path(url: str) -> str:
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


from app.agent.episodes import Signal, episode_store

ROUTE_REDIS_KEY = "inu_agent:routes"
ROUTE_VERSION_KEY = "inu_agent:routes:ver"
DEFAULT_ROUTE_FILE = Path(__file__).resolve().parents[2] / "data" / "routes.json"
MAX_ROUTES = 1000
MERGE_SIMILARITY = 0.86       # 같은 의도로 볼 질문 유사도(근거 경로도 겹쳐야 합친다)
MIN_REF_OVERLAP = 0.5         # 합칠 때 근거 경로가 이만큼 겹쳐야 한다
SEARCH_SIMILARITY = 0.78      # 힌트로 꺼낼 질문 유사도
PROMOTE_CONVERSATIONS = 2     # 부정 신호 없이 이만큼 서로 다른 대화에서 쓰이면 확정
DROP_FAILS = 2                # 실패가 이 이상이고 성공보다 많으면 지운다
STABLE_TTL_DAYS = 365
MAX_CONVERSATIONS_KEPT = 20
MEM_CACHE_TTL_SECONDS = 30.0

_TRIVIAL_FOLLOWUP_RE = re.compile(
    r"^(?:응|네|예|그래|좋아|ㅇㅇ|ㄱㄱ|오케이|ok|okay|yes|확인|보여줘|했어|알려줘|계속|이어서|진행해|해줘|다음|고마워|감사|다음엔\s*헤매지마|직접\s*조작을\s*마쳤어요.*)$",
    re.I,
)


def is_trivial_followup(text: str) -> bool:
    """'응', '했어', '보여줘' 같은 추임새·제어 단문인지 판별한다."""
    cleaned = re.sub(r"[.!?~…\s]+", "", str(text or ""))
    if len(cleaned) <= 1:
        return True
    stripped = str(text or "").strip().rstrip(".!?~… ")
    if _TRIVIAL_FOLLOWUP_RE.match(stripped):
        return True
    return False


def resolve_goal_question(messages: List[Dict[str, Any]]) -> str:
    """대화 이력에서 추임새를 거슬러 올라가 가장 최근의 실질 목표 질문을 돌려준다."""
    user_texts = [
        str(m.get("content") or "").strip()
        for m in messages
        if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), str)
    ]
    for text in reversed(user_texts):
        if text and not is_trivial_followup(text):
            return text
    return ""

POSITIVE = {"feedback_up", "judge_pass", "eval_pass"}
NEGATIVE = {"feedback_down", "correction", "rephrase", "loop_guard", "judge_fail", "eval_fail"}


def semester_end(today: Optional[date] = None) -> date:
    """이번 학기(계절학기 포함)가 끝나는 날: 3~8월 → 8월 31일, 9~2월 → 2월 말."""
    d = today or date.today()
    if 3 <= d.month <= 8:
        return date(d.year, 8, 31)
    year = d.year + 1 if d.month >= 9 else d.year
    return date(year, 3, 1) - timedelta(days=1)


def _end_ts(d: date) -> float:
    return datetime(d.year, d.month, d.day, 23, 59, 59).timestamp()


def ref_label(ref: str) -> str:
    """근거 경로를 사람이 읽는 말로."""
    kind, _, val = ref.partition(":")
    if kind == "law":
        return val
    if kind == "page":
        return f"안내 페이지 {val}"
    if kind == "notice":
        boards, _, kws = val.partition("|")
        return f"공지 검색(게시판 {boards}, 검색어 {kws or '없음'})"
    if kind == "guide":
        return f"read_site_guide({val})"
    if kind == "tool":
        return f"{val} 도구"
    if kind == "knowledge":
        return "학교 지식 검색의 공지·첨부"
    return ref


class RouteRecord(BaseModel):
    route_id: str = Field(default_factory=lambda: f"rt_{uuid4().hex[:12]}")
    intent_text: str
    refs: List[str] = Field(default_factory=list)
    tools: List[str] = Field(default_factory=list)
    steps: List[PlaybookStep] = Field(default_factory=list)  # 브라우저로 찾은 경우의 탐색 단계
    status: Literal["candidate", "confirmed"] = "candidate"
    conversations: List[str] = Field(default_factory=list)   # 이 경로로 답한 서로 다른 대화(task_id)
    success_count: int = 0                                    # 독립적인 긍정 신호 수
    fail_count: int = 0
    seen_count: int = 1
    created_at: float = Field(default_factory=time.time)
    last_used_at: float = Field(default_factory=time.time)
    expires_at: float = 0.0
    embedding: List[float] = Field(default_factory=list)

    def is_expired(self, now: Optional[float] = None) -> bool:
        return bool(self.expires_at) and (now or time.time()) > self.expires_at

    def should_drop(self) -> bool:
        return self.fail_count >= DROP_FAILS and self.fail_count > self.success_count

    def public(self) -> Dict[str, Any]:
        d = self.model_dump(exclude={"embedding", "conversations"})
        d["conversation_count"] = len(self.conversations)
        d["expires"] = datetime.fromtimestamp(self.expires_at).strftime("%Y-%m-%d") if self.expires_at else None
        return d


def expiry_for(refs: List[str], now: Optional[float] = None) -> float:
    now = now or time.time()
    stable = now + STABLE_TTL_DAYS * 86400
    if any(r.startswith("notice:") or r == "knowledge:notice" for r in refs):
        return min(stable, _end_ts(semester_end(date.fromtimestamp(now))))
    return stable


def _overlap(a: List[str], b: List[str]) -> float:
    if not a or not b:
        return 0.0
    sa, sb = set(a), set(b)
    return len(sa & sb) / min(len(sa), len(sb))


def _contains_deprecated_host(refs: List[str], steps: List[PlaybookStep]) -> bool:
    from app.agent.site_map import DEPRECATED_CAMPUS_HOSTS

    for ref in refs or []:
        r_low = str(ref or "").lower()
        if any(host in r_low for host in DEPRECATED_CAMPUS_HOSTS):
            return True
    for step in steps or []:
        p_low = str(getattr(step, "url_path", "") or "").lower()
        if any(host in p_low for host in DEPRECATED_CAMPUS_HOSTS):
            return True
    return False


def format_route_hints(routes: List[RouteRecord]) -> str:
    if not routes:
        return ""
    lines = ["[비슷한 질문에서 확인된 답의 출처 — 참고용. 이번 질문과 다르면 무시하고, 답은 이번에 찾은 근거로만 쓰세요]"]
    for i, r in enumerate(routes, 1):
        where = ", ".join(ref_label(x) for x in r.refs[:4]) or ", ".join(r.tools[:3])
        line = f"{i}. \"{r.intent_text}\" → {where} (확인 {max(r.success_count, len(r.conversations))}회)"
        if r.steps:
            parts = []
            for s in r.steps[:8]:
                parts.append(f"열기({s.url_path})" if s.op == "open" else (f"[{s.element_label}]" if s.element_label else s.op))
            line += f"\n   화면 경로: {' → '.join(parts)}"
        lines.append(line)
    return "\n".join(lines)


class RouteMemory:
    def __init__(self, file_path: Optional[Path] = None) -> None:
        self._redis: Optional[aioredis.Redis] = None
        self._redis_unavailable = False
        self._file_path = file_path or DEFAULT_ROUTE_FILE
        self._cache: Optional[Dict[str, RouteRecord]] = None
        self._cache_mtime: float = 0.0
        self._mem_items: Optional[List[RouteRecord]] = None
        self._mem_ver: Optional[str] = None
        self._mem_ts: float = 0.0

    # ---------------------------------------------------------------- 저장
    async def _get_redis(self) -> Optional[aioredis.Redis]:
        if self._redis_unavailable:
            return None
        if self._redis is not None:
            return self._redis
        return await redis_manager.get_client()

    def _file_mtime(self) -> float:
        try:
            return self._file_path.stat().st_mtime
        except OSError:
            return 0.0

    def _load_local(self) -> Dict[str, RouteRecord]:
        # 개선 배치처럼 다른 프로세스가 파일을 고쳤으면 다시 읽는다
        if self._cache is not None and self._file_mtime() == self._cache_mtime:
            return self._cache
        loaded: Dict[str, RouteRecord] = {}
        if self._file_path.exists():
            try:
                for item in json.loads(self._file_path.read_text(encoding="utf-8")) or []:
                    r = RouteRecord.model_validate(item)
                    loaded[r.route_id] = r
            except Exception as e:
                logger.warning(f"[RouteMemory] Failed to load local file: {e}")
        self._cache = loaded
        self._cache_mtime = self._file_mtime()
        return loaded

    def _save_local(self, items: Dict[str, RouteRecord]) -> None:
        self._cache = items
        try:
            atomic_write_text(
                self._file_path,
                json.dumps([r.model_dump() for r in items.values()], ensure_ascii=False, indent=1),
            )
            self._cache_mtime = self._file_mtime()
        except Exception as e:
            logger.warning(f"[RouteMemory] Failed to write local file: {e}")

    async def _bump_version(self, r: aioredis.Redis) -> None:
        try:
            await r.incr(ROUTE_VERSION_KEY)
        except Exception:
            pass
        self._mem_items = None
        self._mem_ver = None
        self._mem_ts = 0.0

    async def list_all(self, include_expired: bool = False) -> List[RouteRecord]:
        r = await self._get_redis()
        now = time.time()
        items: List[RouteRecord] = []
        if r is not None:
            try:
                cur_ver = str(await r.get(ROUTE_VERSION_KEY) or "0")
                if (
                    self._mem_items is not None
                    and self._mem_ver == cur_ver
                    and (now - self._mem_ts) < MEM_CACHE_TTL_SECONDS
                ):
                    items = list(self._mem_items)
                else:
                    for raw in (await r.hgetall(ROUTE_REDIS_KEY)).values():
                        try:
                            items.append(RouteRecord.model_validate_json(raw))
                        except (ValueError, TypeError) as exc:
                            logger.debug(f"[RouteMemory] Skipped invalid route record: {exc}")
                            continue
                    self._mem_items = list(items)
                    self._mem_ver = cur_ver
                    self._mem_ts = now
            except Exception as e:
                logger.warning(f"[RouteMemory] Redis read failed ({type(e).__name__}); using local JSON fallback.")
                items = list(self._load_local().values())
        else:
            items = list(self._load_local().values())
        return items if include_expired else [x for x in items if not x.is_expired(now)]

    async def get(self, route_id: str) -> Optional[RouteRecord]:
        r = await self._get_redis()
        if r is not None:
            try:
                raw = await r.hget(ROUTE_REDIS_KEY, route_id)
                if raw:
                    return RouteRecord.model_validate_json(raw)
                return None
            except Exception as e:
                logger.warning(f"[RouteMemory] Redis hget failed ({type(e).__name__}); falling back to local.")
        return self._load_local().get(route_id)

    async def _save(self, rec: RouteRecord) -> None:
        r = await self._get_redis()
        if r is not None:
            try:
                await r.hset(ROUTE_REDIS_KEY, rec.route_id, rec.model_dump_json())
                await self._bump_version(r)
                if await r.hlen(ROUTE_REDIS_KEY) > MAX_ROUTES:
                    await self._evict()
                return
            except Exception as e:
                logger.warning(f"[RouteMemory] Redis write failed ({type(e).__name__}); using local JSON fallback.")
        items = dict(self._load_local())
        items[rec.route_id] = rec
        if len(items) > MAX_ROUTES:
            for x in sorted(items.values(), key=lambda v: (v.status == "confirmed", v.last_used_at))[: len(items) - MAX_ROUTES]:
                items.pop(x.route_id, None)
        self._save_local(items)

    async def _evict(self) -> None:
        items = await self.list_all(include_expired=True)
        now = time.time()
        drop = [x for x in items if x.is_expired(now)]
        rest = sorted((x for x in items if not x.is_expired(now)), key=lambda v: (v.status == "confirmed", v.last_used_at))
        drop += rest[: max(0, len(items) - len(drop) - MAX_ROUTES)]
        for x in drop:
            await self.delete(x.route_id)

    async def delete(self, route_id: str) -> bool:
        r = await self._get_redis()
        if r is not None:
            try:
                deleted = bool(await r.hdel(ROUTE_REDIS_KEY, route_id))
                if deleted:
                    await self._bump_version(r)
                return deleted
            except Exception as e:
                logger.warning(f"[RouteMemory] Redis delete failed ({type(e).__name__}); using local JSON fallback.")
        items = dict(self._load_local())
        if route_id not in items:
            return False
        items.pop(route_id)
        self._save_local(items)
        return True

    # ---------------------------------------------------------------- 학습
    async def observe(self, question: str, refs: List[str], tools: List[str], task_id: str,
                      steps: Optional[List[PlaybookStep]] = None) -> Optional[RouteRecord]:
        """운영 대화 한 턴이 끝났을 때: 비슷한 후보·확정 경로가 있으면 대화를 더하고, 없으면 새 후보를 만든다.
        이것만으로는 힌트에 쓰이지 않는다(확정은 신호가 있어야 한다). 돌려준 route_id를 에피소드에 적어 신호와 잇는다."""
        intent = _mask_intent(question)
        if not intent or is_trivial_followup(intent) or not refs:
            return None
        if _contains_deprecated_host(refs, list(steps or [])):
            return None
        embs = await get_embeddings([intent])
        vec = embs[0] if embs and embs[0] else []
        now = time.time()
        best: Optional[RouteRecord] = None
        best_sim = 0.0
        for rec in await self.list_all():
            if _overlap(rec.refs, refs) < MIN_REF_OVERLAP:
                continue
            sim = _cosine_similarity(rec.embedding, vec) if vec else (1.0 if rec.intent_text == intent else 0.0)
            if sim >= MERGE_SIMILARITY and sim > best_sim:
                best, best_sim = rec, sim
        if best is None:
            rec = RouteRecord(intent_text=intent, refs=refs[:8], tools=tools[:8], steps=list(steps or [])[:15],
                              conversations=[task_id], expires_at=expiry_for(refs, now), embedding=vec)
            await self._save(rec)
            return rec
        best.seen_count += 1
        best.last_used_at = now
        if task_id not in best.conversations:
            best.conversations = (best.conversations + [task_id])[-MAX_CONVERSATIONS_KEPT:]
        # 근거 경로는 이번에 실제로 쓴 것을 앞에 두고 합친다(오래된 근거가 밀려나게)
        best.refs = list(dict.fromkeys(refs + best.refs))[:8]
        best.tools = list(dict.fromkeys(tools + best.tools))[:8]
        if steps:
            best.steps = list(steps)[:15]
        best.expires_at = max(best.expires_at, expiry_for(best.refs, now)) if not any(
            r.startswith("notice:") for r in best.refs) else expiry_for(best.refs, now)
        if (best.status == "candidate" and best.fail_count == 0
                and len(best.conversations) >= PROMOTE_CONVERSATIONS):
            best.status = "confirmed"
            logger.info(f"[RouteMemory] promoted {best.route_id} by {len(best.conversations)} conversations")
        await self._save(best)
        return best

    async def apply_signal(self, route_id: Optional[str], kind: str) -> Optional[RouteRecord]:
        if not route_id:
            return None
        rec = await self.get(route_id)
        if rec is None:
            return None
        rec.last_used_at = time.time()
        if kind in POSITIVE:
            rec.success_count += 1
            if rec.fail_count < rec.success_count:
                rec.status = "confirmed"
        elif kind in NEGATIVE:
            rec.fail_count += 1
            if rec.fail_count >= rec.success_count:
                rec.status = "candidate"
            if rec.should_drop():
                await self.delete(rec.route_id)
                logger.info(f"[RouteMemory] dropped {rec.route_id} after {rec.fail_count} failures")
                return None
        else:
            return rec
        await self._save(rec)
        return rec

    async def search(self, query: str, top_k: int = 2, min_score: float = SEARCH_SIMILARITY) -> List[RouteRecord]:
        """확정되고 만료되지 않은 경로만 꺼낸다."""
        q = _mask_intent(query)
        if not q:
            return []
        items = [x for x in await self.list_all() if x.status == "confirmed" and x.embedding]
        if not items:
            return []
        embs = await get_embeddings([q])
        if not embs or not embs[0]:
            return []
        try:
            from app.agent.tool_selector import _hidden_legacy_tools
            from app.tools.registry import tool_registry

            hidden_tools = _hidden_legacy_tools()
        except Exception:
            tool_registry = None  # type: ignore[assignment]
            hidden_tools = set()

        scored = []
        for x in items:
            if _contains_deprecated_host(x.refs, x.steps):
                continue
            if tool_registry is not None and (x.refs or x.tools):
                live_refs = []
                for ref in x.refs:
                    if ref.startswith("tool:"):
                        tname = ref.split(":", 1)[1]
                        if tname in hidden_tools or tool_registry.get_tool(tname) is None:
                            continue
                    live_refs.append(ref)
                live_tools = [
                    t for t in x.tools
                    if t not in hidden_tools and tool_registry.get_tool(t) is not None
                ]
                if x.refs and not live_refs:
                    continue
                if len(live_refs) != len(x.refs) or len(live_tools) != len(x.tools):
                    x = x.model_copy(update={"refs": live_refs, "tools": live_tools})
            sim = _cosine_similarity(embs[0], x.embedding)
            if sim >= min_score:
                scored.append((sim, x))
        scored.sort(key=lambda t: -t[0])
        return [x for _, x in scored[:top_k]]

    async def prune_stale_routes(self) -> int:
        """폐기된 도메인이나 존재하지 않는 도구만 참조하는 경로를 삭제한다."""
        try:
            from app.agent.tool_selector import _hidden_legacy_tools
            from app.tools.registry import tool_registry

            hidden_tools = _hidden_legacy_tools()
        except Exception:
            tool_registry = None  # type: ignore[assignment]
            hidden_tools = set()

        deleted = 0
        for rec in await self.list_all(include_expired=True):
            stale = _contains_deprecated_host(rec.refs, rec.steps)
            if not stale and tool_registry is not None and (rec.refs or rec.tools):
                tool_refs = [ref.split(":", 1)[1] for ref in rec.refs if ref.startswith("tool:")]
                live_tool_refs = [
                    t for t in tool_refs
                    if t not in hidden_tools and tool_registry.get_tool(t) is not None
                ]
                non_tool_refs = [ref for ref in rec.refs if not ref.startswith("tool:")]
                live_tools = [
                    t for t in rec.tools
                    if t not in hidden_tools and tool_registry.get_tool(t) is not None
                ]
                if rec.refs and not non_tool_refs and tool_refs and not live_tool_refs:
                    stale = True
                elif not rec.refs and rec.tools and not live_tools:
                    stale = True
            if stale and await self.delete(rec.route_id):
                deleted += 1
        if deleted:
            logger.info(f"[RouteMemory] pruned {deleted} stale routes")
        return deleted


route_memory = RouteMemory()

SIGNAL_LOOKBACK_SECONDS = 7 * 86400


async def submit_signal(kind: str, task_id: str, turn: int, source: str = "prod", note: str = "",
                        route_id: Optional[str] = None) -> Signal:
    """신호를 남기고, 운영 요청이면 그 턴의 경로 기억에 반영한다.
    route_id를 모르면 에피소드(task_id, turn)에서 찾는다."""
    ep = None
    if route_id is None:
        ep = await episode_store.find_episode(task_id, turn, since_ts=time.time() - SIGNAL_LOOKBACK_SECONDS)
        route_id = ep.route_id if ep else None
    sg = Signal(kind=kind, task_id=task_id, turn=turn, source=source, note=note[:500],
                episode_id=ep.episode_id if ep else None)
    await episode_store.add_signal(sg)
    if source == "prod" and route_id:
        await route_memory.apply_signal(route_id, kind)
    return sg
