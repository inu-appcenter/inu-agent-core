# 학산도서관 — 열람실 좌석 현황·내 좌석·좌석 연장, 도서 검색, 스터디룸 (화면은 자바스크립트 앱)

주소: https://lib.inu.ac.kr — 자바스크립트로 화면을 그리는 앱이라 서버 브라우저에는 내용이 보이지 않는다.
사용자 단말기 브라우저가 연결되어 있으면 자동으로 단말기에서 열린다.

## 정형 도구를 먼저 쓴다
- 열람실 전체 좌석 현황: `library_reading_rooms_status` (로그인 불필요)
- 내가 쓰는 좌석 조회 / 좌석 연장 / 반납 / 임시배정 취소 / 특정 좌석 배정: `action_lib_get_my_seat`, `action_lib_renew_seat`, `action_lib_return_seat`, `action_lib_cancel_seat`, `action_lib_get_room_seats`, `action_lib_reserve_seat` (변경은 승인 후 실행; 열람실 좌석 배정은 `smuf/rooms` 스터디룸 화면이 아니라 `action_lib_get_room_seats` → `action_lib_reserve_seat` 사용; `임시배정(TEMP_CHARGE)`은 `action_lib_cancel_seat`, `사용중(IN_USE)`은 `action_lib_return_seat` 사용; 배정 완료 후 이용 시간은 마감 시각에 따라 5시간 미만일 수 있으므로 반드시 응답의 실제 `beginTime`~`endTime`과 `checkinExpiryDate`를 안내)
- 스터디룸 목록·예약 가능 시간·정원·동반자 필수 여부·내 예약 내역·취소: `action_lib_get_study_rooms`, `action_lib_get_study_room_timeline`, `action_lib_get_my_study_rooms`, `action_lib_cancel_study_room`

## 스터디룸 예약 (브라우저로 실제 폼을 보고 진행)
- 스터디룸 예약 직행 주소: https://lib.inu.ac.kr/library-services/smuf/rooms
- 스터디룸 예약 신청은 방마다 최소 정원(`minQuota`), 동반 이용자 등록(`useCompanionRegistration`), 이용 구분이 달라 정형 API 도구로 처리하지 않는다.
- 먼저 `action_lib_get_study_rooms` / `action_lib_get_study_room_timeline` 또는 `browser_open("https://lib.inu.ac.kr/library-services/smuf/rooms")`으로 가능 시간·최소/최대 인원·동반자 필수 여부를 확인하고, 실제 신청 폼의 날짜·시간·옵션 선택은 `browser_select` / `browser_batch`로 채운 뒤(드롭다운에 `browser_click` 금지) 최종 예약 버튼 직전에만 사용자 승인을 받아 제출한다.

## 공지사항·운영시간 안내 (로그인 불필요, 서버 브라우저로 읽힌다)
- 공지는 search_notices(boards: ["도서관"])로 먼저 찾는다. 최근 공지 100개를 훑고 상위 글 본문까지 읽어 온다.
화면은 자바스크립트 앱이지만 공지는 공개 API로 바로 읽을 수 있다. "로그인이 필요하다"고 답하지 말고 아래를 browser_open 한다.
- 공지 목록(최신순): https://lib.inu.ac.kr/pyxis-api/1/bulletin-boards/1/bulletins?offset=0&max=30
- 먼저 최신 목록을 훑는다. 시험기간 운영 공지는 "기말고사 기간 중 운영연장…"처럼 제목에 '시험기간'이 없을 수 있다.
- 제목 검색: 위 주소에 &title=검색어. 한 단어로 안 나오면 여러 개로 다시 찾는다(기말고사, 중간고사, 운영연장, 운영시간, 휴관, 이벤트, 행사).
- 행사·이벤트 공지는 제목만 보고 판단하지 말고 본문을 열어 기간·대상·경품을 확인한다. 한 공지에 이벤트가 여러 개 있을 수 있다.
- 학생에게는 API 주소 대신 도서관 홈페이지(https://lib.inu.ac.kr) 공지사항에서 볼 수 있다고 안내한다.
- 공지 본문: https://lib.inu.ac.kr/pyxis-api/1/bulletins/{목록의 id}
- 시험기간 연장 운영, 방학 운영시간, 휴관일은 공지 본문에 있다. 답할 때는 공지 제목과 게시일을 함께 알린다.

## 브라우저로 할 때
- 좌석 현황 화면: https://lib.inu.ac.kr/relation/seat
- 도서 검색·대출 현황·스터디룸 예약처럼 정형 도구가 없는 일은 단말기 브라우저로 lib.inu.ac.kr 을 열어 메뉴를 따라간다.
  예약·연장·반납 버튼은 사용자 승인을 받은 뒤 누른다.
