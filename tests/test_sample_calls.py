"""Verify every example in data/sample_calls.json against the HTTP API."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

SAMPLE_CALLS_PATH = Path(__file__).resolve().parent.parent / "data" / "sample_calls.json"


def test_all_sample_calls_match_expected_responses(client: TestClient) -> None:
    samples = json.loads(SAMPLE_CALLS_PATH.read_text(encoding="utf-8"))
    assert len(samples) == 8

    for sample in samples:
        client.post("/reset")
        resp = client.post(f"/tools/{sample['tool']}", json=sample["request"])
        assert resp.status_code == 200
        body = resp.json()
        expected = sample["response"]

        if sample["tool"] == "search_faqs":
            assert body["ok"] is True
            results = body["data"]["results"]
            assert len(results) >= 1
            assert results[0] == expected["data"]["results"][0]
            assert all(r["faq_id"] not in {"F020", "F021"} for r in results)
        else:
            assert body == expected, f"Mismatch for tool {sample['tool']}"
