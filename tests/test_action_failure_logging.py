"""졸업사정 SSV 파서, 액션 실패 구조화 로깅, 에피소드 failed_actions 및 브라우저 폴백 힌트 검증."""
import json
import logging

from app.agent.episodes import Episode, build_episode
from app.agent.state import AgentTask, PendingInterrupt
from app.agent.tool_execution import resolve_action_result
from app.agent.turn_context import build_run_context
from app.core.ssv_parser import normalize_action_callback_data, parse_graduation_progress

RS = "\x1e"
US = "\x1f"


def _make_graduation_ssv(error_code: int = 0) -> str:
    return RS.join([
        "SSV:utf-8",
        f"ErrorCode:int={error_code}",
        "Dataset:DS_GRDT_STS",
        US.join(["_RowType_", "stuno:String(20)", "korNm:String(50)", "judtNm:String(50)", "engAuthYn:String(10)", "acqHp:String(10)"]),
        US.join(["N", "202001234", "홍길동", "판정대기", "Y", "124"]),
    ])


def test_parse_graduation_progress_extracts_rows_and_strips_pii():
    ssv = _make_graduation_ssv(0)
    parsed = parse_graduation_progress(ssv)
    assert parsed is not None
    assert parsed["reportType"] == "GRADUATION_PROGRESS"
    assert parsed["count"] == 1
    row = parsed["records"][0]
    assert row["judtNm"] == "판정대기"
    assert row["engAuthYn"] == "Y"
    assert row["acqHp"] == "124"
    # PII 필드는 제외되어야 함
    assert "stuno" not in row
    assert "korNm" not in row


def test_normalize_action_callback_data_routes_graduation_progress():
    ssv = _make_graduation_ssv(0)
    # DS_SREG101이 없는 졸업사정 SSV라도 action_id 기반으로 전용 파서에 라우팅되어야 함
    normalized, err = normalize_action_callback_data(
        "PORTAL",
        {"ssv": ssv},
        action_id="PORTAL_GET_GRADUATION_PROGRESS",
    )
    assert err is None
    assert isinstance(normalized, dict)
    assert normalized["reportType"] == "GRADUATION_PROGRESS"
    assert normalized["records"][0]["judtNm"] == "판정대기"


def test_normalize_action_callback_data_graduation_error_code():
    ssv = _make_graduation_ssv(-1)
    normalized, err = normalize_action_callback_data(
        "PORTAL",
        {"ssv": ssv},
        action_id="PORTAL_GET_GRADUATION_PROGRESS",
    )
    assert normalized is None
    assert err is not None
    assert "졸업사정" in err


def test_resolve_action_result_logs_client_failure_and_adds_browser_fallback(caplog):
    task = AgentTask(
        task_id="t_grad_fail",
        client="WEB",
        messages=[{"role": "user", "content": "내 졸업사정 진행현황 확인해줘"}],
        pending=PendingInterrupt(
            kind="client_action",
            tool_call_id="tc_1",
            tool_name="action_portal_get_graduation_progress",
            payload={"action_id": "PORTAL_GET_GRADUATION_PROGRESS", "category": "PORTAL"},
        ),
    )
    rt = build_run_context("WEB", {}, "내 졸업사정 진행현황 확인해줘")

    with caplog.at_level(logging.WARNING):
        events, content = resolve_action_result(
            task, rt, success=False, data=None, error_code="ERP_TIMEOUT", error_message="timeout 202001234"
        )

    assert events == []
    payload = json.loads(content)
    assert payload["success"] is False
    assert payload["error_code"] == "ERP_TIMEOUT"
    assert "M003440" in payload["hint"]
    assert "browser_open" in payload["hint"]
    assert any("[AGENT_ACTION_FAIL]" in rec.message and "PORTAL_GET_GRADUATION_PROGRESS" in rec.message for rec in caplog.records)
    assert task.turn_meta["failed_actions"] == [
        {
            "action_id": "PORTAL_GET_GRADUATION_PROGRESS",
            "tool": "action_portal_get_graduation_progress",
            "domain": "PORTAL",
            "error_code": "ERP_TIMEOUT",
            "stage": "client_action",
        }
    ]


