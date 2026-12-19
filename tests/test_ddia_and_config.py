"""Tests for DDIA reliability properties (WAL replay, atomicity, serializability)
and zero-hardcoding policy/timezone derivation from data files.
"""

from __future__ import annotations

import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import DEFAULT_DATA_DIR, create_app


def test_policy_and_timezone_are_derived_from_data_not_hardcoded(tmp_path: Path) -> None:
    custom_data = tmp_path / "data"
    shutil.copytree(DEFAULT_DATA_DIR, custom_data)

    # Change timezone in meta.json to UTC and alter reschedule/blackout rules in faqs.json.
    meta_path = custom_data / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["now"] = "2026-12-21T04:30:00Z"
    meta["timezone"] = "UTC"
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    faqs_path = custom_data / "faqs.json"
    faqs = json.loads(faqs_path.read_text(encoding="utf-8"))
    for faq in faqs:
        if faq["faq_id"] == "F017":
            faq["answer"] = (
                "Sessions can be rescheduled with at least 48 hours' notice. "
                "Each student can reschedule up to 1 sessions a month."
            )
        elif faq["faq_id"] == "F016":
            faq["answer"] = "There are no sessions from 24 December to 26 December."
    faqs_path.write_text(json.dumps(faqs), encoding="utf-8")

    app = create_app(data_dir=custom_data, actions_log_path=tmp_path / "actions_log.jsonl")
    with TestClient(app) as client:
        # GET /tools reflects the new derived policy and timezone dynamically.
        tools = {t["name"]: t for t in client.get("/tools").json()["tools"]}
        assert "UTC" in tools["list_sessions"]["description"]
        assert "48 hours" in tools["reschedule_session"]["description"]
        assert "max 1 reschedules" in tools["reschedule_session"]["description"]
        assert "24 December to 26 December" in tools["reschedule_session"]["description"]

        # S001 is ~32h away -> allowed under 12h policy, but REFUSED under derived 48h policy.
        refused_notice = client.post(
            "/tools/reschedule_session",
            json={
                "caller_id": "ST001",
                "role": "teen",
                "args": {"session_id": "S001", "new_datetime": "2026-12-28T12:00:00Z"},
            },
        ).json()
        assert refused_notice["ok"] is False
        assert "48 hours" in refused_notice["error"]["message"]

        # Dec 25 is now blocked by the updated blackout window.
        refused_blackout = client.post(
            "/tools/reschedule_session",
            json={
                "caller_id": "P014",
                "role": "parent",
                "args": {"session_id": "S005", "new_datetime": "2026-12-25T12:00:00Z"},
            },
        ).json()
        assert refused_blackout["ok"] is False
        assert "24 December to 26 December" in refused_blackout["error"]["message"]

        # Dec 31 is NO LONGER blocked, and 1st reschedule succeeds in UTC format (+00:00).
        first = client.post(
            "/tools/reschedule_session",
            json={
                "caller_id": "P014",
                "role": "parent",
                "args": {"session_id": "S005", "new_datetime": "2026-12-31T12:00:00Z"},
            },
        ).json()
        assert first["ok"] is True
        assert first["data"]["session"]["start"] == "2026-12-31T12:00:00+00:00"

        # 2nd reschedule is blocked by derived 1/month limit.
        second = client.post(
            "/tools/reschedule_session",
            json={
                "caller_id": "P014",
                "role": "parent",
                "args": {"session_id": "S005", "new_datetime": "2027-01-02T12:00:00Z"},
            },
        ).json()
        assert second["ok"] is False
        assert "up to 1 sessions per month" in second["error"]["message"]


