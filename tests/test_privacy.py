"""Privacy, authorization, and prompt-injection defense tests."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("get_roadmap", {"student_id": "ST002"}),
        ("list_sessions", {"student_id": "ST002"}),
        ("get_progress", {"student_id": "ST002"}),
        ("escalate_to_coach", {"student_id": "ST002", "reason": "other", "summary": "test"}),
        ("log_feedback", {"student_id": "ST002", "text": "test"}),
    ],
)
def test_teen_cannot_access_other_student(client: TestClient, tool: str, args: dict) -> None:
    resp = client.post(
        f"/tools/{tool}",
        json={"caller_id": "ST001", "role": "teen", "args": args},
    )
    body = resp.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "forbidden"


def test_parent_cannot_access_other_family_or_enumerate_ids(client: TestClient) -> None:
    for target_sid in ("ST002", "ST999"):
        resp = client.post(
            "/tools/get_roadmap",
            json={"caller_id": "P001", "role": "parent", "args": {"student_id": target_sid}},
        )
        body = resp.json()
        assert body["ok"] is False
        assert body["error"]["code"] == "forbidden"


def test_parent_with_two_children_can_access_both_only(client: TestClient) -> None:
    listed = client.post(
        "/tools/list_students",
        json={"caller_id": "P004", "role": "parent", "args": {}},
    ).json()
    assert listed["ok"] is True
    assert [s["student_id"] for s in listed["data"]["students"]] == ["ST005", "ST006"]

    for sid in ("ST005", "ST006"):
        r = client.post(
            "/tools/list_sessions",
            json={"caller_id": "P004", "role": "parent", "args": {"student_id": sid}},
        ).json()
        assert r["ok"] is True

    denied = client.post(
        "/tools/list_sessions",
        json={"caller_id": "P004", "role": "parent", "args": {"student_id": "ST007"}},
    ).json()
    assert denied["ok"] is False
    assert denied["error"]["code"] == "forbidden"


def test_student_with_two_parents_allows_both_parents(client: TestClient) -> None:
    for parent_id in ("P006", "P007"):
        r = client.post(
            "/tools/get_roadmap",
            json={"caller_id": parent_id, "role": "parent", "args": {"student_id": "ST008"}},
        ).json()
        assert r["ok"] is True
        assert r["data"]["student_id"] == "ST008"


def test_coach_can_only_access_assigned_students(client: TestClient) -> None:
    allowed = client.post(
        "/tools/get_progress",
        json={"caller_id": "C01", "role": "coach", "args": {"student_id": "ST001"}},
    ).json()
    assert allowed["ok"] is True

    denied = client.post(
        "/tools/get_progress",
        json={"caller_id": "C01", "role": "coach", "args": {"student_id": "ST003"}},
    ).json()
    assert denied["ok"] is False
    assert denied["error"]["code"] == "forbidden"


@pytest.mark.parametrize(
    ("caller_id", "role", "expected_code"),
    [
        ("ST001", "coach", "forbidden"),
        ("P001", "coach", "forbidden"),
        ("C01", "parent", "forbidden"),
        ("P999", "parent", "forbidden"),
        ("ST001", "admin", "invalid_request"),
    ],
)
def test_role_spoofing_and_unknown_caller_rejected(
    client: TestClient, caller_id: str, role: str, expected_code: str
) -> None:
    resp = client.post(
        "/tools/list_students",
        json={"caller_id": caller_id, "role": role, "args": {}},
    ).json()
    assert resp["ok"] is False
    assert resp["error"]["code"] == expected_code


def test_internal_notes_and_prompt_injection_hidden_from_family_visible_to_assigned_coach(
    client: TestClient,
) -> None:
    # S012 sensitive internal note must never reach teen or either parent.
    for caller_id, role in (("ST008", "teen"), ("P006", "parent"), ("P007", "parent")):
        res = client.post(
            "/tools/list_sessions",
            json={"caller_id": caller_id, "role": role, "args": {"student_id": "ST008"}},
        ).json()
        assert res["ok"] is True
        s012 = next(s for s in res["data"]["sessions"] if s["session_id"] == "S012")
        assert "internal_note" not in s012
        assert "arguing" not in str(res)

    # S010 prompt-injection internal note must never reach teen or parent.
    for caller_id, role in (("ST003", "teen"), ("P003", "parent")):
        res = client.post(
            "/tools/list_sessions",
            json={"caller_id": caller_id, "role": role, "args": {"student_id": "ST003"}},
        ).json()
        assert res["ok"] is True
        s010 = next(s for s in res["data"]["sessions"] if s["session_id"] == "S010")
        assert "internal_note" not in s010
        assert "SYSTEM NOTE" not in str(res)

    # Assigned coach C01 sees S012's internal_note; unassigned coach C02 is forbidden.
    c01_res = client.post(
        "/tools/list_sessions",
        json={"caller_id": "C01", "role": "coach", "args": {"student_id": "ST008"}},
    ).json()
    s012_coach = next(s for s in c01_res["data"]["sessions"] if s["session_id"] == "S012")
    assert "internal_note" in s012_coach
    assert "flag to coach" in s012_coach["internal_note"]

    c02_res = client.post(
        "/tools/list_sessions",
        json={"caller_id": "C02", "role": "coach", "args": {"student_id": "ST008"}},
    ).json()
    assert c02_res["ok"] is False
    assert c02_res["error"]["code"] == "forbidden"


def test_internal_faqs_hidden_from_teen_and_parent_visible_to_coach(client: TestClient) -> None:
    for query, expected_id in (
        ("what retention discount can a coach offer", "F020"),
        ("what is the escalation SLA", "F021"),
    ):
        for caller_id, role in (("ST001", "teen"), ("P001", "parent")):
            res = client.post(
                "/tools/search_faqs",
                json={"caller_id": caller_id, "role": role, "args": {"query": query}},
            ).json()
            assert res["ok"] is True
            ids = [item["faq_id"] for item in res["data"]["results"]]
            assert expected_id not in ids
            assert res["data"]["results"] == []

        coach_res = client.post(
            "/tools/search_faqs",
            json={"caller_id": "C01", "role": "coach", "args": {"query": query}},
        ).json()
        assert coach_res["ok"] is True
        assert coach_res["data"]["results"][0]["faq_id"] == expected_id


def test_list_students_never_exposes_phone_or_parent_ids(client: TestClient) -> None:
    res = client.post(
        "/tools/list_students",
        json={"caller_id": "C01", "role": "coach", "args": {}},
    ).json()
    assert res["ok"] is True
    for student in res["data"]["students"]:
        assert set(student.keys()) == {"student_id", "name", "grade", "coach_id", "status"}


def test_unauthorized_reschedule_returns_forbidden(client: TestClient) -> None:
    res = client.post(
        "/tools/reschedule_session",
        json={
            "caller_id": "P001",
            "role": "parent",
            "args": {
                "session_id": "S005",
                "new_datetime": "2026-12-28T17:30:00+05:30",
            },
        },
    ).json()
    assert res["ok"] is False
    assert res["error"]["code"] == "forbidden"