def test_resolve_action_result_logs_parse_error_without_raw_ssv(caplog):
    task = AgentTask(
        task_id="t_grad_parse_fail",
        client="WEB",
        messages=[{"role": "user", "content": "내 졸업사정 진행현황 확인해줘"}],
        pending=PendingInterrupt(
            kind="client_action",
            tool_call_id="tc_2",
            tool_name="action_portal_get_graduation_progress",
            payload={"action_id": "PORTAL_GET_GRADUATION_PROGRESS", "category": "PORTAL"},
        ),
    )
    rt = build_run_context("WEB", {}, "내 졸업사정 진행현황 확인해줘")

    with caplog.at_level(logging.WARNING):
        _, content = resolve_action_result(
            task, rt, success=True, data={"ssv": _make_graduation_ssv(-1)}, error_code=None, error_message=None
        )

    payload = json.loads(content)
    assert payload["success"] is False
    assert payload["error_code"] == "PARSE_ERROR"
    assert "M003440" in payload["hint"]
    parse_logs = [rec.message for rec in caplog.records if "[AGENT_ACTION_PARSE_FAIL]" in rec.message]
    assert parse_logs
    # 원문 개인정보(학번/이름)는 로그에 남지 않아야 함
    assert "202001234" not in parse_logs[0]
    assert "홍길동" not in parse_logs[0]
    assert task.turn_meta["failed_actions"][0]["stage"] == "server_parse"


def test_episode_retains_failed_actions_even_when_personal():
    task = AgentTask(
        task_id="t_ep_personal",
        client="WEB",
        messages=[
            {"role": "user", "content": "내 졸업사정 확인해줘"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "tc1", "function": {"name": "action_portal_get_graduation_progress", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "tc1", "name": "action_portal_get_graduation_progress", "content": '{"success": false}'},
            {"role": "assistant", "content": "조회하지 못했어요."},
        ],
    )
    failed = [{"action_id": "PORTAL_GET_GRADUATION_PROGRESS", "tool": "action_portal_get_graduation_progress", "domain": "PORTAL", "error_code": "ERP_TIMEOUT", "stage": "client_action"}]
    ep = build_episode(task, "prod", 120, 0, False, [], failed_actions=failed)
    assert ep.personal is True
    assert ep.evidence == ""
    assert ep.answer == ""
    assert ep.failed_actions == failed

    # 기존 직렬화 데이터(failed_actions 없음) 하위 호환성 확인
    legacy = Episode.model_validate({"task_id": "legacy", "turn": 1})
    assert legacy.failed_actions == []


def test_improve_loop_aggregates_action_failures_including_personal(tmp_path):
    import asyncio
    import time
    from unittest.mock import AsyncMock, patch
    from scripts import improve_loop

    now = time.time()
    eps = [
        Episode(
            task_id="t1",
            turn=1,
            ts=now - 60,
            source="prod",
            personal=True,
            failed_actions=[{
                "action_id": "PORTAL_GET_GRADUATION_PROGRESS",
                "tool": "action_portal_get_graduation_progress",
                "domain": "PORTAL",
                "error_code": "PARSE_ERROR",
                "stage": "server_parse",
            }],
        ),
        Episode(
            task_id="t2",
            turn=1,
            ts=now - 10,
            source="prod",
            personal=True,
            failed_actions=[{
                "action_id": "PORTAL_GET_GRADUATION_PROGRESS",
                "tool": "action_portal_get_graduation_progress",
                "domain": "PORTAL",
                "error_code": "PARSE_ERROR",
                "stage": "server_parse",
            }],
        ),
        Episode(
            task_id="t3",
            turn=1,
            ts=now - 30,
            source="prod",
            personal=True,
            failed_actions=[{
                "action_id": "PORTAL_GET_ACADEMIC_RECORD",
                "tool": "action_portal_get_academic_record",
                "domain": "PORTAL",
                "error_code": "ERP_TIMEOUT",
                "stage": "client_action",
            }],
        ),
    ]

    with patch.object(improve_loop.episode_store, "episodes", new=AsyncMock(return_value=eps)), \
         patch.object(improve_loop.episode_store, "signals", new=AsyncMock(return_value=[])), \
         patch.object(improve_loop.route_memory, "list_all", new=AsyncMock(return_value=[])):
        out = asyncio.run(improve_loop.run(24, 0, False, tmp_path, 0))

    af_lines = (out / "action_failures.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(af_lines) == 2
    top = json.loads(af_lines[0])
    assert top["action_id"] == "PORTAL_GET_GRADUATION_PROGRESS"
    assert top["error_code"] == "PARSE_ERROR"
    assert top["stage"] == "server_parse"
    assert top["count"] == 2
    assert top["unique_tasks"] == 2

    report = (out / "report.md").read_text(encoding="utf-8")
    assert "단말기 액션·파싱 실패" in report
    assert "PORTAL_GET_GRADUATION_PROGRESS | PARSE_ERROR (server_parse) — 2건 / 대화 2개" in report

