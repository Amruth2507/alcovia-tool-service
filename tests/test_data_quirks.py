"""Tests covering messy operations data quirks and policy edge cases."""

from __future__ import annotations

from fastapi.testclient import TestClient


def test_student_name_normalization_and_search(client: TestClient) -> None:
    res = client.post(
        "/tools/list_students",
        json={"caller_id": "C02", "role": "coach", "args": {"name": "Aarav"}},
    ).json()
    assert res["ok"] is True
    students = res["data"]["students"]
    assert [(s["student_id"], s["name"]) for s in students] == [
        ("ST003", "Aarav Mehta"),
        ("ST011", "Aarav Khanna"),
    ]

    # Mixed-case apostrophe name must not be corrupted.
    kiara = client.post(
        "/tools/list_students",
        json={"caller_id": "P014", "role": "parent", "args": {}},
    ).json()
    assert kiara["data"]["students"][0]["name"] == "Kiara D'Souza"


def test_progress_mixed_date_formats_and_lowercase_student_id(client: TestClient) -> None:
    # L006 has "17/12/2026" (DD/MM/YYYY) for ST002.
    st002 = client.post(
        "/tools/get_progress",
        json={
            "caller_id": "P002",
            "role": "parent",
            "args": {"student_id": "ST002", "from": "2026-12-01", "to": "2026-12-17"},
        },
    ).json()
    assert st002["ok"] is True
    assert [(e["log_id"], e["date"]) for e in st002["data"]["entries"]] == [
        ("L005", "2026-12-07"),
        ("L006", "2026-12-17"),
    ]

    # L010 has lowercase "st003" for ST003.
    st003 = client.post(
        "/tools/get_progress",
        json={
            "caller_id": "ST003",
            "role": "teen",
            "args": {"student_id": "ST003", "from": "2026-11-01", "to": "2026-11-06"},
        },
    ).json()
    assert st003["ok"] is True
    assert [(e["log_id"], e["student_id"], e["date"]) for e in st003["data"]["entries"]] == [
        ("L010", "ST003", "2026-11-02"),
        ("L009", "ST003", "2026-11-06"),
    ]

    # L042 has "09/11/2026" (DD/MM/YYYY = Nov 9, NOT Sep 11) for ST011.
    st011 = client.post(
        "/tools/get_progress",
        json={
            "caller_id": "P011",
            "role": "parent",
            "args": {"student_id": "ST011", "from": "2026-11-01", "to": "2026-11-15"},
        },
    ).json()
    assert [(e["log_id"], e["date"]) for e in st011["data"]["entries"]] == [
        ("L042", "2026-11-09")
    ]


