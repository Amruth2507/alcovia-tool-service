"""Shared pytest fixtures for the Alcovia assistant tool service."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import DEFAULT_DATA_DIR, create_app


@pytest.fixture
def log_path(tmp_path: Path) -> Path:
    return tmp_path / "actions_log.jsonl"


@pytest.fixture
def client(log_path: Path) -> TestClient:
    app = create_app(data_dir=DEFAULT_DATA_DIR, actions_log_path=log_path)
    with TestClient(app) as test_client:
        yield test_client
