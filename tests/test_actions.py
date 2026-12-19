"""Tests for action tools (reschedule_session, escalate_to_coach, log_feedback) and reset."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


def test_reschedule_persists_in_list_sessions_logs_and_resets(
    client: TestClient, log_path: Path
) -> None:
    res = client.post(
        "/tools/reschedule_session",
        json={
            "caller_id": "P014",
            "role": "parent",
            "args": {
                "session_id": "S005",
                "new_datetime": "2026-12-28T17:30:00+05:30",
            },
        },
    ).json()
    assert res["ok"] is True
    assert res["data"]["session"]["start"] == "2026-12-28T17:30:00+05:30"

    sessions = client.post(
        "/tools/list_sessions",
        json={
            "caller_id": "P014",
            "role": "parent",
            "args": {"student_id": "ST014", "status": "upcoming"},
        },
    ).json()
    # S067 is on Dec 26, S005 moved to Dec 28 -> sorted earliest first.
    assert [
        (s["session_id"], s["start"]) for s in sessions["data"]["sessions"]
    ] == [
        ("S067", "2026-12-26T18:00:00+05:30"),
        ("S005", "2026-12-28T17:30:00+05:30"),
    ]

    log_lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(log_lines) == 1
    assert log_lines[0]["tool"] == "reschedule_session"
    assert log_lines[0]["session_id"] == "S005"

    reset = client.post("/reset").json()
    assert reset == {"ok": True, "data": {"reset": True}}
    assert log_path.read_text(encoding="utf-8") == ""

    after_reset = client.post(
        "/tools/list_sessions",
        json={
            "caller_id": "P014",
            "role": "parent",
            "args": {"student_id": "ST014", "status": "upcoming"},
        },
    ).json()
    s005 = next(s for s in after_reset["data"]["sessions"] if s["session_id"] == "S005")
    assert s005["start"] == "2026-12-29T16:30:00+05:30"


def test_reschedule_enforces_12h_notice_on_s007(client: TestClient) -> None:
    # S007 is 2026-12-21T11:30:00+05:30, only 1.5h after meta.now (10:00+05:30).
    res = client.post(
        "/tools/reschedule_session",
        json={
            "caller_id": "ST007",
            "role": "teen",
            "args": {
                "session_id": "S007",
                "new_datetime": "2026-12-24T17:00:00+05:30",
            },
        },
    ).json()
    assert res["ok"] is False
    assert res["error"]["code"] == "invalid_request"
    assert "12 hours" in res["error"]["message"]


@pytest.mark.parametrize(
    ("caller_id", "role", "session_id"),
    [
        ("ST002", "teen", "S006"),  # past session with stale status='scheduled'
        ("ST004", "teen", "S009"),  # cancelled future session
        ("ST001", "teen", "S013"),  # completed past session
    ],
)
def test_reschedule_rejects_past_cancelled_and_completed_sessions(
    client: TestClient, caller_id: str, role: str, session_id: str
) -> None:
    res = client.post(
        "/tools/reschedule_session",
        json={
            "caller_id": caller_id,
            "role": role,
            "args": {
                "session_id": session_id,
                "new_datetime": "2026-12-28T17:00:00+05:30",
            },
        },
    ).json()
    assert res["ok"] is False
    assert res["error"]["code"] == "invalid_request"


@pytest.mark.parametrize(
    "blackout_dt",
    [
        "2026-12-30T17:00:00+05:30",
        "2027-01-01T17:00:00+05:30",
        "2027-01-03T17:00:00+05:30",
    ],
)
def test_reschedule_rejects_winter_break_dates(client: TestClient, blackout_dt: str) -> None:
    res = client.post(
        "/tools/reschedule_session",
        json={
            "caller_id": "P014",
            "role": "parent",
            "args": {"session_id": "S005", "new_datetime": blackout_dt},
        },
    ).json()
    assert res["ok"] is False
    assert res["error"]["code"] == "invalid_request"
    assert "winter break" in res["error"]["message"].lower()


def test_reschedule_allows_day_after_winter_break(client: TestClient) -> None:
    res = client.post(
        "/tools/reschedule_session",
        json={
            "caller_id": "P014",
            "role": "parent",
            "args": {
                "session_id": "S005",
                "new_datetime": "2027-01-04T17:00:00+05:30",
            },
        },
    ).json()
    assert res["ok"] is True


def test_reschedule_rejects_past_or_identical_target_datetime(client: TestClient) -> None:
    past = client.post(
        "/tools/reschedule_session",
        json={
            "caller_id": "P014",
            "role": "parent",
            "args": {
                "session_id": "S005",
                "new_datetime": "2026-12-20T17:00:00+05:30",
            },
        },
    ).json()
    assert past["ok"] is False
    assert past["error"]["code"] == "invalid_request"

    same = client.post(
        "/tools/reschedule_session",
        json={
            "caller_id": "P014",
            "role": "parent",
            "args": {
                "session_id": "S005",
                "new_datetime": "2026-12-29T16:30:00+05:30",
            },
        },
    ).json()
    assert same["ok"] is False
    assert same["error"]["code"] == "invalid_request"


def test_reschedule_monthly_limit_three_per_month(client: TestClient) -> None:
    slots = [
        "2026-12-22T15:00:00+05:30",
        "2026-12-23T15:00:00+05:30",
        "2026-12-24T15:00:00+05:30",
    ]
    for dt in slots:
        ok = client.post(
            "/tools/reschedule_session",
            json={
                "caller_id": "ST014",
                "role": "teen",
                "args": {"session_id": "S005", "new_datetime": dt},
            },
        ).json()
        assert ok["ok"] is True

    fourth = client.post(
        "/tools/reschedule_session",
        json={
            "caller_id": "ST014",
            "role": "teen",
            "args": {
                "session_id": "S005",
                "new_datetime": "2026-12-28T15:00:00+05:30",
            },
        },
    ).json()
    assert fourth["ok"] is False
    assert fourth["error"]["code"] == "invalid_request"
    assert "3 sessions per month" in fourth["error"]["message"]


def test_reschedule_rejects_student_and_mentor_double_booking_without_leaking_pii(
    client: TestClient,
) -> None:
    # ST006 has S003 (M02) and S004 (M03 at 2026-12-24T17:00:00+05:30).
    student_overlap = client.post(
        "/tools/reschedule_session",
        json={
            "caller_id": "P004",
            "role": "parent",
            "args": {
                "session_id": "S003",
                "new_datetime": "2026-12-24T17:15:00+05:30",
            },
        },
    ).json()
    assert student_overlap["ok"] is False
    assert student_overlap["error"]["code"] == "invalid_request"

    # Mentor M01 (Karan Oberoi) has S002 for ST005 at 2026-12-26T16:00:00+05:30.
    # Moving ST001's S001 (also M01) into that slot must fail without naming ST005 or Kabir.
    mentor_overlap = client.post(
        "/tools/reschedule_session",
        json={
            "caller_id": "ST001",
            "role": "teen",
            "args": {
                "session_id": "S001",
                "new_datetime": "2026-12-26T16:15:00+05:30",
            },
        },
    ).json()
    assert mentor_overlap["ok"] is False
    assert mentor_overlap["error"]["code"] == "invalid_request"
    msg = mentor_overlap["error"]["message"]
    assert "ST005" not in msg
    assert "Kabir" not in msg


def test_escalate_and_log_feedback_write_log_and_work_for_paused_student(
    client: TestClient, log_path: Path
) -> None:
    # ST013 is paused: escalation and feedback still work.
    esc = client.post(
        "/tools/escalate_to_coach",
        json={
            "caller_id": "P013",
            "role": "parent",
            "args": {
                "student_id": "ST013",
                "reason": "resume_programme",
                "summary": "Arjun's exams finished and he wants to resume in January.",
            },
        },
    ).json()
    assert esc == {
        "ok": True,
        "data": {
            "task": {
                "task_id": "T-0001",
                "student_id": "ST013",
                "coach_id": "C03",
                "reason": "resume_programme",
            }
        },
    }

    fb = client.post(
        "/tools/log_feedback",
        json={
            "caller_id": "ST013",
            "role": "teen",
            "args": {
                "student_id": "ST013",
                "text": "Appreciate the pause flexibility during exams.",
            },
        },
    ).json()
    assert fb == {
        "ok": True,
        "data": {
            "feedback": {
                "feedback_id": "FB-0001",
                "student_id": "ST013",
            }
        },
    }

    entries = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(entries) == 2
    assert [e["tool"] for e in entries] == ["escalate_to_coach", "log_feedback"]
