"""Regression tests for persistent SSE and status changes outside SQLite."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src import webapp
from src.config import Settings
from src.db import AccountDB
from src.scheduler import TeamBatchScheduler
from teamctl import config as team_config


@pytest.fixture
def realtime(tmp_path):
    settings = Settings(tmp_path, tmp_path / "data", tmp_path / "logs", tmp_path / "config")
    for directory in (settings.data_dir, settings.log_dir, settings.config_dir):
        directory.mkdir()
    settings.env_path.write_text("WEBUI_PASSWORD=test-password\nAUTO_MANAGE_ENABLED=0\n", encoding="utf-8")
    db = AccountDB(settings.db_path)
    runner = TeamBatchScheduler(settings, db)
    batch = {"active": False, "completed": 0, "total": 1, "status": "idle"}
    clock = SimpleNamespace(now=0.0)

    def wait_for_change(version, timeout):
        clock.now += timeout
        return db.version()

    def sleep(seconds):
        clock.now += seconds

    with (
        patch.object(team_config, "CONFIG_DIR", settings.config_dir),
        patch.object(team_config, "CONFIG_FILE", settings.config_json_path),
        patch.object(runner, "batch_state", side_effect=lambda: dict(batch)),
        patch.object(db, "wait_for_change", side_effect=wait_for_change),
        patch.object(webapp, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep)),
    ):
        app = webapp.create_app(settings, db=db, scheduler=runner, start_proxy_chain=False, start_auto_manager=False)
        client = app.test_client()
        assert client.post("/login", json={"password": "test-password"}).status_code == 200
        yield SimpleNamespace(client=client, db=db, batch=batch, clock=clock, app=app)
    runner.stop()
    db.close()


def test_stream_stays_open_beyond_previous_deadline(realtime):
    response = realtime.client.get("/api/events", buffered=False)
    try:
        assert b"event: state\n" in next(response.response)
        for _ in range(8):
            assert b"event: ping\n" in next(response.response)
        assert realtime.clock.now >= 80
    finally:
        response.close()


def test_in_memory_progress_is_pushed_without_database_change(realtime):
    response = realtime.client.get("/api/events", buffered=False)
    try:
        next(response.response)
        version = realtime.db.version()
        realtime.batch.update(active=True, status="running", completed=1)
        event = next(response.response).decode()
        assert event.startswith("event: state\n")
        payload = json.loads(event.split("data: ", 1)[1])
        assert payload["batch"]["completed"] == 1
        assert payload["batch"]["active"] is True
        assert realtime.db.version() == version
        assert realtime.clock.now <= 1.1
    finally:
        response.close()


def test_database_changes_still_push_state(realtime):
    response = realtime.client.get("/api/events", buffered=False)
    try:
        next(response.response)
        version = realtime.db.notify_change()
        event = next(response.response).decode()
        assert event.startswith("event: state\n")
        assert json.loads(event.split("data: ", 1)[1])["version"] == version
    finally:
        response.close()


def test_disconnected_stream_releases_subscriber_slot(realtime):
    disconnected = False
    with patch.object(webapp, "_MAX_SSE_CLIENTS", 1):
        response = realtime.client.get(
            "/api/events", buffered=False,
            environ_overrides={"waitress.client_disconnected": lambda: disconnected},
        )
        try:
            next(response.response)
            assert realtime.client.get("/api/events").status_code == 429
            disconnected = True
            with pytest.raises(StopIteration):
                next(response.response)
        finally:
            response.close()
        replacement = realtime.client.get("/api/events", buffered=False)
        try:
            assert replacement.status_code == 200
        finally:
            replacement.close()


def test_stream_still_requires_authentication(realtime):
    assert realtime.app.test_client().get("/api/events").status_code == 401


def test_head_requests_do_not_leak_subscriber_slots(realtime):
    with patch.object(webapp, "_MAX_SSE_CLIENTS", 1):
        for _ in range(3):
            response = realtime.client.head("/api/events")
            try:
                assert response.status_code == 200
            finally:
                response.close()
        stream = realtime.client.get("/api/events", buffered=False)
        try:
            assert stream.status_code == 200
        finally:
            stream.close()
