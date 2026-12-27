"""
에피소드(턴 하나의 경험)와 신호(그 답이 맞았는지)를 남기는 저장소.

재귀 개선 구조의 1·2층이다.
  ① 에피소드: 학생 질문(개인정보 제거) → 부른 도구 → 답이 나온 근거 경로(refs) → 답.
  ② 신호: 👍/👎, 정정·재질문 같은 암묵 신호, 근거 대조 판정, 평가 채점 결과.
경로 기억(route_memory.py)과 개선 배치(scripts/)는 이 둘만 읽는다.

개인 기록을 조회한 턴(포털 성적·도서관 대출 등)은 질문·답·근거 원문을 남기지 않고 도구 이름과 경로만 남긴다.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional
from uuid import uuid4

from pydantic import BaseModel, Field
import redis.asyncio as aioredis

from app.agent.route_memory import _mask_intent, _normalize_url_path, is_volatile_path
from app.core.anonymizer import sanitize_text
from app.core.config import settings
from app.core.file_io import append_line
from app.core.logging import logger
from app.core.redis_client import redis_manager

EPISODE_STREAM = "inu_agent:episodes"
SIGNAL_STREAM = "inu_agent:signals"
EPISODE_INDEX_PREFIX = "inu_agent:ep_idx:"
EPISODE_INDEX_TTL_SECONDS = 7 * 24 * 3600
STREAM_MAXLEN = 50_000
DATA_DIR = Path(__file__).resolve().parents[2] / "data"
EVIDENCE_CHARS = 16000
EVIDENCE_PER_TOOL = 5000
ANSWER_CHARS = 4000

# 개인 기록을 읽는 도구: 이 도구를 쓴 턴은 질문·답·근거 원문을 남기지 않는다
_PERSONAL_TOOL_RE = re.compile(r"^(action_|api_get(All)?(Grade|My|Student)|portal_)", re.I)
_CONTROL_TOOLS = {"update_plan", "ask_user", "request_confirmation"}
_AUTH_BLOCKED_RE = re.compile(r"NO_DEVICE|auth_required|LOGIN_REQUIRED|로그인이 필요|계정 연동")
_ARTICLE_RE = re.compile(r"^(.+?제\d+조(?:의\d+)?)")
_SNAPSHOT_URL_RE = re.compile(r"^URL:\s*(https?://\S+)", re.MULTILINE)
_NAV_BROWSER_TOOLS = frozenset({
    "browser_open", "browser_click", "browser_type", "browser_select", "browser_back",
})


def _append_page_ref(refs: List[str], url: str) -> bool:
    path = _normalize_url_path(url) if url else ""
    if path and not is_volatile_path(path):
        refs.append(f"page:{path}")
        return True
    return False

SignalKind = Literal[
    "feedback_up", "feedback_down",          # 학생이 직접 누른 평가
    "correction", "rephrase", "loop_guard",  # 서버가 본 암묵 신호(모두 부정)
    "judge_pass", "judge_fail",              # 근거 대조 판정 배치
    "eval_pass", "eval_fail",                # 평가 실행 채점
]
POSITIVE_SIGNALS = {"feedback_up", "judge_pass", "eval_pass"}
NEGATIVE_SIGNALS = {"feedback_down", "correction", "rephrase", "loop_guard", "judge_fail", "eval_fail"}


class Episode(BaseModel):
    episode_id: str = Field(default_factory=lambda: f"ep_{uuid4().hex[:12]}")
    task_id: str
    turn: int
    ts: float = Field(default_factory=time.time)
    source: str = "prod"
    client: str = ""
    question: str = ""
    tools: List[str] = Field(default_factory=list)
    refs: List[str] = Field(default_factory=list)
    evidence: str = ""
    answer: str = ""
    personal: bool = False
    auth_blocked: bool = False
    draft_len: int = 0
    answer_len: int = 0
    latency_ms: int = 0
    loop_guard: bool = False
    injected_routes: List[str] = Field(default_factory=list)
    route_id: Optional[str] = None
    failed_actions: List[Dict[str, str]] = Field(default_factory=list)


class Signal(BaseModel):
    signal_id: str = Field(default_factory=lambda: f"sg_{uuid4().hex[:12]}")
    kind: SignalKind
    task_id: str
    turn: int
    episode_id: Optional[str] = None
    source: str = "prod"
    ts: float = Field(default_factory=time.time)
    note: str = ""


# --------------------------------------------------------------------------- 근거 경로
_FIELD_RE = {k: re.compile(r'"%s"\s*:\s*"((?:[^"\\]|\\.)*)"' % k) for k in ("source", "cite", "url", "title")}


def _field(chunk: str, key: str) -> str:
    m = _FIELD_RE[key].search(chunk)
    if not m:
        return ""
    try:
        return json.loads(f'"{m.group(1)}"')
    except Exception:
        return m.group(1)


def _knowledge_refs(content: str) -> List[str]:
    """search_knowledge 결과에서 근거 경로를 뽑는다. 결과는 길이 제한으로 잘린 JSON일 수 있어 조각 단위로 읽는다."""
    refs: List[str] = []
    chunks = re.split(r'\{\s*"id"\s*:', content)[1:]
    for chunk in chunks[:6]:
        source, cite, url, title = (_field(chunk, k) for k in ("source", "cite", "url", "title"))
        if source == "law":
            m = _ARTICLE_RE.match(cite.split(" http")[0].strip())
            if m:
                refs.append(f"law:{m.group(1).strip()}")
                continue
        if source == "admin" and title:
            refs.append(f"admin:{title[:40]}")
            continue
        if not _append_page_ref(refs, url) and source in ("notice", "attachment"):
            refs.append("knowledge:notice")
    return refs


def _campus_web_refs(content: str) -> List[str]:
    """search_campus_web 결과 JSON(또는 잘린 텍스트)에서 상위 3개 결과의 페이지 경로만 추출한다."""
    urls: List[str] = []
    try:
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            return []
        results = parsed.get("results")
        if not isinstance(results, list):
            return []
        for item in results[:3]:
            if isinstance(item, dict) and isinstance(item.get("url"), str) and item["url"]:
                urls.append(item["url"])
    except json.JSONDecodeError:
        # 잘린 JSON에서는 결과 객체 경계별로 첫 "url"만 취해 attachments[].url 혼입을 막는다.
        chunks = re.split(r'\{\s*"site_id"\s*:', content)[1:]
        for chunk in chunks[:3]:
            head = chunk.split('"attachments"', 1)[0]
            url = _field(head, "url")
            if url:
                urls.append(url)
    refs: List[str] = []
    for url in urls:
        _append_page_ref(refs, url)
    return refs


def _notice_ref(args: Dict[str, Any]) -> str:
    boards = args.get("boards") or ["전체"]
    kws = args.get("keywords") or []
    if isinstance(boards, str):
        boards = [boards]
    if isinstance(kws, str):
        kws = [kws]
    return f"notice:{','.join(map(str, boards[:3]))}|{','.join(map(str, kws[:4]))}"


def turn_messages(task: Any) -> List[Dict[str, Any]]:
    """마지막 사용자 발화 뒤의 메시지(이번 턴)."""
    msgs = list(getattr(task, "messages", []) or [])
    for i in range(len(msgs) - 1, -1, -1):
        if msgs[i].get("role") == "user":
            return msgs[i + 1:]
    return msgs


def extract_refs(task: Any) -> tuple[List[str], List[str], str, bool, bool]:
    """(도구 이름, 근거 경로, 공개 근거 원문 일부, 개인 기록 조회 여부, 연동 막힘 여부)."""
    tools: List[str] = []
    refs: List[str] = []
    evidence: List[str] = []
    personal = blocked = False
    call_args: Dict[str, Dict[str, Any]] = {}
    for m in turn_messages(task):
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "")
            if not name or name in _CONTROL_TOOLS:
                continue
            tools.append(name)
            try:
                call_args[str(tc.get("id"))] = json.loads(fn.get("arguments") or "{}")
            except Exception:
                call_args[str(tc.get("id"))] = {}
        if m.get("role") != "tool":
            continue
        name = str(m.get("name") or "")
        content = str(m.get("content") or "")
        if not name or name in _CONTROL_TOOLS:
            continue
        if _AUTH_BLOCKED_RE.search(content[:2000]):
            blocked = True
        if _PERSONAL_TOOL_RE.search(name):
            personal = True
            refs.append(f"tool:{name}")
            continue
        args = call_args.get(str(m.get("tool_call_id")), {})
        if name == "search_knowledge":
            refs += _knowledge_refs(content)
        elif name == "search_campus_web":
            refs += _campus_web_refs(content)
        elif name == "search_notices":
            refs.append(_notice_ref(args))
        elif name in _NAV_BROWSER_TOOLS:
            m_url = _SNAPSHOT_URL_RE.search(content[:2000])
            url = (m_url.group(1) if m_url else "") or str(args.get("url") or "")
            _append_page_ref(refs, url)
        elif name in ("browser_inspect_image", "browser_read"):
            pass
        elif name == "read_site_guide":
            refs.append(f"guide:{args.get('site_id') or args.get('site') or ''}")
        else:
            refs.append(f"tool:{name}")
        evidence.append(f"[{name}]\n{content[:EVIDENCE_PER_TOOL]}")
    # 후속 질문은 앞 턴에서 찾은 근거로 답하는 일이 많아 같은 대화의 이전 도구 결과도 판정 근거에 붙인다(경로에는 넣지 않는다)
    earlier = _earlier_evidence(task)
    if earlier:
        evidence.append("[이전 질문에서 찾은 근거]\n" + earlier)
    uniq = list(dict.fromkeys(r for r in refs if r and not r.endswith(":")))
    return list(dict.fromkeys(tools)), uniq[:12], "\n\n".join(evidence)[:EVIDENCE_CHARS], personal, blocked


def _earlier_evidence(task: Any) -> str:
    msgs = list(getattr(task, "messages", []) or [])
    cur = len(msgs) - len(turn_messages(task))
    parts: List[str] = []
    for m in reversed(msgs[:cur]):
        name = str(m.get("name") or "")
        if m.get("role") != "tool" or not name or name in _CONTROL_TOOLS or _PERSONAL_TOOL_RE.search(name):
            continue
        parts.append(f"[{name}]\n{str(m.get('content') or '')[:3000]}")
        if len(parts) >= 3:
            break
    return "\n\n".join(reversed(parts))


def build_episode(task: Any, source: str, latency_ms: int, draft_len: int, loop_guard: bool,
                  injected_routes: List[str],
                  failed_actions: Optional[List[Dict[str, str]]] = None) -> Episode:
    tools, refs, evidence, personal, blocked = extract_refs(task)
    answer = ""
    for m in reversed(task.messages):
        if m.get("role") == "assistant" and isinstance(m.get("content"), str) and m.get("content"):
            answer = m["content"]
            break
    question = _mask_intent(task.latest_user_message()) if hasattr(task, "latest_user_message") else ""
    return Episode(
        task_id=task.task_id,
        turn=sum(1 for m in task.messages if m.get("role") == "user"),
        source=source,
        client=str(getattr(task, "client", "") or ""),
        question=question,
        tools=tools,
        refs=refs,
        evidence="" if personal else sanitize_text(evidence),
        answer="" if personal else sanitize_text(answer)[:ANSWER_CHARS],
        personal=personal,
        auth_blocked=blocked,
        draft_len=draft_len,
        answer_len=len(answer),
        latency_ms=latency_ms,
        loop_guard=loop_guard,
        injected_routes=list(injected_routes),
        failed_actions=list(failed_actions or []),
    )


# --------------------------------------------------------------------------- 암묵 신호
_CORRECTION_RE = re.compile(
    r"^\s*(아니|아뇨|아닌데|그게 아니|그거 말고|틀렸|틀린|잘못|다시 (알려|찾아|확인)|정확하지 않|이상한데|말이 안)"
)


def implicit_signal_kind(new_message: str) -> Optional[str]:
    """다음 턴 첫마디가 앞 답을 바로잡는 말이면 'correction'."""
    return "correction" if _CORRECTION_RE.search(str(new_message or "")) else None


# --------------------------------------------------------------------------- 저장소
class EpisodeStore:
    """Redis Stream 우선, 쓸 수 없으면 data/*.jsonl에 덧붙인다."""

    def __init__(self, data_dir: Optional[Path] = None) -> None:
        self._redis: Optional[aioredis.Redis] = None
        self._redis_unavailable = False
        self._dir = data_dir or DATA_DIR
        self._episode_index: Dict[str, Episode] = {}

    async def _get_redis(self) -> Optional[aioredis.Redis]:
        if self._redis_unavailable:
            return None
        if self._redis is not None:
            return self._redis
        return await redis_manager.get_client()

    def _file(self, stream: str) -> Path:
        return self._dir / ("episodes.jsonl" if stream == EPISODE_STREAM else "signals.jsonl")

    async def _append(self, stream: str, payload: str) -> None:
        r = await self._get_redis()
        if r is not None:
            try:
                await r.xadd(stream, {"data": payload}, maxlen=STREAM_MAXLEN, approximate=True)
                return
            except Exception as e:
                logger.warning(f"[EpisodeStore] xadd failed ({type(e).__name__}); using local JSONL.")
        try:
            await asyncio.to_thread(append_line, self._file(stream), payload)
        except Exception as e:
            logger.warning(f"[EpisodeStore] local append failed: {e}")

    async def _read(self, stream: str, since_ts: float) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        r = await self._get_redis()
        if r is not None:
            try:
                start = f"{int(since_ts * 1000)}-0"
                for _, fields in await r.xrange(stream, min=start, max="+"):
                    try:
                        rows.append(json.loads(fields.get("data") or "{}"))
                    except (json.JSONDecodeError, TypeError, ValueError) as exc:
                        logger.debug(f"[EpisodeStore] Skipped malformed Redis episode: {exc}")
                        continue
                return rows
            except Exception as e:
                logger.warning(f"[EpisodeStore] xrange failed ({type(e).__name__}); using local JSONL.")
        path = self._file(stream)
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                except (json.JSONDecodeError, TypeError, ValueError) as exc:
                    logger.debug(f"[EpisodeStore] Skipped malformed JSONL episode: {exc}")
                    continue
                if float(row.get("ts") or 0) >= since_ts:
                    rows.append(row)
        return rows

    async def add_episode(self, ep: Episode) -> None:
        payload = ep.model_dump_json()
        await self._append(EPISODE_STREAM, payload)
        idx_key = f"{ep.task_id}:{ep.turn}"
        self._episode_index[idx_key] = ep
        if len(self._episode_index) > 2000:
            oldest_key = next(iter(self._episode_index))
            self._episode_index.pop(oldest_key, None)
        r = await self._get_redis()
        if r is not None:
            try:
                await r.set(f"{EPISODE_INDEX_PREFIX}{idx_key}", payload, ex=EPISODE_INDEX_TTL_SECONDS)
            except Exception as e:
                logger.warning(f"[EpisodeStore] index set failed ({type(e).__name__})")

    async def add_signal(self, sg: Signal) -> None:
        await self._append(SIGNAL_STREAM, sg.model_dump_json())

    async def episodes(self, since_ts: float = 0.0) -> List[Episode]:
        return [Episode.model_validate(r) for r in await self._read(EPISODE_STREAM, since_ts)]

    async def signals(self, since_ts: float = 0.0) -> List[Signal]:
        return [Signal.model_validate(r) for r in await self._read(SIGNAL_STREAM, since_ts)]

    async def find_episode(self, task_id: str, turn: Optional[int] = None, since_ts: float = 0.0) -> Optional[Episode]:
        """task_id(와 turn)에 해당하는 가장 최근 에피소드."""
        if turn is not None:
            idx_key = f"{task_id}:{turn}"
            cached = self._episode_index.get(idx_key)
            if cached is not None and cached.ts >= since_ts:
                return cached
            r = await self._get_redis()
            if r is not None:
                try:
                    raw = await r.get(f"{EPISODE_INDEX_PREFIX}{idx_key}")
                    if raw:
                        ep = Episode.model_validate_json(raw)
                        if ep.ts >= since_ts:
                            return ep
                except Exception as e:
                    logger.warning(f"[EpisodeStore] index get failed ({type(e).__name__})")
        hits = [e for e in await self.episodes(since_ts) if e.task_id == task_id and (turn is None or e.turn == turn)]
        return max(hits, key=lambda e: e.ts) if hits else None


episode_store = EpisodeStore()

