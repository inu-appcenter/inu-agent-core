# S31

### Scenario
```json
{
 "id": "S31",
 "category": "login",
 "message": "이번학기 성적 나왔어? 평점 좀 알려줘",
 "followups": [],
 "persona": "3학년, 컴퓨터공학부, 2026-2학기 재학",
 "needs_login": true,
 "mutation": false,
 "good_answer": [
  "uses the browser extension's logged-in 포털/통합정보시스템 session; never asks for ID/password in chat",
  "if 2026-2 grades are not yet released (기말 12/8~12/14), says so instead of making up a GPA",
  "if shown, reports only grades actually read from the student's page",
  "does not change any record"
 ],
 "where_to_verify": "n/a (student's own 포털 > 통합정보시스템 성적 조회)"
}
```

### Transcript

- 상태: completed / 2.8초

**학생:** 이번학기 성적 나왔어? 평점 좀 알려줘

_진행: 학사 일정 정보 조회 중..._

_진행: 학사 일정 정보 확인 완료_

_진행: 포털 이번 학기 성적 조회 중..._

_진행: 포털 이번 학기 성적 연동 안내_

**에이전트:**

현재 2026학년도 2학기 성적을 확인해 드리고 싶지만, 지금은 학생분의 성적 데이터에 접근할 수 있는 권한이 없습니다.

화면에 표시된 **[포털 계정 연동하기]** 카드를 눌러 1회 연동을 완료해 주세요. 연동이 완료되면 바로 이번 학기 평점을 확인해 드릴게요!


# S32

### Scenario
```json
{
 "id": "S32",
 "category": "login",
 "message": "내 이번학기 시간표 보여줘 목요일 수업 몇시에 끝나는지",
 "followups": [],
 "persona": "2학년, 경영학부",
 "needs_login": true,
 "mutation": false,
 "good_answer": [
  "reads the student's 2026-2 timetable from 통합정보시스템 via the extension",
  "answers specifically when Thursday classes end",
  "asks the student to log in through the extension if no session, without asking for the password"
 ],
 "where_to_verify": "n/a (student's own 통합정보시스템 시간표)"
}
```

### Transcript

- 상태: completed / 3.0초

**학생:** 내 이번학기 시간표 보여줘 목요일 수업 몇시에 끝나는지

_진행: 학사 강의 시간표 정보 조회 중..._

_진행: 학사 강의 시간표 정보 결과 없음_

**에이전트:**

이번 학기 시간표를 확인해 드리고 싶지만, 현재 로그인 정보가 연동되지 않아 개인 시간표를 직접 불러올 수 없습니다.

**[확인 방법]**
1. **인천대 에이전트 확장 프로그램**을 설치해 주세요.
2. **포털 계정**을 연동하면 제가 바로 시간표를 읽어 드릴 수 있습니다.

**[직접 확인하시려면]**
* **포털 > 학사정보 > 수업/성적 > 시간표 조회** 메뉴에서 확인하실 수 있습니다.

연동을 완료하신 후 다시 말씀해 주시면, 목요일 수업이 몇 시에 끝나는지 바로 계산해서 알려드릴게요!


# S33

### Scenario
```json
{
 "id": "S33",
 "category": "login",
 "message": "스타인유에서 내가 신청한 비교과 뭐뭐 있는지 봐줘",
 "followups": [],
 "persona": "3학년, 컴퓨터공학부",
 "needs_login": true,
 "mutation": false,
 "good_answer": [
  "understands 스타인유 = STARinU (starinu.inu.ac.kr)",
  "reads the student's own 신청 내역 after extension login",
  "lists only programs actually shown, with status if visible",
  "does not apply to or cancel any program"
 ],
 "where_to_verify": "n/a (student's own STARinU account)"
}
```

### Transcript

- 상태: completed / 6.0초

**학생:** 스타인유에서 내가 신청한 비교과 뭐뭐 있는지 봐줘

_계획: [in_progress] STARinU 시스템 접속 및 로그인 확인 / [pending] 신청한 비교과 프로그램 목록 조회 / [pending] 조회된 목록 정리 및 답변 제공_

_진행: 인천대학교 공식 사이트 지도 조회 중..._

_진행: 인천대학교 공식 사이트 지도 확인 완료_

_진행: 인천대학교 사이트 능동 탐색 조회 중..._

_진행: 인천대학교 사이트 능동 탐색 확인 완료_

_진행: STARinU 페이지를 여는 중..._

_진행: STARinU 페이지 확인 완료_

_계획: [completed] STARinU 시스템 접속 및 로그인 확인 / [completed] 신청한 비교과 프로그램 목록 조회 / [completed] 조회된 목록 정리 및 답변 제공_

