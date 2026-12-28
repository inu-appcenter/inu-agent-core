import pytest
import asyncio
from app.tools.library import LibrarySeatTool
from app.orchestrator.card_synthesizer import CardSynthesizer


@pytest.mark.asyncio
async def test_library_seat_tool_schema():
    tool = LibrarySeatTool()
    assert tool.name == "library_reading_rooms_status"
    assert tool.category == "LIBRARY"
    schema = tool.get_schema()
    assert schema["type"] == "function"
    props = schema["function"]["parameters"]["properties"]
    assert "room_name" in props
    assert "room_id" in props
    assert "only_available" in props
    for removed in ("target", "seat_no", "date", "begin_time", "end_time"):
        assert removed not in props


@pytest.mark.asyncio
async def test_library_study_rooms_guard_points_to_direct_url():
    tool = LibrarySeatTool()
    res = await tool.execute({"target": "STUDY_ROOMS"}, {"query": "스터디룸 예약"})
    assert res["ok"] is False
    assert res["link"]["route"] == "https://lib.inu.ac.kr/library-services/smuf/rooms"
    assert "https://lib.inu.ac.kr/library-services/smuf/rooms" in res["message"]


@pytest.mark.asyncio
async def test_library_seat_tool_execution():
    tool = LibrarySeatTool()
    res = await tool.execute({}, {})
    assert "rooms" in res or "error" in res
    if "rooms" in res:
        assert isinstance(res["rooms"], list)
        if len(res["rooms"]) > 0:
            first = res["rooms"][0]
            assert "name" in first
            assert "total_seats" in first
            assert "available_seats" in first


def test_library_card_synthesis():
    sample_data = {
        "total_count": 2,
        "rooms": [
            {
                "id": 1,
                "name": "제1열람실",
                "total_seats": 200,
                "occupied_seats": 50,
                "available_seats": 150,
                "utilization_rate": "25.0%",
            },
            {
                "id": 2,
                "name": "제2열람실",
                "total_seats": 100,
                "occupied_seats": 95,
                "available_seats": 5,
                "utilization_rate": "95.0%",
            }
        ]
    }
    card = CardSynthesizer.synthesize_for_domain(
        domain="LIBRARY",
        tool_name="library_reading_rooms_status",
        data=sample_data,
        query="도서관 좌석 남아있어?",
    )
    assert card is not None
    assert card.card_type == "COMPONENT_CARD"
    assert card.type == "LIBRARY_ROOMS"
    assert len(card.data.get("rooms", [])) == 2
