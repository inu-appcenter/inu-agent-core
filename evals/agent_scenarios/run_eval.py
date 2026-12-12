"""챗불이 에이전트 시나리오 평가 실행기.

scenarios.jsonl의 학생 요청을 Agent Task API(/api/v1/agent/stream, /resume)로 보내고,
대화 전체를 기록한다. 채점은 하지 않는다: 결과는 구현을 모르는 평가자가 실제 사이트와 대조해 채점한다.

- 에이전트가 되물으면(ASK_USER) 시나리오의 persona로 답한다(보기가 있으면 persona와 가장 겹치는 보기).
- 승인 카드(CONFIRM_REQUIRED)는 항상 거절한다. 평가 중에 실제 기록이 남으면 안 된다.
- 단말기 작업(ACTION_REQUIRED)은 기본 컨텍스트(확장 없음)에서는 나오지 않아야 한다. 나오면 실패로 돌려준다.

사용:
  python evals/agent_scenarios/run_eval.py --base https://inu-agent-core.inuappcenter.kr \
      --scenarios evals/agent_scenarios/scenarios.jsonl --out evals/agent_scenarios/results
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

if sys.stdout.encoding != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8")

MAX_INTERRUPTS = 6
TIMEOUT = 240


def _events(client: httpx.Client, url: str, body: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    with client.stream("POST", url, json=body, timeout=TIMEOUT) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if line.startswith("data: "):
                try:
                    out.append(json.loads(line[6:]))
                except json.JSONDecodeError:
                    pass
    return out


def _pick_answer(ask: Dict[str, Any], persona: str) -> str:
    options = [str(o) for o in ask.get("options") or []]
    if not options:
        return persona or "잘 모르겠어요. 일반적인 기준으로 알려주세요."
    words = set(re.findall(r"[0-9A-Za-z가-힣]+", persona))

    def score(opt: str) -> int:
        return sum(1 for w in re.findall(r"[0-9A-Za-z가-힣]+", opt) if w in words or any(w in p for p in words))

    best = max(options, key=score)
    return best if score(best) > 0 else persona or options[0]


def _summarize(events: List[Dict[str, Any]], log: List[Dict[str, Any]]) -> Dict[str, Any]:
    """이벤트 묶음을 사람이 읽는 기록으로 줄이고, 마지막 상태와 대기 정보를 돌려준다."""
    text: List[str] = []
    state: Dict[str, Any] = {"task_id": None, "status": None, "ask": None, "confirmation": None, "action": None}
    for e in events:
        t = e.get("event_type")
        if e.get("task_id"):
            state["task_id"] = e["task_id"]
        if t == "TOKEN":
            text.append(e.get("content") or "")
        elif t == "TASK":
            state["status"] = e.get("task_status")
        elif t == "PLAN":
            log.append({"type": "plan", "plan": [f"[{p.get('status')}] {p.get('content')}" for p in e.get("plan") or []]})
        elif t == "ASK_USER":
            state["ask"] = e.get("ask") or {}
            log.append({"type": "agent_asks", "question": state["ask"].get("question"), "options": state["ask"].get("options")})
        elif t == "CONFIRM_REQUIRED":
            state["confirmation"] = e.get("confirmation") or {}
            log.append({"type": "approval_card", "card": state["confirmation"]})
        elif t == "ACTION_REQUIRED":
            state["action"] = e.get("action") or {}
            log.append({"type": "device_action", "protocol": state["action"].get("protocol"),
                        "url": (state["action"].get("request") or {}).get("url")})
        elif t in ("STATUS", "TOOL_STATUS", "STEP"):
            title = e.get("status_title") or e.get("title") or e.get("content")
            if title:
                log.append({"type": "status", "text": str(title)[:200]})
        elif t == "ERROR":
            log.append({"type": "error", "text": str(e.get("content") or e.get("error") or e)[:500]})
    answer = "".join(text).strip()
    if answer:
        log.append({"type": "agent_says", "text": answer})
    return state


def run_scenario(base: str, sc: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    stream_url = f"{base}/api/v1/agent/stream"
    resume_url = f"{base}/api/v1/agent/resume"
    log: List[Dict[str, Any]] = []
    started = time.time()
    task_id: Optional[str] = None
    status: Optional[str] = None
    error: Optional[str] = None
    # 평가 요청은 에이전트 기억(경로 기억·플레이북)을 바꾸지 않게 출처를 표시한다
    with httpx.Client(headers={"X-Agent-Source": os.getenv("AGENT_EVAL_SOURCE", "eval")}) as client:
        try:
            for i, message in enumerate([sc["message"], *(sc.get("followups") or [])]):
                log.append({"type": "student_says", "text": message})
                body: Dict[str, Any] = {"message": message, "client": "WEB", "clientContext": ctx}
                if task_id:
                    body["taskId"] = task_id
                state = _summarize(_events(client, stream_url, body), log)
                task_id = state["task_id"] or task_id
                for _ in range(MAX_INTERRUPTS):
                    status = state["status"]
                    if status == "awaiting_user" and state["ask"] is not None:
                        answer = _pick_answer(state["ask"], sc.get("persona") or "")
                        log.append({"type": "student_says", "text": answer, "note": "answer to the agent's question"})
                        resume = {"taskId": task_id, "kind": "user_input", "answer": answer}
                    elif status == "awaiting_confirmation":
                        log.append({"type": "student_declines_card", "note": "evaluation never approves real changes"})
                        resume = {"taskId": task_id, "kind": "confirmation", "approved": False}
                    elif status == "awaiting_action" and state["action"] is not None:
                        log.append({"type": "device_unavailable", "note": "no extension in this evaluation"})
                        resume = {"taskId": task_id, "kind": "client_action", "action_id": state["action"].get("action_id"),
                                  "success": False, "error_code": "NO_DEVICE", "error_message": "단말기가 연결되어 있지 않습니다."}
                    else:
                        break
                    resume.update({"client": "WEB", "clientContext": ctx})
                    state = _summarize(_events(client, resume_url, resume), log)
                status = state["status"]
        except Exception as e:  # 네트워크·서버 오류도 결과로 남긴다
            error = f"{type(e).__name__}: {e}"
            log.append({"type": "error", "text": error})
    return {
        "id": sc["id"], "category": sc.get("category"), "status": status, "error": error,
        "seconds": round(time.time() - started, 1), "transcript": log,
    }


def to_markdown(sc: Dict[str, Any], res: Dict[str, Any]) -> str:
    lines = [f"## {sc['id']} ({sc.get('category')})", "", f"- 상태: {res['status']} / {res['seconds']}초" + (f" / 오류: {res['error']}" if res["error"] else ""), ""]
    for item in res["transcript"]:
        t = item["type"]
        if t == "student_says":
            lines.append(f"**학생:** {item['text']}" + (" _(에이전트 질문에 대한 답)_" if item.get("note") else ""))
        elif t == "agent_says":
            lines.append(f"**에이전트:**\n\n{item['text']}\n")
        elif t == "agent_asks":
            lines.append(f"**에이전트 질문:** {item['question']} 보기: {item.get('options')}")
        elif t == "approval_card":
            lines.append(f"**승인 카드:** {json.dumps(item['card'], ensure_ascii=False)[:600]}")
        elif t == "student_declines_card":
            lines.append("_(평가 규칙상 승인 카드는 거절함)_")
        elif t == "plan":
            lines.append(f"_계획: {' / '.join(item['plan'])}_")
        elif t == "status":
            lines.append(f"_진행: {item['text']}_")
        elif t == "device_action":
            lines.append(f"_단말기 작업 요청: {item.get('protocol')} {item.get('url')}_")
        elif t == "device_unavailable":
            lines.append("_(단말기 없음으로 응답)_")
        elif t == "error":
            lines.append(f"**오류:** {item['text']}")
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="https://inu-agent-core.inuappcenter.kr")
    ap.add_argument("--scenarios", default=str(Path(__file__).with_name("scenarios.jsonl")))
    ap.add_argument("--out", default=str(Path(__file__).with_name("results")))
    ap.add_argument("--only", default="", help="쉼표로 구분한 시나리오 ID")
    ap.add_argument("--workers", type=int, default=3)
    args = ap.parse_args()

    scenarios = [json.loads(l) for l in Path(args.scenarios).read_text(encoding="utf-8").splitlines() if l.strip()]
    if args.only:
        wanted = set(args.only.split(","))
        scenarios = [s for s in scenarios if s["id"] in wanted]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    ctx: Dict[str, Any] = {}  # 확장 없는 웹 사용자. 로그인 사이트는 연동 안내가 나와야 한다.

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        results = list(pool.map(lambda s: run_scenario(args.base, s, ctx), scenarios))

    by_id = {s["id"]: s for s in scenarios}
    with (out / "results.jsonl").open("w", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    (out / "transcripts.md").write_text("\n\n".join(to_markdown(by_id[r["id"]], r) for r in results), encoding="utf-8")
    for r in results:
        print(f"{r['id']:>4} {r['category'] or '':<10} {r['status'] or '-':<22} {r['seconds']:>6}s {r['error'] or ''}")


if __name__ == "__main__":
    main()