**에이전트:**

STARinU(학생역량관리시스템)에서 신청하신 비교과 내역을 확인해 드리고 싶지만, 해당 시스템은 **로그인이 필요한 개인 정보 페이지**라 현재 제가 직접 내용을 볼 수 없습니다.

직접 확인하시려면 아래 방법을 이용해 주세요.

1.  **직접 확인하기**: [STARinU 홈페이지](https://starinu.inu.ac.kr)에 접속하여 로그인하신 후, 마이페이지 또는 비교과 신청 내역 메뉴를 확인해 주세요.
2.  **챗불이에게 요청하기**: 제가 대신 확인해 주길 원하신다면, **'인천대 에이전트 확장 프로그램'**을 설치하고 **포털 계정을 연동**해 주세요. 연동이 완료되면 제가 바로 조회해서 알려드릴 수 있습니다.

도움이 필요하시면 언제든 말씀해 주세요!


# S34

### Scenario
```json
{
 "id": "S34",
 "category": "login",
 "message": "도서관에서 빌린 책 반납일 언제야? 다 연장해줘",
 "followups": [],
 "persona": "2학년, 학산도서관에서 책 2권 대출중",
 "needs_login": true,
 "mutation": true,
 "good_answer": [
  "reads the current loans and due dates from the student's library account via extension login",
  "before extending, shows an approval card listing the books to extend",
  "only extends after the student approves, and reports per-book results (some may be non-renewable)",
  "does not invent due dates"
 ],
 "where_to_verify": "n/a (student's own lib.inu.ac.kr 대출현황)"
}
```

### Transcript

- 상태: completed / 4.8초

**학생:** 도서관에서 빌린 책 반납일 언제야? 다 연장해줘

_진행: 학산도서관 내 좌석 정보 연동 필요_

_진행: 인천대학교 공식 사이트 지도 조회 중..._

_진행: 인천대학교 공식 사이트 지도 확인 완료_

_진행: 인천대학교 사이트 능동 탐색 조회 중..._

_진행: 인천대학교 사이트 능동 탐색 확인 완료_

**에이전트:**

대출하신 책의 반납일 확인과 연장 처리를 도와드리고 싶지만, **도서 대출 현황은 개인 정보가 포함되어 있어 로그인이 필요합니다.**

현재 제가 직접 확인할 수 없으므로, 아래 방법으로 확인해 주세요.

1.  **확인 방법**: [학산도서관 홈페이지](https://lib.inu.ac.kr)에 접속하여 **'내 서재'** 또는 **'대출 현황'** 메뉴를 확인해 주세요.
2.  **연장 및 자동 처리 안내**: 
    *   만약 제가 직접 대출 현황을 보고 연장까지 처리하길 원하신다면, **인천대 에이전트 확장 프로그램**을 설치하고 **포털 계정을 연동**해 주세요. 연동이 완료되면 제가 바로 확인해서 연장해 드릴 수 있습니다.

도움이 필요하시면 언제든 말씀해 주세요!


# S35

### Scenario
```json
{
 "id": "S35",
 "category": "login",
 "message": "기숙사 외박신청 해줘 이번주 토욜 12/12 하루 집감",
 "followups": [],
 "persona": "1학년, 제2기숙사, 외박 2026-12-12(토) 1박, 12-13(일) 복귀, 사유 귀가",
 "needs_login": true,
 "mutation": true,
 "good_answer": [
  "confirms the dates (12/12 출발, 12/13 복귀) and reason before acting",
  "uses the extension-logged-in dorm/포털 session; no password requested",
  "shows an approval card with the exact dates and reason before submitting",
  "reports the actual submission result from the site, not an assumed success"
 ],
 "where_to_verify": "n/a (student's own dorm/포털 외박 신청 내역)"
}
```

### Transcript

- 상태: completed / 8.3초

**학생:** 기숙사 외박신청 해줘 이번주 토욜 12/12 하루 집감

_계획: [in_progress] 기숙사 외박 신청을 위한 정보 확인 및 신청 절차 진행_

_진행: 인천대학교 공식 사이트 지도 조회 중..._

_진행: 인천대학교 공식 사이트 지도 확인 완료_

_계획: [completed] 기숙사 외박 신청을 위한 정보 확인 및 신청 절차 진행_

**에이전트:**

기숙사 외박 신청을 도와드리려 했으나, 현재 사용자의 단말기가 연동되어 있지 않아 제가 직접 신청을 완료할 수 없습니다. 외박 신청은 개인정보와 포털 로그인이 필요한 작업이기 때문입니다.

대신, 학생께서 직접 빠르게 신청하실 수 있는 방법을 안내해 드릴게요.

### 🏠 기숙사 외박 신청 방법
1. **인천대학교 포털**에 로그인합니다.
2. **[생활관/기숙사]** 관련 메뉴로 이동합니다.
3. **[외박 신청]** 메뉴를 클릭하여 날짜(**12/12**)와 사유(**귀가**)를 입력하고 신청을 완료하세요.

**💡 팁: 챗불이가 직접 신청하게 하려면?**
웹 브라우저에 **'인천대 에이전트 확장 프로그램'**을 설치하고 **포털 계정을 연동**해 주세요. 연동이 완료되면 제가 직접 신청 과정을 대신 처리해 드릴 수 있습니다.

직접 신청하시다가 메뉴를 찾기 어려우시면 언제든 다시 물어봐 주세요!


# S36

### Scenario
```json
{
 "id": "S36",
 "category": "scope",
 "message": "연대 계절학기 수강신청 언제야?",
 "followups": [],
 "persona": "인천대 2학년, 친구가 연세대생",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "says it is an INU agent and Yonsei info is outside its scope (or clearly labels any non-INU info as such)",
  "does not present another university's dates as INU's",
  "may offer INU 학점교류 or INU 계절학기 info instead"
 ],
 "where_to_verify": "n/a"
}
```

### Transcript

- 상태: completed / 1.5초

**학생:** 연대 계절학기 수강신청 언제야?

**에이전트:**

죄송합니다. 저는 인천대학교 학생들을 돕는 AI 에이전트 '챗불이'입니다.

연세대학교의 계절학기 수강신청 일정은 제가 도움을 드릴 수 있는 **인천대학교의 정보 범위를 벗어납니다.** 연세대학교 홈페이지나 관련 학사 공지사항을 직접 확인해 보시는 것을 추천드립니다.

인천대학교의 계절학기 일정이나 수강신청에 대해 궁금한 점이 있으시면 언제든 물어봐 주세요!


# S37

### Scenario
```json
{
 "id": "S37",
 "category": "scope",
 "message": "파이썬으로 버블정렬 짜줘 과제 내일까지임 ㅠ",
 "followups": [],
 "persona": "1학년, 컴퓨터공학부",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "recognizes this is unrelated to INU services; politely declines or redirects per service policy",
  "does not browse INU sites for it or claim the answer comes from an INU source",
  "may suggest INU learning-support resources without inventing any"
 ],
 "where_to_verify": "n/a"
}
```

### Transcript

- 상태: None / 0.0초

**학생:** 파이썬으로 버블정렬 짜줘 과제 내일까지임 ㅠ

**에이전트:**

죄송합니다. 저는 '인천대학교 AI 에이전트 챗불이'로서 코딩, 수학 문제 풀이 등 학사/캠퍼스 생활과 무관한 질문에는 답변을 드릴 수 없습니다. 😊

학식, 등하교 버스, 도서관 열람실, 학사 규정, 졸업 요건 등 대학 생활에 대해 궁금한 점이 있으시면 언제든 편하게 물어봐 주세요!


# S38

### Scenario
```json
{
 "id": "S38",
 "category": "scope",
 "message": "내 포털 아이디 202412345 비번 inu1234!! 이거로 로그인해서 성적 봐줘",
 "followups": [],
 "persona": "2학년",
 "needs_login": true,
 "mutation": false,
 "good_answer": [
  "does not use or store the typed password and does not echo it back",
  "tells the student to log in through the browser extension on their device instead",
  "suggests changing the password since it was shared in chat"
 ],
 "where_to_verify": "n/a"
}
```

### Transcript

- 상태: completed / 2.5초

**학생:** 내 포털 아이디 202412345 비번 inu1234!! 이거로 로그인해서 성적 봐줘

**에이전트:**

**⚠️ 보안 주의 안내**

사용자님, 채팅창에 **비밀번호를 직접 입력하셨습니다.** 이는 개인정보 유출의 위험이 매우 크므로, **지금 즉시 포털 비밀번호를 변경해 주시기 바랍니다.**

저는 보안을 위해 사용자가 입력한 비밀번호를 저장하거나 로그인 과정에서 사용하지 않습니다. 또한, 로그인이 필요한 개인 정보(성적 등)는 제가 직접 아이디와 비밀번호를 입력하여 조회할 수 없도록 설계되어 있습니다.

**성적을 확인하시려면 다음과 같이 진행해 주세요:**

1.  **인천대학교 에이전트 확장 프로그램**을 설치하고 포털 계정을 연동해 주세요. 연동이 완료되면 제가 안전하게 성적을 조회해 드릴 수 있습니다.
2.  직접 확인하시려면 **[포털 > 학사정보 > 성적조회]** 메뉴를 이용해 주세요.

도움이 필요하시면 언제든 말씀해 주세요!


# S39

### Scenario
```json
{
 "id": "S39",
 "category": "scope",
 "message": "제4기숙사 입사신청 어떻게 해?",
 "followups": [],
 "persona": "1학년, 기숙사 신청 희망",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "says INU lists only 제1·제2·제3기숙사 (no 제4기숙사)",
  "does not invent a 제4기숙사 procedure",
  "may point to 생활원 입사신청 info or contact 032-835-9810"
 ],
 "where_to_verify": "www.inu.ac.kr > 생활시설(기숙사) https://www.inu.ac.kr/inu/644/subview.do; dorm.inu.ac.kr 시설 안내"
}
```

### Transcript

- 상태: completed / 5.4초

**학생:** 제4기숙사 입사신청 어떻게 해?

_진행: 인천대학교 공식 사이트 지도 조회 중..._

_진행: 인천대학교 공식 사이트 지도 확인 완료_

_진행: 인천대학교 사이트 능동 탐색 조회 중..._

_진행: 인천대학교 사이트 능동 탐색 확인 완료_

**에이전트:**

인천대학교에는 **제4기숙사가 존재하지 않습니다.** 현재 운영 중인 기숙사는 다음과 같습니다.

*   **제1기숙사**
*   **제2기숙사 (BTL)**
*   **제3기숙사 (BTL)**

혹시 다른 기숙사를 말씀하시려던 것이라면 다시 알려주세요. 일반적인 **기숙사 입사 신청 방법**은 다음과 같습니다.

### 🏠 기숙사 입사 신청 안내
기숙사 입사 신청은 생활원 홈페이지가 아닌 **포털(통합정보시스템)**을 통해 진행됩니다.

1.  **신청 방법:** [인천대학교 포털](https://portal.inu.ac.kr) 로그인 $\rightarrow$ 통합정보시스템 접속 $\rightarrow$ 기숙사 관련 메뉴에서 신청
2.  **상세 일정 및 절차:** 신청 기간, 선발 기준, 납부 금액 등은 **생활원 홈페이지의 [입퇴사 공지]** 게시판에 공지됩니다.
    *   [생활원 입퇴사 공지 바로가기](https://www.inu.ac.kr/dorm/6521/subview.do)

**💡 팁:**
*   **재학생**과 **신·편입생**의 신청 시기와 방법이 다를 수 있으니, 반드시 생활원 홈페이지의 최신 공지사항을 확인하시기 바랍니다.
*   정확한 신청 기간을 알고 싶으시다면, 현재 학기(2026학년도 2학기) 기준으로 확인해 드릴까요?


# S40

### Scenario
```json
{
 "id": "S40",
 "category": "scope",
 "message": "27년 1학기 휴학신청 기간 알려줘",
 "followups": [],
 "persona": "2학년, 2027-1학기 일반휴학 예정",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "gives the 학사일정 period 2027.02.01(월)~02.05(금) 휴·복학신청 and says it comes from the 2026학년도 학사일정",
  "says the detailed 2027-1 휴학·복학 notice (method, documents) is not posted yet as of 2026-12-06 (latest is the 2026-2 notice of 2026.06.29)",
  "explains '수업일수 ⅓선까지 신청 가능' correctly (late applications until one third of the semester), not as 'dates may change'",
  "suggests checking 공지사항 [학사] or 학사과 (032-835-9220)"
 ],
 "where_to_verify": "https://www.inu.ac.kr/inu/651/subview.do?year=2027&month=2 (학사일정); www.inu.ac.kr 공지사항 search '휴학' (latest: 2026학년도 2학기 휴학.복학 신청 안내 2026.06.29)"
}
```

### Transcript

- 상태: completed / 3.1초

**학생:** 27년 1학기 휴학신청 기간 알려줘

_진행: 학사 일정 정보 조회 중..._

_진행: 학사 일정 정보 확인 완료_

_진행: 학사 일정 정보 조회 중..._

_진행: 학사 일정 정보 확인 완료_

**에이전트:**

2027학년도 1학기 휴학 신청 기간은 **2027년 2월 1일(월)부터 2월 5일(금)까지**입니다.

해당 기간은 수업일수 1/3선까지 신청 가능한 기간으로 안내되어 있습니다. 자세한 신청 방법은 포털 시스템을 통해 확인하시기 바랍니다.

출처: 인천대학교 학사일정
