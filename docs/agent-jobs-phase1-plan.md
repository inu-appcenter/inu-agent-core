# 계획: 에이전트 예약 작업 1단계 (공개 정보만)

## Context
- 학생이 "매일 오전 8시에 ~ 확인해서 있으면 알려줘"처럼 말하면, 에이전트가 그 일을 정해진 시각마다 서버에서 대신 하고 결과를 푸시로 알리게 한다.
- 인팁에는 이미 정적 루틴이 있다:
  - `AgentReminder`: 시각, 요일, `targetTool` + 파라미터, 제목·본문 템플릿, 경로
  - `AgentReminderScheduler`: 매분 실행하고 FCM으로 푸시한다
  - 다만 Java 서버에 미리 만들어 둔 도구(학식, 버스, 날씨, 공지 등)만 쓸 수 있다.
- 1단계는 이 위에 **"에이전트 레시피" 하나를 새 도구 종류로** 더한다.
  - 에이전트가 대화 중에 한 번 실제로 해 보고, 성공한 도구 호출을 레시피로 정돈해 저장한다.
  - 매일 그 레시피를 서버에서 실행해 조건이 맞을 때만, 이미 알린 것은 빼고 알린다.
- **1단계 범위**
  - 공개 정보 도구만 쓴다: 공지 검색, 지식 검색, 학식, 버스, 학사일정, 학교 페이지 읽기. 그래서 학생 토큰이 필요 없다.
  - 혼자 도는 실행은 변경 작업을 하지 않는다.
  - 포털과 개인 정보는 2·3단계로 미룬다.

## 구조
```
[대화] 학생 요청 → 에이전트가 지금 한 번 실행 → 성공 → 레시피 카드("매일 8시에 이렇게 확인할까요?") → 승인
        → 인팁 서버에 AgentReminder(targetTool="AGENT_RECIPE", toolParamsJson=레시피) 저장 (학생 토큰으로, 기존 /api/agent/reminders)
[매일]  인팁 AgentReminderScheduler(매분) → 기한 된 AGENT_RECIPE → 에이전트 서버 내부 API 호출(서버 간 비밀값)
        → 에이전트 서버가 레시피 실행·판정·중복 제거 → {notify, title, body, route} 반환 → 인팁이 FCM 발송
```
- **스케줄러와 푸시는 인팁 서버의 것을 그대로 쓴다.**
  - 일정, 요일, 회원 소유, 켜기·끄기, 앱 알림 화면이 이미 있다.
  - 에이전트 서버는 "실행 엔진"만 맡는다.
  - 그래서 에이전트 서버에 별도 스케줄러나 DB가 필요 없다.

## 1. 레시피 모양 (에이전트 서버 `app/agent/jobs/recipe.py`)
```json
{
  "version": 1,
  "goal": "장학 공지 중 새 글이 있으면 알려줘",
  "steps": [{"tool": "search_notices", "args": {"query": "장학", "board": "...", "since": "{{yesterday}}"}}],
  "condition": {"type": "new_items", "key": "url"},
  "summary": {"style": "list", "max_items": 3},
  "fallback": "agent"
}
```
- **steps**: 대화 중 성공한 도구 호출에서 만든다.
  - 날짜 인자는 `{{today}}`, `{{yesterday}}`, `{{this_week}}` 자리표시로 바꾼다.
  - 바꾸는 규칙은 `app/agent/route_memory.py`에서 공지 경로를 `notice:boards|keywords`로 일반화할 때 쓴 방식을 재사용한다.
- **condition**
  - `always`: 매번 알림
  - `new_items`: 키 기준으로 처음 보는 항목만 알림
  - `nonempty`: 결과가 있을 때만 알림
  - `llm_check`: 모델이 질문으로 판정
- **허용 도구 목록 `JOB_SAFE_TOOLS`**: 공개 조회 도구만 넣는다. 목록 밖 도구가 있는 레시피는 저장을 거부한다.

