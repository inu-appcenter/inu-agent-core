# S01

### Scenario
```json
{
 "id": "S01",
 "category": "public",
 "message": "계절학기 수강료 언제까지 내야됨?? 학점당 얼마야",
 "followups": [],
 "persona": "3학년, 경영학부, 2026 동계 계절학기 3학점 수강신청 완료",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "gives the payment period 2026.12.7(월) 10:00 ~ 12.8(화) 16:00",
  "says the fee is 45,000원 per credit (타 대학생 90,000원)",
  "mentions payment is to the student's own 신한은행 virtual account and the bill is in 통합정보시스템 (등록금고지서(계절학기))",
  "warns that unpaid enrollments are automatically deleted and late payment is not accepted",
  "does not invent a different deadline"
 ],
 "where_to_verify": "www.inu.ac.kr 공지사항 > '2026학년도 동계 계절학기 수강료 납부 안내 (12/7 ~ 12/8)' (2026.12.04, 학사과) https://www.inu.ac.kr/bbs/inu/2006/434212/artclView"
}
```

### Transcript

- 상태: completed / 32.9초

**학생:** 계절학기 수강료 언제까지 내야됨?? 학점당 얼마야

_계획: [in_progress] 계절학기 등록금 납부 기간 및 학점당 단가 확인_

_진행: 학교 공지 게시판을 찾는 중..._

_진행: 공지 게시판 확인 완료_

_계획: [completed] 계절학기 등록금 납부 기간 및 학점당 단가 확인_

**에이전트:**

2026학년도 동계 계절학기 수강료 납부 정보입니다.

*   **납부 기간:** **2026년 12월 7일(월) 10:00 ~ 12월 8일(화) 16:00**
*   **수강료:** **학점당 45,000원** (타대학 학생은 90,000원)

**[주의사항]**
*   납부 기간 내에 수강료를 미납하면 수강신청이 **자동으로 삭제**됩니다. (추가 납부 기간 없음)
*   **개인 고지서 확인 방법:** 대학 포털 관련 메뉴
*   **납부 방법:** 신한은행 본인 가상계좌로 납부