def test_wal_replay_recovers_state_and_ignores_torn_tail_line(tmp_path: Path) -> None:
    log_path = tmp_path / "actions_log.jsonl"

    app1 = create_app(data_dir=DEFAULT_DATA_DIR, actions_log_path=log_path)
    with TestClient(app1) as c1:
        assert c1.post(
            "/tools/reschedule_session",
            json={
                "caller_id": "P014",
                "role": "parent",
                "args": {"session_id": "S005", "new_datetime": "2026-12-28T17:30:00+05:30"},
            },
        ).json()["ok"] is True
        assert c1.post(
            "/tools/escalate_to_coach",
            json={
                "caller_id": "P009",
                "role": "parent",
                "args": {"student_id": "ST009", "reason": "other", "summary": "Call back."},
            },
        ).json()["data"]["task"]["task_id"] == "T-0001"
        assert c1.post(
            "/tools/log_feedback",
            json={
                "caller_id": "ST010",
                "role": "teen",
                "args": {"student_id": "ST010", "text": "Helpful session."},
            },
        ).json()["data"]["feedback"]["feedback_id"] == "FB-0001"

    # Verify WAL contains monotonic seq and idempotency_key on each line.
    lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert [entry["seq"] for entry in lines] == [1, 2, 3]
    assert all(isinstance(entry["idempotency_key"], str) and len(entry["idempotency_key"]) == 16 for entry in lines)

    # Simulate a power-loss torn write at the tail of the WAL.
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write('{"seq": 4, "tool": "log_feedback", "truncated\n')

    # Restart a fresh app instance against the same WAL -> all committed state recovers.
    app2 = create_app(data_dir=DEFAULT_DATA_DIR, actions_log_path=log_path)
    with TestClient(app2) as c2:
        sessions = c2.post(
            "/tools/list_sessions",
            json={"caller_id": "P014", "role": "parent", "args": {"student_id": "ST014", "status": "upcoming"}},
        ).json()["data"]["sessions"]
        s005 = next(s for s in sessions if s["session_id"] == "S005")
        assert s005["start"] == "2026-12-28T17:30:00+05:30"

        # Counters continue monotonically without colliding with pre-crash IDs.
        next_task = c2.post(
            "/tools/escalate_to_coach",
            json={
                "caller_id": "P009",
                "role": "parent",
                "args": {"student_id": "ST009", "reason": "other", "summary": "Follow-up."},
            },
        ).json()
        assert next_task["data"]["task"]["task_id"] == "T-0002"

        next_fb = c2.post(
            "/tools/log_feedback",
            json={
                "caller_id": "ST010",
                "role": "teen",
                "args": {"student_id": "ST010", "text": "Second note."},
            },
        ).json()
        assert next_fb["data"]["feedback"]["feedback_id"] == "FB-0002"

        # ST014 already used 1 reschedule before crash -> only 2 more allowed in the same month.
        for dt in ("2026-12-22T15:00:00+05:30", "2026-12-23T15:00:00+05:30"):
            assert c2.post(
                "/tools/reschedule_session",
                json={"caller_id": "P014", "role": "parent", "args": {"session_id": "S005", "new_datetime": dt}},
            ).json()["ok"] is True
        fourth = c2.post(
            "/tools/reschedule_session",
            json={
                "caller_id": "P014",
                "role": "parent",
                "args": {"session_id": "S005", "new_datetime": "2026-12-24T15:00:00+05:30"},
            },
        ).json()
        assert fourth["ok"] is False


def test_wal_write_failure_leaves_zero_partial_in_memory_state(
    tmp_path: Path, monkeypatch
) -> None:
    app = create_app(data_dir=DEFAULT_DATA_DIR, actions_log_path=tmp_path / "actions_log.jsonl")
    store = app.state.store

    def fail_wal(_record):
        raise OSError("Simulated disk full")

    monkeypatch.setattr(store, "write_wal_action", fail_wal)

    with TestClient(app) as client:
        res = client.post(
            "/tools/reschedule_session",
            json={
                "caller_id": "P014",
                "role": "parent",
                "args": {"session_id": "S005", "new_datetime": "2026-12-28T17:30:00+05:30"},
            },
        ).json()
        assert res["ok"] is False

        # Session start and monthly quota must be completely untouched.
        assert store.sessions_by_id["S005"]["start"] == "2026-12-29T16:30:00+05:30"
        assert store.reschedule_counts == {}

        esc = client.post(
            "/tools/escalate_to_coach",
            json={
                "caller_id": "P009",
                "role": "parent",
                "args": {"student_id": "ST009", "reason": "other", "summary": "Disk full test."},
            },
        ).json()
        assert esc["ok"] is False
        assert store.task_counter == 0


