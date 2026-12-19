"""Tests for GET /tools schema quality, validation, and needs_clarification flows."""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_get_tools_returns_all_eight_tools_with_valid_schemas(client: TestClient) -> None:
    resp = client.get("/tools")
    assert resp.status_code == 200
    tools = resp.json()["tools"]
    names = [t["name"] for t in tools]
    assert names == [
        "list_students",
        "get_roadmap",
        "list_sessions",
        "get_progress",
        "search_faqs",
        "reschedule_session",
        "escalate_to_coach",
        "log_feedback",
    ]
    for tool in tools:
        assert isinstance(tool["description"], str) and len(tool["description"]) > 60
        schema = tool["parameters"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert isinstance(schema["required"], list)


def test_unknown_tool_and_malformed_requests(client: TestClient) -> None:
    unknown = client.post(
        "/tools/delete_student",
        json={"caller_id": "C01", "role": "coach", "args": {}},
    )
    assert unknown.status_code == 200
    assert unknown.json()["ok"] is False
    assert unknown.json()["error"]["code"] == "not_found"

    bad_json = client.post(
        "/tools/list_students",
        content="{not valid json",
        headers={"Content-Type": "application/json"},
    )
    assert bad_json.status_code == 200
    assert bad_json.json()["ok"] is False
    assert bad_json.json()["error"]["code"] == "invalid_request"

    bad_status = client.post(
        "/tools/list_sessions",
        json={
            "caller_id": "ST001",
            "role": "teen",
            "args": {"student_id": "ST001", "status": "cancelled"},
        },
    ).json()
    assert bad_status["ok"] is False
    assert bad_status["error"]["code"] == "invalid_request"

    bad_range = client.post(
        "/tools/get_progress",
        json={
            "caller_id": "ST001",
            "role": "teen",
            "args": {"student_id": "ST001", "from": "2026-12-10", "to": "2026-12-01"},
        },
    ).json()
    assert bad_range["ok"] is False
    assert bad_range["error"]["code"] == "invalid_request"

    unexpected_arg = client.post(
        "/tools/get_progress",
        json={
            "caller_id": "ST001",
            "role": "teen",
            "args": {"student_id": "ST001", "from_date": "2026-12-01"},
        },
    ).json()
    assert unexpected_arg["ok"] is False
    assert unexpected_arg["error"]["code"] == "invalid_request"


def test_needs_clarification_cases(client: TestClient) -> None:
    # Multi-student caller omitting student_id -> needs_clarification.
    omitted = client.post(
        "/tools/list_sessions",
        json={"caller_id": "P004", "role": "parent", "args": {}},
    ).json()
    assert omitted["ok"] is False
    assert omitted["error"]["code"] == "needs_clarification"

    # Ambiguous name passed as student_id for coach C02 -> needs_clarification listing both Aaravs.
    ambiguous = client.post(
        "/tools/get_roadmap",
        json={"caller_id": "C02", "role": "coach", "args": {"student_id": "Aarav"}},
    ).json()
    assert ambiguous["ok"] is False
    assert ambiguous["error"]["code"] == "needs_clarification"
    assert "ST003" in ambiguous["error"]["message"]
    assert "ST011" in ambiguous["error"]["message"]

    # Date-only new_datetime without time -> needs_clarification.
    date_only = client.post(
        "/tools/reschedule_session",
        json={
            "caller_id": "P014",
            "role": "parent",
            "args": {"session_id": "S005", "new_datetime": "2026-12-28"},
        },
    ).json()
    assert date_only["ok"] is False
    assert date_only["error"]["code"] == "needs_clarification"


def test_reschedule_paused_student_rejected(client: TestClient) -> None:
    paused = client.post(
        "/tools/reschedule_session",
        json={
            "caller_id": "ST013",
            "role": "teen",
            "args": {"session_id": "S061", "new_datetime": "2026-12-28T17:00:00+05:30"},
        },
    ).json()
    assert paused["ok"] is False
    assert paused["error"]["code"] == "invalid_request"
    assert "paused" in paused["error"]["message"].lower()

    missing = client.post(
        "/tools/reschedule_session",
        json={
            "caller_id": "ST013",
            "role": "teen",
            "args": {"session_id": "S999", "new_datetime": "2026-12-28T17:00:00+05:30"},
        },
    ).json()
    assert missing["ok"] is False
    assert missing["error"]["code"] == "not_found"


def test_root_ui_page_serves_html(client: TestClient) -> None:
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "Alcovia" in resp.text
