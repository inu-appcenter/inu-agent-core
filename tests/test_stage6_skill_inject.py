from app.agent.skills import get_guide_body, match_relevant_guide_id


def test_match_relevant_guide_id():
    assert match_relevant_guide_id("이러닝 문의 전화번호 뭐임") == "lms"
    assert match_relevant_guide_id("이번 방학 취업 특강 뭐 있어?") == "job"
    assert match_relevant_guide_id("기숙사 식당 메뉴 뭐야") == "cafeteria"
    assert match_relevant_guide_id("27호관 지하 식당 메뉴 뭐 나와?") == "cafeteria"
    assert match_relevant_guide_id("8주로 하면 퇴사는 언제임?") == "dorm"
    assert match_relevant_guide_id("인천대입구역 몇 번 출구로 나가야 학교야?") == "campus_places"
    assert match_relevant_guide_id("안녕하세요") is None


def test_get_guide_body_within_limit_and_updated():
    for site_id in ("lms", "job", "cafeteria", "dorm", "campus_places"):
        body = get_guide_body(site_id)
        assert body is not None
        assert len(body) <= 3200

    assert "intern.inu.ac.kr" in (get_guide_body("job") or "")
    assert "27호관 4층" in (get_guide_body("cafeteria") or "")