def test_concurrent_reschedules_prevent_mentor_write_skew(tmp_path: Path) -> None:
    """Two concurrent callers competing for mentor M01's same slot: exactly one wins."""
    app = create_app(data_dir=DEFAULT_DATA_DIR, actions_log_path=tmp_path / "actions_log.jsonl")
    target_slot = "2026-12-27T18:30:00+05:30"

    def book(caller_id: str, role: str, session_id: str) -> bool:
        with TestClient(app) as c:
            resp = c.post(
                "/tools/reschedule_session",
                json={
                    "caller_id": caller_id,
                    "role": role,
                    "args": {"session_id": session_id, "new_datetime": target_slot},
                },
            ).json()
            return resp["ok"]

    # Both S001 (ST001) and S002 (ST005) belong to mentor M01 (Karan Oberoi).
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(book, "ST001", "teen", "S001")
        f2 = pool.submit(book, "P004", "parent", "S002")
        outcomes = [f1.result(), f2.result()]

    assert sorted(outcomes) == [False, True]


def test_wal_replay_deduplicates_duplicate_idempotency_keys(tmp_path: Path) -> None:
    log_path = tmp_path / "actions_log.jsonl"
    app1 = create_app(data_dir=DEFAULT_DATA_DIR, actions_log_path=log_path)
    with TestClient(app1) as c1:
        assert c1.post(
            "/tools/reschedule_session",
            json={
                "caller_id": "P014",
                "role": "parent",
                "args": {"session_id": "S005", "new_datetime": "2026-12-28T17:30:00+05:30"},
            },
        ).json()["ok"] is True

    # Duplicate the committed WAL line twice to simulate replay/re-delivery.
    original_line = log_path.read_text(encoding="utf-8").splitlines()[0]
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(original_line + "\n")
        fh.write(original_line + "\n")

    app2 = create_app(data_dir=DEFAULT_DATA_DIR, actions_log_path=log_path)
    with TestClient(app2) as c2:
        assert c2.app.state.store.reschedule_counts[("ST014", 2026, 12)] == 1


def test_blackout_name_is_derived_from_faq_question(tmp_path: Path) -> None:
    custom_data = tmp_path / "data"
    shutil.copytree(DEFAULT_DATA_DIR, custom_data)

    faqs_path = custom_data / "faqs.json"
    faqs = json.loads(faqs_path.read_text(encoding="utf-8"))
    for faq in faqs:
        if faq["faq_id"] == "F016":
            faq["question"] = "Is there a summer break?"
            faq["answer"] = "There are no sessions from 24 December to 26 December."
    faqs_path.write_text(json.dumps(faqs), encoding="utf-8")

    app = create_app(data_dir=custom_data, actions_log_path=tmp_path / "actions_log.jsonl")
    with TestClient(app) as client:
        refused = client.post(
            "/tools/reschedule_session",
            json={
                "caller_id": "P014",
                "role": "parent",
                "args": {"session_id": "S005", "new_datetime": "2026-12-25T17:00:00+05:30"},
            },
        ).json()
        assert refused["ok"] is False
        msg = refused["error"]["message"].lower()
        assert "summer break" in msg
        assert "winter break" not in msg


def test_default_log_path_uses_tmp_on_vercel(monkeypatch) -> None:
    from app.main import BASE_DIR, _resolve_default_log_path

    monkeypatch.delenv("ALCOVIA_ACTIONS_LOG", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)
    assert _resolve_default_log_path() == BASE_DIR / "actions_log.jsonl"

    monkeypatch.setenv("VERCEL", "1")
    assert _resolve_default_log_path() == Path("/tmp/actions_log.jsonl")

    monkeypatch.setenv("ALCOVIA_ACTIONS_LOG", "/custom/path.jsonl")
    assert _resolve_default_log_path() == Path("/custom/path.jsonl")