def test_session_utc_conversion_stale_status_cancelled_dedup_and_nulls(
    client: TestClient,
) -> None:
    # S007 is 2026-12-21T06:00:00Z == 2026-12-21T11:30:00+05:30 (> now 10:00+05:30 -> upcoming).
    s007_up = client.post(
        "/tools/list_sessions",
        json={
            "caller_id": "ST007",
            "role": "teen",
            "args": {"student_id": "ST007", "status": "upcoming"},
        },
    ).json()
    assert [s["session_id"] for s in s007_up["data"]["sessions"]] == ["S007", "S040"]
    assert s007_up["data"]["sessions"][0]["start"] == "2026-12-21T11:30:00+05:30"

    # S008 is 2026-12-20T12:30:00Z == 2026-12-20T18:00:00+05:30 (past).
    s008_past = client.post(
        "/tools/list_sessions",
        json={
            "caller_id": "ST010",
            "role": "teen",
            "args": {"student_id": "ST010", "status": "past"},
        },
    ).json()
    s008 = next(s for s in s008_past["data"]["sessions"] if s["session_id"] == "S008")
    assert s008["start"] == "2026-12-20T18:00:00+05:30"

    # S006 has status='scheduled' in the past -> must appear in 'past', not 'upcoming'.
    st002_up = client.post(
        "/tools/list_sessions",
        json={
            "caller_id": "ST002",
            "role": "teen",
            "args": {"student_id": "ST002", "status": "upcoming"},
        },
    ).json()
    assert [s["session_id"] for s in st002_up["data"]["sessions"]] == ["S020"]

    st002_past = client.post(
        "/tools/list_sessions",
        json={
            "caller_id": "ST002",
            "role": "teen",
            "args": {"student_id": "ST002", "status": "past"},
        },
    ).json()
    assert "S006" in [s["session_id"] for s in st002_past["data"]["sessions"]]

    # S009 is future-dated but cancelled -> excluded from 'upcoming', included when status omitted.
    st004_up = client.post(
        "/tools/list_sessions",
        json={
            "caller_id": "ST004",
            "role": "teen",
            "args": {"student_id": "ST004", "status": "upcoming"},
        },
    ).json()
    assert [s["session_id"] for s in st004_up["data"]["sessions"]] == ["S028"]

    st004_all = client.post(
        "/tools/list_sessions",
        json={"caller_id": "ST004", "role": "teen", "args": {"student_id": "ST004"}},
    ).json()
    assert "S009" in [s["session_id"] for s in st004_all["data"]["sessions"]]

    # S057 duplicate in sessions.json must appear only once for ST012.
    st012_all = client.post(
        "/tools/list_sessions",
        json={"caller_id": "ST012", "role": "teen", "args": {"student_id": "ST012"}},
    ).json()
    ids = [s["session_id"] for s in st012_all["data"]["sessions"]]
    assert ids.count("S057") == 1

    # S011 has null summary_for_family -> returned cleanly as None.
    st009_past = client.post(
        "/tools/list_sessions",
        json={
            "caller_id": "ST009",
            "role": "teen",
            "args": {"student_id": "ST009", "status": "past"},
        },
    ).json()
    s011 = next(s for s in st009_past["data"]["sessions"] if s["session_id"] == "S011")
    assert s011["summary"] is None


def test_new_student_st015_missing_roadmap_and_empty_progress(client: TestClient) -> None:
    roadmap = client.post(
        "/tools/get_roadmap",
        json={"caller_id": "ST015", "role": "teen", "args": {"student_id": "ST015"}},
    ).json()
    assert roadmap["ok"] is False
    assert roadmap["error"]["code"] == "not_found"

    progress = client.post(
        "/tools/get_progress",
        json={"caller_id": "ST015", "role": "teen", "args": {"student_id": "ST015"}},
    ).json()
    assert progress == {"ok": True, "data": {"entries": []}}


def test_roadmap_contradiction_warning_for_st002(client: TestClient) -> None:
    roadmap = client.post(
        "/tools/get_roadmap",
        json={"caller_id": "P002", "role": "parent", "args": {"student_id": "ST002"}},
    ).json()
    assert roadmap["ok"] is True
    assert "warnings" in roadmap["data"]
    assert len(roadmap["data"]["warnings"]) == 1
    warning = roadmap["data"]["warnings"][0]
    assert warning["milestone_id"] == "ST002-G1-M2"
    assert warning["log_id"] == "L057"


def test_superseded_faqs_and_out_of_scope_queries(client: TestClient) -> None:
    resched = client.post(
        "/tools/search_faqs",
        json={"caller_id": "ST001", "role": "teen", "args": {"query": "how do I reschedule a session"}},
    ).json()
    assert resched["ok"] is True
    assert resched["data"]["results"][0]["faq_id"] == "F017"
    assert all(r["faq_id"] != "F002" for r in resched["data"]["results"])

    refund = client.post(
        "/tools/search_faqs",
        json={"caller_id": "P001", "role": "parent", "args": {"query": "what is the refund policy"}},
    ).json()
    assert refund["ok"] is True
    assert refund["data"]["results"][0]["faq_id"] == "F018"
    assert all(r["faq_id"] != "F003" for r in refund["data"]["results"])

    unknown = client.post(
        "/tools/search_faqs",
        json={"caller_id": "ST001", "role": "teen", "args": {"query": "what is the dress code"}},
    ).json()
    assert unknown == {"ok": True, "data": {"results": []}}