## 2. 에이전트 서버 (inu-agent-core)
- **레시피 만들기**
  - 대화에서 예약 의도("매일", "아침 8시에", "있으면 알려줘")를 감지하면, 먼저 그 일을 지금 실행한다.
  - 그 턴에 성공한 도구 호출(`episodes.extract_refs`가 이미 꺼내는 정보)로 레시피를 만든다.
  - 승인 카드를 띄운다. 카드에는 다음을 보여 준다: 일정, 확인할 것, 알림 조건, 지금 실행해 본 결과 미리보기.
  - 승인하면 기존 `AgentReminderTool` 경로(`app/tools/notification_tools.py`의 `/api/agent/reminders` POST)로 `targetTool="AGENT_RECIPE"`를 저장한다.
- **내부 실행 API** `POST /internal/agent/jobs/run`
  - 인증: `X-Internal-Secret`. 이미 있는 `INU_INTERNAL_S2S_SECRET`을 쓰고, 공개 라우터와 분리한다.
  - 입력: `{reminderId, memberId, recipe, runAt}`
  - 처리:
    1. steps를 정해진 대로 실행한다. 모델 없이 도구만 부른다.
    2. 조건을 판정한다.
    3. 요약을 만든다. 모델은 짧은 요약에만 쓴다.
  - 출력: `{notify: bool, title, body, route, status: ok|empty|failed|recompiled}`
  - 시간 제한은 60초다.
- **중복 제거 저장소**
  - Redis `inu_agent:job_seen:{reminderId}`에 `new_items` 키 해시를 둔다. 크기 한도는 500, 90일 뒤 만료.
  - Redis가 없으면 JSON 파일로 대신한다. `episodes.py`와 같은 방식이다.
- **레시피가 깨졌을 때**: 도구 오류나 결과 모양이 바뀐 경우.
  - 에이전트를 처음부터 한 번 실행한다. 혼자 도는 모드이므로 승인·되묻기를 끄고 `JOB_SAFE_TOOLS`만 쓴다.
  - 성공하면 새 레시피를 응답에 실어 인팁이 갱신하게 한다. 알림에는 "확인 방법을 바꿨어요"를 붙인다.
  - 연속 3번 실패하면 `status=failed`를 돌려준다. 인팁이 작업을 끄고 학생에게 알린다.
- **실행 기록**: 에피소드처럼 Redis Stream `inu_agent:job_runs`에 남긴다. 담는 것은 시각, 상태, 걸린 시간, 알림 여부다.
- **사용량 제한**
  - 학생당 작업은 최대 5개다.
  - 실행은 하루 최대 24회이고, 1시간 간격보다 짧게는 돌리지 않는다.

## 3. 인팁 서버 (inu-portal-server)
- `AgentReminderService`의 도구 목록에 `AGENT_RECIPE`를 더한다.
  - `sendReminder`에서 이 종류는 에이전트 서버 내부 API를 부른다.
  - `notify=false`면 보내지 않는다.
  - 레시피가 새로 오면 `toolParamsJson`을 갱신한다.
- `failed`가 오면 `enabled=false`로 바꾸고 "작업이 멈췄어요" 푸시를 보낸다.
- 에이전트 서버 주소와 비밀값은 설정으로 둔다.
- `AgentReminderScheduler`가 매분 돌고 실행은 최대 60초가 걸린다. 그래서 `AGENT_RECIPE`는 비동기 실행기에 넘겨 스케줄러를 막지 않게 한다.

## 4. 에이전트 웹 (inu-agent-web)
- 설정 창에 **작업** 탭을 둔다. 지금 만드는 연동 탭 옆이다.
  - 내 작업 목록: 제목, 일정, 마지막 실행 결과, 켜기·끄기, 삭제, "지금 실행해 보기".
  - 목록·켜기·삭제는 기존 `/api/agent/reminders` API를 학생 토큰으로 부른다.
- 승인 카드 UI는 기존 확인 카드 컴포넌트를 재사용한다.

## 5. 인팁 앱·웹 루틴 화면 (결정: 함께 보여 주기)
- 에이전트 작업(`AGENT_RECIPE`)도 기존 루틴 목록에 함께 나온다. 한곳에서 켜고 끌 수 있다.
- 표시: "에이전트 작업" 배지와 레시피의 `goal` 문장. 일정 표시는 기존 루틴과 같다.
- 앱에서 고칠 수 있는 것은 켜기·끄기, 시간·반복 변경, 삭제까지다.
  - 레시피 내용은 앱에서 고치지 않는다. "에이전트에서 수정" 버튼으로 에이전트 대화를 연다.