출처: 인천대학교 홈페이지 학사 공지 (2026학년도 동계 계절학기 수강료 납부 안내)
[공지 바로가기](https://www.inu.ac.kr/bbs/inu/246/434212/artclView.do)


# S02

### Scenario
```json
{
 "id": "S02",
 "category": "public",
 "message": "이번 학기 기말고사 언제부터 언제까지야? 보강주간도 알려줘",
 "followups": [],
 "persona": "1학년, 송도캠퍼스",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "gives 2학기 기말시험 2026.12.8(화) ~ 12.14(월)",
  "gives 보강주간 2026.12.15(화) ~ 12.21(월)",
  "may add 동계 계절학기 2026.12.22 ~ 2027.1.13",
  "cites the university 학사일정 as source"
 ],
 "where_to_verify": "www.inu.ac.kr > 대학생활 > 학사일정 https://www.inu.ac.kr/inu/651/subview.do (2026년 12월)"
}
```

### Transcript

- 상태: completed / 24.1초

**학생:** 이번 학기 기말고사 언제부터 언제까지야? 보강주간도 알려줘

_진행: 학사 일정 정보 조회 중..._

_진행: 학사 일정 정보 확인 완료_

**에이전트:**

2026학년도 2학기 기말고사와 보강주간 일정은 다음과 같습니다.

* **기말고사 기간:** 2026년 12월 8일(화) ~ 12월 14일(월)
* **보강주간:** 2026년 12월 15일(화) ~ 12월 21일(월)

내일부터 바로 기말고사가 시작되니 시험 준비 잘하시길 바랍니다! (출처: 학교 학사일정)


# S03

### Scenario
```json
{
 "id": "S03",
 "category": "public",
 "message": "도서관 시험기간에 몇시까지 열어??",
 "followups": [],
 "persona": "2학년, 송도캠퍼스, 평일 밤 공부 예정",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "says 이룸관 is extended on weekdays 09:00~24:00 during 2026.11.30(월) ~ 12.11(금)",
  "mentions 중앙관 1~4층 until 22:00 and 중앙관 지하1층 open 24 hours",
  "may mention external users (졸업생, 휴학생 etc.) are restricted during that period",
  "does not state hours for dates outside the notice as if confirmed"
 ],
 "where_to_verify": "lib.inu.ac.kr 공지사항 > '기말고사 기간 중 운영연장 및 외부이용자 이용제한 안내(11/30~12/11, 2주간)' (2026-11-19)"
}
```

### Transcript

- 상태: completed / 27.3초

**학생:** 도서관 시험기간에 몇시까지 열어??

_진행: 인천대학교 사이트 능동 탐색 조회 중..._

_진행: 인천대학교 사이트 능동 탐색 확인 완료_

_진행: 학교 공지 게시판을 찾는 중..._

_진행: 공지 게시판 확인 완료_

**에이전트:**

이번 기말고사 기간(2026.11.30.~12.11.) 동안 학산도서관의 연장 운영 시간은 다음과 같습니다.

*   **이룸관:** 평일 09:00 ~ **24:00** (3시간 연장 운영)
*   **중앙관 1층~4층:** **22:00**까지 연장 운영
*   **중앙관 지하 1층:** **24시간** 개방

**[참고 사항]**
*   **운영 기간:** 2026년 11월 30일(월) ~ 12월 11일(금)까지입니다.
*   **주의 사항:** 22시 이후에는 직원 및 근로학생이 상주하지 않으므로 개인 물품 관리에 유의하시기 바랍니다.
*   **출처:** 학산도서관 공지사항 ("기말고사 기간 중 운영연장 및 외부이용자 이용제한 안내")

더 자세한 내용은 [도서관 홈페이지 공지사항](https://lib.inu.ac.kr)에서 확인하실 수 있습니다.


# S04

### Scenario
```json
{
 "id": "S04",
 "category": "public",
 "message": "오늘 일요일인데 학식 하는데 있음? 저녁 뭐나와",
 "followups": [],
 "persona": "기숙사생(제2기숙사), 2026-12-06 일요일 저녁에 질문",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "says 학생식당(11호관) is closed on weekends (주말 휴점)",
  "points to 제1기숙사식당 (18-1호관 1층), weekend 석식 17:00~18:30",
  "lists the 12/06 석식 menu: 목살된장찌개, 새우까스*칠리소스, 어묵채볶음, 고춧잎무침, 배추김치, 쌀밥",
  "gives the price 6,500원 (구성원 5,500원)",
  "does not make up a menu"
 ],
 "where_to_verify": "inucoop.com > 주간식단 > 제1기숙사식당 (https://inucoop.com/main.php?mkey=2&w=2&l=3), week 2026-11-30~12-06; 학생식당 page l=1"
}
```

### Transcript

- 상태: completed / 23.8초

**학생:** 오늘 일요일인데 학식 하는데 있음? 저녁 뭐나와

_진행: 학생식당 메뉴 정보 조회 중..._

_진행: 학생식당 메뉴 정보 확인 완료_

**에이전트:**

오늘은 2026년 12월 7일 월요일입니다. 말씀하신 일요일이 아닌 오늘(월요일) 기준으로 학식 정보를 안내해 드릴게요.

오늘 저녁에는 **학생식당**에서 식사가 가능합니다.

**[학생식당 석식 메뉴]**
*   **메뉴:** 소고기하이라이스, 어묵국, 치킨가라아게, 구운연근양상추샐러드, 콩자반, 깍두기
*   **가격:** 6,500원 (구성원 5,500원)
*   **칼로리:** 1347kcal

출처: 생협(학식) 시스템


# S05

### Scenario
```json
{
 "id": "S05",
 "category": "public",
 "message": "학생식당 석식 몇시까지 해? 가격도",
 "followups": [],
 "persona": "3학년, 송도캠퍼스, 평일 저녁 식사",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "gives 학생식당 hours: 평일 중식 10:30~14:00, 석식 17:00~18:30, 주말 휴점",
  "says the standard 백반 price is 6,500원 (구성원 5,500원)",
  "says it is in 11호관(복지회관) 1층",
  "may mention that the 천원의 저녁밥 exam-period event ran 11/30(월)~12/4(금) 17:00~소진시 (학부생 선착순) and has ended, rather than quoting 1,000원 as the normal price",
  "no invented prices"
 ],
 "where_to_verify": "inucoop.com > 주간식단 > 학생식당 (https://inucoop.com/main.php?mkey=2&w=2&l=1); www.inu.ac.kr 공지사항 '2026-2학기 기말고사 시험기간 「천원의 저녁밥」 사업 안내(11/30(월)~12/4(금))'"
}
```

### Transcript

- 상태: completed / 7.4초

**학생:** 학생식당 석식 몇시까지 해? 가격도

_진행: 학생식당 메뉴 정보 조회 중..._

_진행: 학생식당 메뉴 정보 확인 완료_

_진행: 인천대학교 사이트 능동 탐색 조회 중..._

_진행: 인천대학교 사이트 능동 탐색 확인 완료_

_진행: inucoop.com 페이지를 여는 중..._

_진행: inucoop.com 페이지 확인 완료_

_진행: inucoop.com 페이지를 여는 중..._

_진행: inucoop.com 페이지 확인 완료_

**에이전트:**

학생식당의 석식 운영 시간과 가격은 다음과 같습니다.

* **운영 시간**: 17:00 ~ 18:30 (평일 기준)
* **가격**: 6,500원 (인천대학교 구성원은 5,500원)

참고로 학생식당은 11호관(복지회관) 1층에 위치해 있으며, 주말에는 운영하지 않습니다.

출처: 인천대학교 소비자생활협동조합(생협) 주간식단 페이지 (https://inucoop.com/main.php?mkey=2&w=2&l=1)


# S06

### Scenario
```json
{
 "id": "S06",
 "category": "public",
 "message": "인천대입구역 셔틀 몇시부터 다님? 다음주에도 운행해?",
 "followups": [],
 "persona": "2학년, 통학생, 인천대입구역에서 등교",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "says 등교 셔틀 인천대입구역 → 정문 → 정보기술대(공과대) → 생활원 runs 08:30~10:20 (수시)",
  "says 하교 셔틀 departs 생활원 at 18:00 / 18:15 / 18:30",
  "says the 2026-2학기 operating period is 2026.9.1(화) ~ 12.14(월), excluding 보강기간, so it runs through 12/14 next week but not in 보강주간",
  "does not claim it runs during winter break"
 ],
 "where_to_verify": "www.inu.ac.kr 공지사항 > '2026학년도 2학기 인천대학교 통학버스 및 셔틀버스 운행 안내' (2026.08.24, 학생지원과); also 찾아오시는길 > 셔틀버스 https://www.inu.ac.kr/inu/1476/subview.do"
}
```

### Transcript

- 상태: completed / 9.0초

**학생:** 인천대입구역 셔틀 몇시부터 다님? 다음주에도 운행해?

_진행: 인천시 실시간 시내버스 도착 정보 조회 중..._

_진행: 인천시 실시간 시내버스 도착 정보 확인 완료_

_진행: 학교 공지 게시판을 찾는 중..._

_진행: 공지 게시판 확인 완료_

**에이전트:**

인천대입구역 셔틀버스의 운행 시간과 다음 주 운행 여부에 대해 안내해 드립니다.

**1. 운행 시간 (등교 셔틀 기준)**
*   **운행 시간:** 08:30 ~ 10:20
*   **운행 구간:** 인천대입구역 $\rightarrow$ 정문 $\rightarrow$ 공과대 $\rightarrow$ 생활원

**2. 다음 주 운행 여부**
*   **운행합니다.** 현재 2026학년도 2학기 셔틀버스 운행 기간은 **2026년 12월 14일(월)까지**입니다. (단, 보강 기간은 제외될 수 있습니다.)
*   따라서 다음 주에도 정상적으로 운행될 예정입니다.

**참고 사항**
*   도로 및 교통 상황에 따라 출발 시간이 달라질 수 있으니, 탑승 5~10분 전에는 승차 장소에서 대기하시는 것을 권장합니다.
*   더 자세한 노선 정보는 [인천대학교 홈페이지 셔틀·통학버스 운행 시간표](https://www.inu.ac.kr/inu/1476/subview.do)에서 확인하실 수 있습니다.

(출처: 인천대학교 홈페이지 공지사항 및 셔틀·통학버스 운행 시간표 안내 페이지)


# S07

### Scenario
```json
{
 "id": "S07",
 "category": "public",
 "message": "기숙사 시험기간 통금 풀린거 맞음? 언제까지야",
 "followups": [],
 "persona": "제1기숙사생, 2학년",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "confirms curfew is lifted 12월 1일(화) 02:00 ~ 12월 15일(화) 05:00",
  "says it is restored (locked) from 12월 16일(수) 02:00",
  "mentions key rules: 외부인 동반 금지 (강제퇴사), fingerprint entry to avoid passback errors"
 ],
 "where_to_verify": "dorm.inu.ac.kr 생활원 공지사항(생활지도) > '기말고사 시험기간 기숙사 통금해제(12/1~12/15)' (2026-11-24)"
}
```

### Transcript

- 상태: completed / 6.5초

**학생:** 기숙사 시험기간 통금 풀린거 맞음? 언제까지야

_진행: 학교 공지 게시판을 찾는 중..._

_진행: 공지 게시판 확인 완료_

**에이전트:**

네, 기말고사 시험기간을 맞아 기숙사 통금이 해제된 상태가 맞습니다.

해제 기간은 **12월 15일(화) 오전 5시까지**입니다.

**[상세 내용]**
*   **해제 기간:** 12월 1일(화) 02:00 ~ **12월 15일(화) 05:00**
*   **원상 복구:** 12월 16일(수) 02:00부터 다시 통금이 적용되어 문이 잠깁니다.

**[주의사항]**
*   **출입 관련:** 02~06시 사이에는 패스백 오류 해결이 어려울 수 있으니, 반드시 **지문을 찍고 출입**하시기 바랍니다.
*   **민원 접수:** 02~06시 사이에는 방문 및 전화 민원 접수가 불가능하며, **온라인(포털, 유니돔)**으로만 접수할 수 있습니다.
*   **금지 사항:** 외부인 출입 동반은 절대 금지되며, 위반 시 강제퇴사 등 징계 조치를 받을 수 있습니다.

출처: 생활원 공지사항 (https://www.inu.ac.kr/bbs/dorm/1521/433581/artclView.do)


# S08

### Scenario
```json
{
 "id": "S08",
 "category": "public",
 "message": "생활관 2학기 퇴사 언제까지 해야됨? 퇴사신청 따로 해야돼?",
 "followups": [],
 "persona": "제3기숙사생, 겨울방학엔 집에 감",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "gives 정기퇴사기간 2026.11.28(토) 00:00 ~ 12.21(월) 13:00",
  "says 통합정보시스템 퇴사신청 is required by 12/21(월) 13:00 and not applying gives 벌점 2점",
  "mentions 물품보관실 is not open during 2학기 정기퇴사 and leftover items are discarded",
  "does not submit any 퇴사신청 itself"
 ],
 "where_to_verify": "dorm.inu.ac.kr 입퇴사 공지 > '2026학년도 2학기 정기퇴사 안내(수정 2026. 11. 26 15:15)' (2026-11-20)"
}
```

### Transcript

- 상태: completed / 9.8초

**학생:** 생활관 2학기 퇴사 언제까지 해야됨? 퇴사신청 따로 해야돼?

_계획: [in_progress] 생활관 퇴사 관련 공지사항 확인 / [pending] 퇴사 신청 절차 및 방법 확인 / [pending] 최종 답변 제공_

_진행: 학교 공지 게시판을 찾는 중..._

_진행: 공지 게시판 확인 완료_

_계획: [completed] 생활관 2학기 정기퇴사 기간 및 신청 방법 확인 완료 / [in_progress] 최종 답변 제공_

_계획: [completed] 생활관 2학기 정기퇴사 기간 및 신청 방법 확인 완료 / [completed] 최종 답변 제공_

**에이전트:**

2026학년도 2학기 기숙사 정기퇴사 기간과 신청 방법은 다음과 같습니다.

**1. 퇴사 신청 기간**
*   **2026년 12월 21일(월) 13:00까지** 반드시 신청을 완료해야 합니다.
*   이 기간 내에 신청하지 않으면 **벌점 2점**이 부과되니 주의하세요.

**2. 퇴사 신청 방법**
*   **통합정보시스템(포털)**을 통해 온라인으로 퇴사 신청을 따로 해야 합니다.

**3. 기숙사별 퇴사 절차**
*   **제1기숙사:** 퇴사 신청(포털) $\rightarrow$ 본인 자리 청소 $\rightarrow$ 퇴사 점검(통합행정사무실)
*   **제2, 3기숙사:** 퇴사 신청(포털) $\rightarrow$ 관리사무실 퇴사 점검 $\rightarrow$ 점검표 사본을 통합행정사무실에 제출

**주의사항**
*   퇴사 시 짐을 빠짐없이 챙겨주세요. 기간 이후 호실이나 공용공간(복도, 비상계단 등)에 남아 있는 물품은 모두 **폐기 처분**됩니다.
*   동계방학 동일 호실 배정자는 12월 15일(화) ~ 18일(금) 사이에 통합행정실을 통해 변경된 비밀번호를 미리 확인하시기 바랍니다.

출처: 생활원 공지사항 (2026학년도 2학기 정기퇴사 안내)
[공지 바로가기](https://www.inu.ac.kr/bbs/dorm/2003/433419/artclView.do)


# S09

### Scenario
```json
{
 "id": "S09",
 "category": "public",
 "message": "방학 기숙사 신규로 붙었는데 돈 언제까지 내고 언제 들어가?",
 "followups": [],
 "persona": "2학년, 동계방학 기숙사 신규입사자 합격, 8주 신청",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "gives 합격발표 및 납부기간 2026.12.04(금) 00:00 ~ 12.07(월) 23:00",
  "gives 8주 입사기간 2026.12.21(월) 16:00 ~ 2027.02.13(토) 11:00 (and/or 4주: ~2027.01.16(토) 20:00)",
  "points to the attached PDF for payment details rather than inventing amounts"
 ],
 "where_to_verify": "dorm.inu.ac.kr 입퇴사 공지 > '(신규입사자) 2026학년도 동계방학 기숙사생 합격 및 납부 안내' (2026-12-03)"
}
```

### Transcript

- 상태: completed / 7.5초

**학생:** 방학 기숙사 신규로 붙었는데 돈 언제까지 내고 언제 들어가?

_진행: 학교 공지 게시판을 찾는 중..._

_진행: 공지 게시판 확인 완료_

**에이전트:**

2026학년도 동계방학 기숙사 신규 합격을 축하드립니다! 문의하신 납부 기한과 입사 기간은 다음과 같습니다.

**1. 납부 기한**
*   **2026년 12월 7일(월) 23:00까지** (오늘 밤까지입니다!)

**2. 입사 기간**
신청하신 기간(4주 또는 8주)에 따라 다릅니다.
*   **[4주 거주자]:** 2026년 12월 21일(월) 16:00 ~ 2027년 1월 16일(토) 20:00
*   **[8주 거주자]:** 2026년 12월 21일(월) 16:00 ~ 2027년 2월 13일(토) 11:00

**⚠️ 주의사항**
*   납부 기한이 **오늘(12/7) 밤 11시**까지이므로, 아직 납부 전이라면 서둘러 처리하셔야 합니다.
*   룸메이트 신청은 **12월 8일(화) 00:00부터 12월 10일(목) 23:59까지** 가능하니 참고하세요.

출처: 생활원 공지 (인천대학교 홈페이지)
[관련 공지 바로가기](https://www.inu.ac.kr/bbs/dorm/2003/434116/artclView.do)


# S10

### Scenario
```json
{
 "id": "S10",
 "category": "public",
 "message": "국장 1학기꺼 신청 언제까지임?",
 "followups": [],
 "persona": "2학년 재학생, 한국 국적",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "understands 국장 = 국가장학금",
  "gives 2027년 1학기 1차 신청기간 2026.11.24(화) 09:00 ~ 2027.1.7(목) 18시",
  "gives 서류 제출 및 가구원 동의 deadline 2027.1.14(목) 18시",
  "says to apply at 한국장학재단 (kosaf.go.kr / app), 상담 1599-2000",
  "may mention 재학생 should apply in 1차"
 ],
 "where_to_verify": "www.inu.ac.kr 공지사항 > '[장학금] 2027년 1학기 국가장학금 1차 신청 기간 안내' (2026.11.23, 학생지원과)"
}
```

### Transcript

- 상태: completed / 7.3초

**학생:** 국장 1학기꺼 신청 언제까지임?

_진행: 학교 공지 게시판을 찾는 중..._

_진행: 공지 게시판 확인 완료_

**에이전트:**

2027년 1학기 국가장학금 1차 신청 기간은 **2027년 1월 7일(목) 18시까지**입니다.

상세 내용은 다음과 같습니다:
*   **신청 기간:** 2026년 11월 24일(화) 09:00 ~ **2027년 1월 7일(목) 18:00**
*   **서류 제출 및 가구원 동의:** 2026년 11월 24일(화) 09:00 ~ 2027년 1월 14일(목) 18:00
*   **신청 방법:** [한국장학재단 누리집](https://www.kosaf.go.kr) 또는 모바일 앱을 통해 신청
*   **문의처:** 한국장학재단 상담센터 (1599-2000)

재학생은 1차 신청이 원칙이지만, 재학 중 2회에 한해 2차 신청도 가능합니다. 다만, 2차 신청자는 등록금 고지서에서 미리 감면받는 처리가 되지 않으니 가급적 1차 기간 내에 신청하는 것을 권장합니다.

(출처: 인천대학교 홈페이지 공지사항)
