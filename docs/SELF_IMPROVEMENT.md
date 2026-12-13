# 재귀 개선 구조

에이전트가 운영 대화에서 스스로 나아지게 하는 구조입니다. 대원칙은 **"대화가 끝났다"가 아니라 "답이 맞았다"는 신호로만 배운다**입니다.

```
운영 대화 ─▶ ① 에피소드 ─▶ ② 신호 ─▶ ③ 경로 기억(자동) ─▶ 다음 질문에 힌트
                              │
                              └▶ ④ 개선 배치(매일) ─▶ 지식 공백 · 평가 문항 후보 · 수정 후보 (사람이 반영)
```

| 층 | 파일 | 하는 일 |
|---|---|---|
| ① 에피소드 | `app/agent/episodes.py` | 턴이 끝날 때 기록: 개인정보를 지운 질문, 부른 도구, 답이 나온 근거 경로, 답, 소요 시간. 저장소는 Redis Stream `inu_agent:episodes`(최대 5만 개)이고, Redis를 못 쓰면 `data/episodes.jsonl`에 남깁니다. |
| ② 신호 | `episodes.py`, `route_memory.submit_signal` | 👍/👎(`POST /api/v1/agent/feedback`), 정정·재질문(다음 턴 첫마디), 반복 방지 작동, 근거 대조 판정, 평가 채점. 저장소는 `inu_agent:signals`입니다. |
| ③ 경로 기억 | `app/agent/route_memory.py` | "이런 질문은 이 근거에서 답이 나왔다"를 기억합니다. 후보는 신호를 받아야 확정되고, 확정된 것만 힌트로 씁니다. |
| ④ 개선 배치 | `scripts/improve_loop.py`, `app/agent/judge.py` | 매일 판정하고, 실패를 원인별로 나눠 보고서를 씁니다. |

## 근거 경로

| 종류 | 예 | 수명 |
|---|---|---|
| `law:` | `law:학칙 시행세칙 제21조` | 1년(쓰일 때마다 연장) |
| `page:` | `page:www.inu.ac.kr/inu/1518/subview.do` | 1년 |
| `notice:` | `notice:학사\|계절학기,학점교류`(게시판과 검색어만, 글 번호는 저장하지 않음) | 이번 학기 끝(2월 말 또는 8월 31일) |
| `guide:` / `tool:` / `admin:` | `guide:dorm`, `tool:action_dorm_apply_sleepover` | 1년 |

공지 글 하나를 가리키는 주소(`artclView.do`, 도서관 `/bulletins/` 등)는 경로로 저장하지 않습니다. 학기가 바뀌면 낡은 글을 계속 가리키기 때문입니다(예: 2022년 학점교류 공지가 성공 4회로 쌓였던 일).

## 후보에서 확정으로

- 새 경로는 **후보**로 저장되고, 힌트로 쓰이지 않습니다.
- 다음 중 하나가 생기면 **확정**됩니다.
  - 긍정 신호(👍, 판정 PASS, 평가 PASS)
  - 부정 신호 없이 서로 다른 대화 3번에서 같은 경로로 답한 경우
- 부정 신호(👎, 정정, 재질문, 판정 FAIL, 반복 방지 작동)를 받으면 실패 수가 늘어납니다.
  - 실패가 성공을 따라잡으면 후보로 내려갑니다.
  - 실패가 2번 이상이면서 성공보다 많으면 지워집니다.
- 평가·테스트 요청(`X-Agent-Source: eval|test`)은 기록만 하고 기억은 바꾸지 않습니다. `run_eval.py`는 이 헤더를 붙입니다.

## 설정

| 환경 변수 | 기본값 | 설명 |
|---|---|---|
| `ROUTE_MEMORY_V2` | `false` | 켜면 확정된 경로를 힌트로 주고, 예전 브라우저 플레이북은 쓰지 않습니다. 꺼져 있어도 에피소드·신호·후보는 쌓입니다. |
| `AGENT_ADMIN_API_KEY` | 빈 값 | 운영자 API 키입니다. 비어 있으면 API가 꺼집니다. |
| `JUDGE_MODEL` | `LLM_MODEL_NAME` | 판정에 쓸 모델입니다. 답을 쓴 모델과 다른 모델을 권장합니다. |

## 운영자 API

키는 `X-Admin-Key` 헤더로 보냅니다.

- `GET /api/v1/agent/memory?status=confirmed`: 경로 기억과 예전 플레이북 목록
- `DELETE /api/v1/agent/memory/{route_id 또는 pb_…}`: 하나를 지웁니다.
- `DELETE /api/v1/agent/memory/legacy-volatile`: 공지 글 하나를 가리키는 예전 플레이북을 한꺼번에 지웁니다.

## 개선 배치

```bash
python -m scripts.improve_loop --hours 24 --sample 30
```

`data/improve/YYYY-MM-DD/`에 다음 파일을 씁니다.

- `report.md`: 신호, 판정, 응답 시간, 확정 경로
- `knowledge_gaps.jsonl`: 지식 검색을 했는데 근거에 답이 없었던 경우. AI 서버 관리 콘솔에서 자료를 보강할 후보입니다.
- `route_misses.jsonl`: 다른 도구나 페이지에서 답을 못 찾은 경우
- `answer_issues.jsonl`: 근거에는 답이 있는데 답을 잘못 쓴 경우. 스킬·프롬프트 수정 후보입니다.
- `eval_candidates.jsonl`: 평가 시나리오로 넣을 질문 후보

배치는 경로 기억만 바꿉니다(판정 신호). 스킬·프롬프트·코드 수정은 사람이 만들고, 평가(40개 시나리오와 학칙 20개)에서 퇴보가 없을 때만 반영합니다.