- 마지막 실행 결과(보냄 / 새 항목 없음 / 멈춤)를 한 줄로 보여 준다. 그래서 인팁 서버 목록 응답에 `lastStatus`가 필요하다.
- 작업할 것:
  - 먼저 인팁 앱(`intip-mobile-app`)·인팁 웹 루틴 화면이 모르는 `targetTool`을 받으면 어떻게 그리는지 확인한다.
  - 새 버전이 나오기 전의 앱이 `AGENT_RECIPE` 행 때문에 깨지거나 편집 화면에서 레시피를 덮어쓰지 않게 한다. 필요하면 서버가 오래된 앱 버전에는 `AGENT_RECIPE` 행을 빼고 응답한다.
- 확인 결과(12-13, inu-portal-web `MobileAgentReminderSetting.tsx`, `MobileRoutineDetailPage.tsx`):
  - 목록: 깨지지 않는다. 아이콘은 기본 반짝이(sparkles), 제목과 스위치는 정상이다.
  - 상세: 모르는 도구는 "캠퍼스 날씨" 동작 블록으로 바뀌어 보인다(`syncFormFromData`의 마지막 return).
  - 저장: 편집 화면에서 저장하면 `targetTool`이 `WEATHER`로, `toolParamsJson`이 `{iconType,iconBg,triggers,actions}`로 덮어써져 레시피가 사라진다.
  - 테스트 발송도 레시피를 무시하고 날씨로 보낸다.
  - 인팁 서버는 레지스트리에 없는 도구 이름을 등록할 때 거부한다. 그래서 `AGENT_RECIPE` 도구를 레지스트리에 추가해야 한다.
- 고칠 것: 상세 화면에서 `AGENT_RECIPE`는 읽기 전용 카드(목표, 일정, 마지막 결과, 켜기·끄기, 삭제, "에이전트에서 수정")로 따로 그린다. 서버의 `updateReminder`는 `AGENT_RECIPE` 행의 `targetTool`·`toolParamsJson` 변경을 무시한다. 이렇게 하면 웹뷰라 앱 스토어 업데이트 없이 반영되고, 옛 화면이 남아 있어도 레시피는 지켜진다.
- 에이전트 웹 "작업" 탭은 같은 데이터를 보여 준다. 저장소가 하나이므로 두 화면이 서로 어긋나지 않는다.

## 순서
1. 에이전트 서버: 레시피 모델, `JOB_SAFE_TOOLS`, 내부 실행 API, 중복 제거, 테스트.
2. 인팁 서버: `AGENT_RECIPE` 실행과 비동기 처리(dev).
3. 에이전트 서버: 대화에서 레시피 만들기와 승인 카드.
4. 에이전트 웹: 작업 탭.
5. 인팁 앱·웹: 루틴 목록에 에이전트 작업 표시.
6. dev에서 끝까지 확인한 뒤 운영 배포.

## 검증
- 단위 테스트:
  - 자리표시 바꾸기
  - `new_items` 중복 제거(같은 결과를 두 번 돌리면 두 번째는 `notify=false`)
  - 허용 목록 밖 도구 거부
  - 비밀값이 없거나 틀리면 401
  - 3번 실패하면 `failed`
  - 레시피가 깨지면 처음부터 다시 실행해 새 레시피 생성
- 로컬 끝까지 확인: "매일 오전 8시에 장학 공지 새 글 있으면 알려줘"
  1. 지금 실행 결과 확인
  2. 레시피 카드 확인
  3. 승인
  4. 내부 API를 손으로 두 번 호출해 첫 번째만 알림이 나가는지 확인
- dev: 인팁 dev 서버에 1분 뒤 시각으로 작업을 만들어 실제 푸시가 오는지 확인한다. 이 단계는 실기기가 필요해서 사용자에게 부탁한다.

## 2·3단계 (이번 범위 밖)
- 2단계: 인팁 서버가 작업 전용의 좁은 위임 권한(회원 ID + 허용 API, 취소 가능)을 발급해 개인 정보 작업을 연다.
- 3단계: 포털이 필요한 작업은 "확인할 시간이에요" 푸시를 보내고, 학생이 열면 기기에서 실행한다.
