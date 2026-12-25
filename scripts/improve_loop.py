"""
개선 배치(매일 1회): 운영 에피소드와 신호를 모아 판정하고, 고칠 거리를 사람이 볼 수 있게 정리한다.

  python -m scripts.improve_loop --hours 24 --sample 30 [--no-judge] [--out data/improve]

하는 일
1. 지난 --hours 동안의 운영(prod) 에피소드와 신호를 읽는다.
2. 부정 신호(👎·정정·재질문·반복 방지)가 붙은 에피소드 전부와 무작위 표본에 근거 대조 판정을 돌린다.
   판정 결과는 judge_pass / judge_fail 신호로 남고, 경로 기억에 바로 반영된다(확정·감점).
3. 실패를 원인별로 나눈다.
   - knowledge_gaps.jsonl: 지식 검색을 했는데 근거에 답이 없었다 → AI 서버 관리 콘솔에서 자료(admin_input·크롤 대상) 보강 후보
   - route_misses.jsonl: 지식 검색 밖의 도구·페이지에서 답을 못 찾았다 → 사이트 안내·도구 보강 후보
   - answer_issues.jsonl: 근거엔 답이 있는데 답을 잘못 썼다 → 스킬 문서·프롬프트 수정 후보
   - action_failures.jsonl: 개인 기록 턴 포함 모든 단말기 액션·파싱 실패 집계(개인정보 없음, 횟수·단계·에러코드)
   - eval_candidates.jsonl: 위 실패 질문(개인정보 제거). 사람이 골라 evals/agent_scenarios에 시나리오로 넣는다.
4. report.md: 신호 추이, 판정 결과, 응답 시간, 확정된 경로 수, 단말기 액션 실패 집계.

스킬·프롬프트·코드는 이 배치가 바꾸지 않는다. 수정안은 사람이 만들고 평가(40개·학칙 20개)를 통과해야 들어간다.
개인 기록을 조회한 턴(personal)은 원문이 없으므로 판정하지 않지만, failed_actions 메타데이터는 집계한다.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random

import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Dict, List

from app.agent.episodes import NEGATIVE_SIGNALS, Episode, episode_store
from app.agent.judge import judge_answer
from app.agent.route_memory import route_memory, submit_signal

ROOT = Path(__file__).resolve().parents[1]


def _pct(n: int, d: int) -> str:
    return f"{n}/{d} ({(100 * n / d):.0f}%)" if d else "0/0"


def _aggregate_action_failures(episodes: List[Episode]) -> List[dict]:
    """개인 기록 턴을 포함해 ep.failed_actions를 (action_id, tool, domain, error_code, stage)별로 집계한다."""
    grouped: Dict[tuple, dict] = {}
    for ep in episodes:
        for fa in ep.failed_actions or []:
            if not isinstance(fa, dict):
                continue
            action_id = str(fa.get("action_id") or "")
            tool = str(fa.get("tool") or "")
            domain = str(fa.get("domain") or "")
            error_code = str(fa.get("error_code") or "UNKNOWN")
            stage = str(fa.get("stage") or "unknown")
            key = (action_id, tool, domain, error_code, stage)
            item = grouped.get(key)
            if item is None:
                item = {
                    "action_id": action_id,
                    "tool": tool,
                    "domain": domain,
                    "error_code": error_code,
                    "stage": stage,
                    "count": 0,
                    "tasks": set(),
                    "last_ts": 0.0,
                }
                grouped[key] = item
            item["count"] += 1
            if ep.task_id:
                item["tasks"].add(ep.task_id)
            if ep.ts > item["last_ts"]:
                item["last_ts"] = ep.ts

    rows = []
    for item in grouped.values():
        rows.append({
            "action_id": item["action_id"],
            "tool": item["tool"],
            "domain": item["domain"],
            "error_code": item["error_code"],
            "stage": item["stage"],
            "count": item["count"],
            "unique_tasks": len(item["tasks"]),
            "last_seen": datetime.fromtimestamp(item["last_ts"]).strftime("%Y-%m-%d %H:%M") if item["last_ts"] else "",
        })
    rows.sort(key=lambda r: (-r["count"], -r["unique_tasks"], r["action_id"], r["error_code"]))
    return rows


def _row(ep: Episode, verdict: dict) -> dict:
    return {
        "episode_id": ep.episode_id, "task_id": ep.task_id, "turn": ep.turn,
        "date": datetime.fromtimestamp(ep.ts).strftime("%Y-%m-%d %H:%M"),
        "question": ep.question, "tools": ep.tools, "refs": ep.refs,
        "verdict": verdict.get("verdict"), "cause": verdict.get("cause"),
        "unsupported": verdict.get("unsupported"), "reason": verdict.get("reason"),
        "answer_head": ep.answer[:300],
    }


async def run(hours: float, sample: int, judge: bool, out_dir: Path, seed: int) -> Path:
    since = time.time() - hours * 3600
    episodes = [e for e in await episode_store.episodes(since) if e.source == "prod"]
    signals = [s for s in await episode_store.signals(since) if s.source == "prod"]

    by_turn: Dict[tuple, List[str]] = defaultdict(list)
    for s in signals:
        by_turn[(s.task_id, s.turn)].append(s.kind)
    judged = {(s.task_id, s.turn) for s in signals if s.kind in ("judge_pass", "judge_fail")}

    judgeable = [e for e in episodes if not e.personal and e.answer and (e.task_id, e.turn) not in judged]
    flagged = [e for e in judgeable if any(k in NEGATIVE_SIGNALS for k in by_turn[(e.task_id, e.turn)])]
    rest = [e for e in judgeable if e not in flagged]
    random.Random(seed).shuffle(rest)
    targets = flagged + rest[: max(0, sample)]

    verdicts: List[tuple] = []
    if judge:
        for ep in targets:
            try:
                v = await judge_answer(ep.question, ep.evidence, ep.answer)
            except Exception as e:
                print(f"[improve] judge failed {ep.episode_id}: {e}")
                continue
            if not v:
                continue
            verdicts.append((ep, v))
            if v["verdict"] in ("PASS", "FAIL"):
                kind = "judge_pass" if v["verdict"] == "PASS" else "judge_fail"
                await submit_signal(kind, ep.task_id, ep.turn, "prod", note=v.get("reason", ""), route_id=ep.route_id or "")

    day = datetime.now().strftime("%Y-%m-%d")
    out = out_dir / day
    out.mkdir(parents=True, exist_ok=True)
    gaps, misses, issues, cands = [], [], [], []
    for ep, v in verdicts:
        if v["verdict"] != "FAIL":
            continue
        row = _row(ep, v)
        if v["cause"] == "answer":
            issues.append(row)
        elif "search_knowledge" in ep.tools:
            gaps.append(row)
        else:
            misses.append(row)
        cands.append({"question": ep.question, "why": v.get("reason"), "cause": v["cause"], "source_episode": ep.episode_id})
    action_failures = _aggregate_action_failures(episodes)
    for name, rows in (
        ("knowledge_gaps", gaps),
        ("route_misses", misses),
        ("answer_issues", issues),
        ("action_failures", action_failures),
        ("eval_candidates", cands),
    ):
        with (out / f"{name}.jsonl").open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    # ---------------------------------------------------------------- 보고서
    kinds = Counter(s.kind for s in signals)
    up, down = kinds["feedback_up"], kinds["feedback_down"]
    lat = sorted(e.latency_ms for e in episodes if e.latency_ms)
    p = lambda q: f"{lat[min(len(lat) - 1, int(q * len(lat)))] / 1000:.1f}s" if lat else "-"
    routes = await route_memory.list_all()
    confirmed = [r for r in routes if r.status == "confirmed"]
    vc = Counter(v["verdict"] for _, v in verdicts)
    tool_fail = Counter(t for ep, v in verdicts if v["verdict"] == "FAIL" for t in ep.tools)
    lines = [
        f"# 개선 배치 보고 {day} (최근 {hours:g}시간)",
        "",
        "## 사용량과 신호",
        f"- 운영 에피소드 {len(episodes)}개 (개인 기록 조회 {sum(e.personal for e in episodes)}, 연동 막힘 {sum(e.auth_blocked for e in episodes)})",
        f"- 👍/👎: {up}/{down}" + (f" (👍 비율 {100 * up / (up + down):.0f}%)" if up + down else ""),
        f"- 정정 {kinds['correction']}, 재질문 {kinds['rephrase']}, 반복 방지 {kinds['loop_guard']}",
        f"- 응답 시간 p50 {p(0.5)}, p90 {p(0.9)}",
        "",
        "## 근거 대조 판정",
        f"- 판정 {len(verdicts)}개 (부정 신호 붙은 것 {len(flagged)}, 표본 {len(targets) - len(flagged)})",
        f"- PASS {_pct(vc['PASS'], len(verdicts))}, FAIL {_pct(vc['FAIL'], len(verdicts))}, UNSURE {vc['UNSURE']}",
        f"- FAIL 원인: 지식 공백 {len(gaps)}, 경로 못 찾음 {len(misses)}, 답 작성 {len(issues)}",
        f"- FAIL이 많이 나온 도구: {', '.join(f'{t} {n}' for t, n in tool_fail.most_common(5)) or '없음'}",
        "",
        "## 경로 기억",
        f"- 전체 {len(routes)}개, 확정 {len(confirmed)}개, 후보 {len(routes) - len(confirmed)}개",
    ]
    for r in sorted(confirmed, key=lambda x: -x.success_count)[:10]:
        lines.append(f"  - \"{r.intent_text}\" → {', '.join(r.refs[:3])} (긍정 {r.success_count}, 실패 {r.fail_count}, 대화 {len(r.conversations)})")
    lines += ["", "## 단말기 액션·파싱 실패 (개인 기록 턴 포함, 개인정보 제외)"]
    if action_failures:
        for r in action_failures[:15]:
            label = r["action_id"] or r["tool"] or "(unknown)"
            lines.append(
                f"- {label} | {r['error_code']} ({r['stage']}) — {r['count']}건 / 대화 {r['unique_tasks']}개 (최근 {r['last_seen']})"
            )
    else:
        lines.append("- 없음")
    for title, rows in (("지식 공백 (AI 서버 자료 보강 후보)", gaps), ("경로 못 찾음", misses), ("답 작성 문제 (스킬·프롬프트 수정 후보)", issues)):
        lines += ["", f"## {title}"]
        lines += [f"- {r['question']} — {r['reason']}" for r in rows[:15]] or ["- 없음"]
    lines += ["", "다음 할 일: eval_candidates.jsonl에서 시나리오로 넣을 질문을 고르고, 수정안은 평가 통과 후 PR로 올린다."]
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--sample", type=int, default=30)
    ap.add_argument("--no-judge", action="store_true")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", default=str(ROOT / "data" / "improve"))
    a = ap.parse_args()
    out = asyncio.run(run(a.hours, a.sample, not a.no_judge, Path(a.out), a.seed))
    print(f"[improve] wrote {out}")


if __name__ == "__main__":
    main()
