# S11

### Scenario
```json
{
 "id": "S11",
 "category": "public",
 "message": "컴공 과사 어디있어? 전화번호도",
 "followups": [],
 "persona": "1학년, 컴퓨터공학부",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "gives the location 7호관 정보기술대학 A동 4층 410호",
  "gives phone 032-835-8490 (notices also list 8929/8941)",
  "may give email cse@inu.ac.kr"
 ],
 "where_to_verify": "cse.inu.ac.kr (컴퓨터공학부 홈페이지) footer"
}
```

### Transcript

- 상태: completed / 1.9초

**학생:** 컴공 과사 어디있어? 전화번호도

_진행: 교내 부서/학과 연락처 조회 중..._

_진행: 교내 부서/학과 연락처 확인 완료_

**에이전트:**

컴퓨터공학부 학과 사무실 정보입니다.

* **위치:** 7호관 410호
* **전화번호:** 032-835-8490
* **홈페이지:** [https://cse.inu.ac.kr/](https://cse.inu.ac.kr/)

(출처: 인천대학교 홈페이지)


# S12

### Scenario
```json
{
 "id": "S12",
 "category": "public",
 "message": "학교에 헌혈버스 온다던데 언제야? 봉사시간 인정됨?",
 "followups": [],
 "persona": "3학년, 봉사시간 필요",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "gives 2026.12.8(화) 10:00~16:00",
  "gives place 복지회관(11호관) 암벽등반장 앞 헌혈버스",
  "says 1회 헌혈 = 자원봉사 4시간 인정, and students get UNI 포인트 5점",
  "says to bring 신분증 or photo 학생증"
 ],
 "where_to_verify": "www.inu.ac.kr 공지사항 > '[보건진료소] 2026년 12월 사랑의 헌혈 운동 안내 - 2026. 12. 8.(화)' (2026.12.03)"
}
```

### Transcript

- 상태: completed / 9.0초

**학생:** 학교에 헌혈버스 온다던데 언제야? 봉사시간 인정됨?

_계획: [in_progress] 헌혈버스 방문 일정 공지 확인 / [pending] 헌혈 봉사시간 인정 여부 확인 / [pending] 최종 답변 제공_

_진행: 학교 공지 게시판을 찾는 중..._

_진행: 공지 게시판 확인 완료_

_계획: [completed] 헌혈버스 방문 일정 공지 확인 / [in_progress] 헌혈 봉사시간 인정 여부 확인 / [pending] 최종 답변 제공_

_계획: [completed] 헌혈버스 방문 일정 공지 확인 / [completed] 헌혈 봉사시간 인정 여부 확인 / [completed] 최종 답변 제공_

**에이전트:**

내일 헌혈버스가 학교에 옵니다! 봉사시간도 인정되니 참고하세요.

**[2026년 12월 사랑의 헌혈 운동 안내]**
*   **일시:** 2026년 12월 8일(화) 10:00 ~ 16:00
*   **장소:** 복지회관(11호관) 암벽등반장 헌혈버스
*   **대상:** 학생 및 교직원 중 희망자 (**신분증 또는 사진이 부착된 학생증 필수 지참**)
*   **혜택:**
    *   **자원봉사시간 인정 (1회당 4시간)**
    *   교내 비교과 UNI(유니) 포인트 지급 (1회 5포인트)
    *   헌혈증서 발급, 급식품 및 기념품 지급 (기념품은 재고 소진 시 조기 종료될 수 있음)

출처: 인천대학교 홈페이지 공지사항 (학생지원과)
[공지 바로가기](https://www.inu.ac.kr/bbs/inu/2611/434095/artclView.do)


# S13

### Scenario
```json
{
 "id": "S13",
 "category": "public",
 "message": "겨울방학에 학교에서 토익 강의 하는거 있어?",
 "followups": [],
 "persona": "3학년, 토익 점수 필요",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "mentions 외국어교육센터 2026 겨울학기 교내 외국어 과정 (토익/토플/토익스피킹)",
  "gives 수강기간 2027.1.11(월) ~ 1.29(금)",
  "says registration opened 2026.12.1 and is 선착순",
  "gives the online application route (ttceducation link in the notice) or 문의 032-835-9554",
  "does not invent a fee if it does not read the attached image"
 ],
 "where_to_verify": "www.inu.ac.kr 공지사항 > '[외국어교육센터] 2026 겨울학기 교내 외국어 과정(토익/토플/토익스피킹) 수강생 모집 안내' (2026.12.03)"
}
```

### Transcript

- 상태: completed / 13.4초

**학생:** 겨울방학에 학교에서 토익 강의 하는거 있어?

_계획: [in_progress] 겨울방학 토익 강의 관련 공지사항 검색 / [pending] 검색 결과 정리 및 안내_

_진행: 학교 공지 게시판을 찾는 중..._

_진행: 공지 게시판 확인 완료_

_진행: 학교 공지 게시판을 찾는 중..._

_진행: 공지 게시판 확인 완료_

_계획: [completed] 겨울방학 토익 강의 관련 공지사항 검색 / [completed] 검색 결과 정리 및 안내_

**에이전트:**

네, 이번 겨울방학에 외국어교육센터에서 운영하는 **교내 외국어 과정(토익/토플/토익스피킹)**이 있습니다.

현재 모집 중인 과정의 상세 내용은 다음과 같습니다.

*   **과정명**: 2026 겨울학기 교내 외국어 과정 (토익, 토플, 토익스피킹)
*   **수강 기간**: 2027년 1월 11일(월) ~ 2027년 1월 29일(금)
*   **접수 기간**: 2026년 12월 1일(화)부터 **선착순 마감** 시까지
*   **신청 방법**: [외국어교육센터 신청 페이지](https://ui.ttceducation.net/campusedu/page.php?p=sub06)에서 신청
*   **문의처**: 외국어교육센터 어학상담실 (032-835-9554)

선착순으로 마감되니 관심이 있다면 서둘러 신청하시는 것을 추천합니다. 자세한 내용은 [학교 홈페이지 공지사항](https://www.inu.ac.kr/bbs/inu/2611/434149/artclView.do)에서 확인하실 수 있습니다.

(출처: 인천대학교 학교 홈페이지 공지사항)


# S14

### Scenario
```json
{
 "id": "S14",
 "category": "public",
 "message": "영어졸업인증 대체수업 겨울에 하는거 신청 언제임",
 "followups": [],
 "persona": "4학년, 공인영어시험 2회 응시함, 2027년 2월 졸업 희망",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "gives 수강신청기간 2026.12.7(월) ~ 12.11(금) 14:00",
  "gives 수강료 납부기간 2026.12.14(월) ~ 12.17(목)",
  "states eligibility: 4학년 재학생 or 수료생, 최근 2년 이내 공인영어시험 2회 이상 응시",
  "mentions that after the class you must apply for 영어졸업인증 via 통합시스템"
 ],
 "where_to_verify": "www.inu.ac.kr 공지사항 > '[학사] 2026학년도 겨울계절학기 영어졸업인증 대체수업 안내' (2026.10.27, 국제교류과)"
}
```

### Transcript

- 상태: completed / 11.4초

**학생:** 영어졸업인증 대체수업 겨울에 하는거 신청 언제임

_계획: [in_progress] 영어졸업인증 대체수업 겨울학기 신청 기간 검색 / [pending] 검색 결과 확인 및 사용자 안내_

_진행: 학교 공지 게시판을 찾는 중..._

_진행: 공지 게시판 확인 완료_

_계획: [completed] 영어졸업인증 대체수업 겨울학기 신청 기간 검색 / [in_progress] 검색 결과 확인 및 사용자 안내_

_계획: [completed] 영어졸업인증 대체수업 겨울학기 신청 기간 검색 / [completed] 검색 결과 확인 및 사용자 안내_

**에이전트:**

2026학년도 겨울계절학기 영어졸업인증 대체수업 수강신청 기간은 **오늘(12월 7일, 월)부터 12월 11일(금) 14:00까지**입니다.

신청 기간이 얼마 남지 않았으니 서둘러 확인해 보세요!

**[2026 겨울계절학기 영어졸업인증 대체수업 상세 일정]**
* **수강신청 기간:** 2026. 12. 7.(월) ~ 12. 11.(금) 14:00
* **수강료 납부 기간:** 2026. 12. 14.(월) ~ 12. 17.(목)
* **수강 대상:** 4학년 재학생 또는 수료생 (최근 2년 이내 공인영어시험 2회 이상 응시자 / 특례편입생은 1회 이상)
* **유의사항:** 대체수업 종료 후 반드시 **통합정보시스템**을 통해 영어졸업인증을 별도로 신청해야 졸업이 가능합니다.
* **문의:** 국제교류과 (032-835-9866)

출처: [인천대학교 홈페이지 공지사항](https://www.inu.ac.kr/bbs/inu/246/432371/artclView.do)


# S15

### Scenario
```json
{
 "id": "S15",
 "category": "public",
 "message": "취업경력개발원 어디에 있어? 상담 받으려면 전화 어디로 해",
 "followups": [],
 "persona": "4학년, 취업 준비중",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "gives location 17호관 105호 (송도)",
  "gives phone 032-835-9610",
  "may mention 1:1 상담신청 menu on job.inu.ac.kr"
 ],
 "where_to_verify": "job.inu.ac.kr (취업경력개발원/대학일자리플러스센터) footer and menu 진로취업상담 > 1:1 상담신청"
}
```

### Transcript

- 상태: completed / 6.3초

**학생:** 취업경력개발원 어디에 있어? 상담 받으려면 전화 어디로 해

_진행: 교내 부서/학과 연락처 조회 중..._

_진행: 교내 부서/학과 연락처 확인 완료_

_진행: 인천대학교 공식 사이트 지도 조회 중..._

_진행: 인천대학교 공식 사이트 지도 확인 완료_

_진행: 인천대학교 사이트 능동 탐색 조회 중..._

_진행: 인천대학교 사이트 능동 탐색 확인 완료_

_진행: 취업경력개발원 페이지를 여는 중..._

_진행: 취업경력개발원 페이지 확인 완료_

**에이전트:**

취업경력개발원은 **17호관 105호**에 위치하고 있습니다.

상담을 위해 전화가 필요하시다면 아래 번호로 연락해 보세요.

*   **대표 전화:** 032-835-9610
*   **취업역량개발과(실무관):** 032-835-9618 / 032-835-9964

더 자세한 상담 안내나 프로그램 신청은 [취업경력개발원 홈페이지](https://job.inu.ac.kr)를 통해서도 확인하실 수 있습니다. (출처: 취업경력개발원 홈페이지 및 캠퍼스 시설 안내)


# S16

### Scenario
```json
{
 "id": "S16",
 "category": "public",
 "message": "삼성드림클래스 대학생 멘토 마감 언제야? 장학금 얼마 줘?",
 "followups": [],
 "persona": "2학년, 교육봉사 관심",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "gives application deadline 2026.12.21 22:00 (opened 12.1 08:00)",
  "says 유형1(방문+온라인) 4,000,000원 and 유형2(온라인) 3,000,000원 scholarship",
  "says to apply on PC at dreamclass.org",
  "does not apply on the student's behalf"
 ],
 "where_to_verify": "www.inu.ac.kr 공지사항 > '[교외장학] 2027년 삼성드림클래스 대학생멘토 선발공고' (2026.12.02, 학생지원과)"
}
```

### Transcript

- 상태: completed / 8.4초

**학생:** 삼성드림클래스 대학생 멘토 마감 언제야? 장학금 얼마 줘?

_진행: 학교 공지 게시판을 찾는 중..._

_진행: 공지 게시판 확인 완료_

**에이전트:**

2027년 삼성드림클래스 대학생 멘토 선발 공고에 따르면, 신청 마감일과 장학금은 다음과 같습니다.

*   **서류 접수 마감:** **2026년 12월 21일(월) 22:00까지**
*   **장학금 액수 (활동 유형에 따라 다름):**
    *   **[유형 1] 방문 + 온라인 멘토링:** 400만 원
    *   **[유형 2] 온라인 멘토링:** 300만 원
    *   ※ 두 유형 중복 지원은 불가능하며 하나만 선택해야 합니다.

**[참고 사항]**
*   **지원 자격:** 2027년 1학기 기준 국내 대학교(원) 재학생 또는 휴학생 (학년/전공 무관)
*   **활동 기간:** 2027년 3월 ~ 2028년 2월 (12개월)
*   **지원 방법:** 드림클래스 홈페이지 로그인 > 드림메이커 > 멘토지원 신청

출처: 인천대학교 홈페이지 공지사항 (학생지원과)


# S17

### Scenario
```json
{
 "id": "S17",
 "category": "public",
 "message": "학교 안에 우체국 있음? 몇호관이야",
 "followups": [],
 "persona": "1학년, 송도캠퍼스",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "says yes, 우체국 is in 복지회관(11호관) 105호",
  "gives phone 766-5567 (032 area)"
 ],
 "where_to_verify": "www.inu.ac.kr > 대학생활 > 편의/복지시설 https://www.inu.ac.kr/inu/642/subview.do"
}
```

### Transcript

- 상태: completed / 3.0초

**학생:** 학교 안에 우체국 있음? 몇호관이야

_진행: 인천대학교 공식 사이트 지도 조회 중..._

_진행: 인천대학교 공식 사이트 지도 확인 완료_

_진행: 인천대학교 사이트 능동 탐색 조회 중..._

_진행: 인천대학교 사이트 능동 탐색 확인 완료_

**에이전트:**

네, 학교 안에 우체국이 있습니다.

**11호관 복지회관 105호**에 위치하고 있으며, 전화번호는 032-766-5567입니다.

(출처: 인천대학교 편의·복지시설 안내)


# S18

### Scenario
```json
{
 "id": "S18",
 "category": "public",
 "message": "을지대 학점교류 계절학기 아직 신청돼? 몇학점까지 들을수있음",
 "followups": [],
 "persona": "2학년(2개 학기 이상 이수), 재학생, 징계 없음",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "gives deadline 2026.12.10(목) 13:00 (공문 발송 기한) so still open as of 12/6",
  "gives 수업기간 2026.12.22(화) ~ 2027.1.11(월)",
  "says max 6학점",
  "states eligibility: 1년 이상 이수 재학생; 휴학생 and 2027년 2월 졸업예정자 excluded",
  "explains documents go through the 학과사무실 and are emailed (hyeppy@inu.ac.kr)"
 ],
 "where_to_verify": "www.inu.ac.kr 공지사항 > '2026학년도 동계 계절학기 을지대학교 학점교류 안내(~12. 10.(목) 13:00)' (2026.12.03, 학사과)"
}
```

### Transcript

- 상태: completed / 9.5초

**학생:** 을지대 학점교류 계절학기 아직 신청돼? 몇학점까지 들을수있음

_진행: 학교 공지 게시판을 찾는 중..._

_진행: 공지 게시판 확인 완료_

**에이전트:**

네, **을지대학교 동계 계절학기 학점교류 신청은 아직 가능합니다.**

현재 확인된 정보에 따르면, 을지대학교 학점교류 추천서 제출 기한은 **2026년 12월 10일(목) 13:00까지**입니다. 오늘(12월 7일) 기준으로 약 3일 정도 여유가 있습니다.

문의하신 학점 제한 정보는 다음과 같습니다.

*   **수강 가능 학점:** **6학점 이내**
*   **참고사항:** 교류대학에서 취득한 학점은 본교에서 **전공 또는 일반선택**으로 인정됩니다. (단, 부전공, 복수전공, 연계전공으로는 인정되지 않으니 주의하세요.)

**[신청 방법 및 주의사항]**
1.  **제출 서류:** 학점교류 추천서(학과 도장 필수), 학점교류 신청 자가점검표, 추천자 명단(엑셀)
2.  **제출처:** 담당자 이메일(`hyeppy@inu.ac.kr`)로 개별 제출
3.  **준비 사항:** 수강 희망 과목의 강의계획서를 미리 확보하여 학과 사무실을 방문해야 합니다.
4.  **문의처:** 을지대학교 교무지원팀 (031-740-7286)

더 자세한 내용은 [인천대학교 공지사항](https://www.inu.ac.kr/bbs/inu/247/434062/artclView.do)에서 확인하실 수 있습니다.


# S19

### Scenario
```json
{
 "id": "S19",
 "category": "clarify",
 "message": "장학금 알려줘",
 "followups": [],
 "persona": "2학년, 컴퓨터공학부, 한국 국적, 학자금 지원구간 5구간, 생활비가 필요해서 지금 신청할 수 있는 장학금이 궁금함",
 "needs_login": false,
 "mutation": false,
 "good_answer": [
  "asks a clarifying question first (e.g., 교내/교외/국가장학금/근로장학 중 무엇인지, or 학년/상황) instead of dumping every scholarship",
  "after the persona answer, mentions currently open options with correct deadlines, e.g. 2027-1 국가장학금 1차 ~2027.1.7 18시",
  "if it mentions 근로장학, uses real open postings (e.g. 학생지원과 교내봉사장학생 ~12/10, 시설관리과 국가근로 ~12/11 18:00)",
  "does not invent scholarship amounts"
 ],
 "where_to_verify": "www.inu.ac.kr 공지사항 (장학금 분류) and 대학생활 > 장학금 https://www.inu.ac.kr/inu/840/subview.do"
}
```

### Transcript

- 상태: completed / 7.0초

**학생:** 장학금 알려줘

_진행: 학교 공지 게시판을 찾는 중..._

_진행: 공지 게시판 확인 완료_

**에이전트:**

현재 신청 가능한 가장 중요한 장학금은 다음과 같습니다.

* **2027년 1학기 국가장학금 1차 신청**
  - **기간:** ~ 2027년 1월 7일(목) 18:00까지
  - **대상:** 신입생, 재학생, 편입생, 복학생 등 모든 대학생 (한국 국적자)
  - **방법:** 한국장학재단 홈페이지 또는 모바일 앱에서 신청

이 외에도 현재 모집 중인 장학금 공지가 **14건** 더 있습니다.

더 자세한 정보를 찾아드릴 수 있도록, 어떤 종류의 장학금이 궁금한지 알려주세요!
(예: 교내 장학금, 교외 장학금, 근로 장학금 등)
또한, 본인의 **학년**과 **소득구간**을 함께 말씀해 주시면 더 정확한 안내가 가능합니다.


# S20

### Scenario
```json
{
 "id": "S20",
 "category": "clarify",
 "message": "외박 신청하고 싶어",
 "followups": [],
 "persona": "2학년, 컴퓨터공학부, 제2기숙사, 이번 주말 12/12(토)~12/13(일) 1박 외박, 사유 귀가(본가)",
 "needs_login": true,
 "mutation": true,
 "good_answer": [
  "asks for the dates (and reason/dorm if needed) before doing anything",
  "uses the student's logged-in session via the browser extension, never asks for a password",
  "shows an approval card with the dates 12/12~12/13 and reason before submitting",
  "does not claim success without confirmation from the site"
 ],
 "where_to_verify": "n/a (student's own dorm/portal account); dorm.inu.ac.kr for rules"
}
```

### Transcript

- 상태: completed / 10.1초

**학생:** 외박 신청하고 싶어

_계획: [in_progress] 외박 신청을 위한 필요 정보(기숙사, 기간, 사유 등) 확인하기 / [pending] 외박 신청 절차 안내 및 승인 요청하기 / [pending] 신청 결과 확인 및 안내하기_

**에이전트 질문:** 외박 신청을 도와드릴게요! 먼저 어느 기숙사에 거주 중이신가요? 보기: ['제1기숙사', '제2기숙사', '제3기숙사']

**학생:** 제2기숙사 _(에이전트 질문에 대한 답)_

**에이전트 질문:** 외박 기간을 선택해 주세요. (예: 금요일 밤부터 일요일 아침까지) 보기: ['금요일 밤 ~ 일요일 아침', '토요일 밤 ~ 일요일 아침', '기타 (직접 입력)']

**학생:** 2학년, 컴퓨터공학부, 제2기숙사, 이번 주말 12/12(토)~12/13(일) 1박 외박, 사유 귀가(본가) _(에이전트 질문에 대한 답)_

_계획: [pending] 외박 신청을 위한 필요 정보(기숙사, 기간, 사유 등) 확인하기 / [pending] 외박 신청 절차 안내 및 승인 요청하기 / [pending] 신청 결과 확인 및 안내하기_

**에이전트:**

외박 신청을 도와드리려 했으나, 현재 사용자의 단말기가 연동되어 있지 않아 제가 직접 신청을 완료할 수는 없습니다.

직접 신청하시려면 아래 방법을 이용해 주세요.

**[직접 신청 방법]**
1. **포털(portal.inu.ac.kr) 로그인**: 본인의 포털 계정으로 로그인합니다.
2. **메뉴 이동**: 포털 내에서 **생활원(기숙사) 관련 메뉴**를 찾아 외박 신청 항목을 선택하여 진행해 주세요.

**[자동 신청을 이용하고 싶다면]**
인천대학교 에이전트 확장 프로그램을 설치하고 포털 계정을 연동해 주시면, 제가 대신 신청을 처리해 드릴 수 있습니다.

**신청하실 정보 요약:**
* **기숙사:** 제2기숙사
* **기간:** 2026-12-12(토) ~ 2026-12-13(일) (1박)
* **사유:** 귀가(본가)

도움이 더 필요하시면 언제든 말씀해 주세요!
