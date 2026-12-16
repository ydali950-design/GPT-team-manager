"""Regression tests for persistent SSE and status changes outside SQLite."""
import gzip
import json
import sys
import threading
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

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


def test_management_responses_are_not_cacheable(realtime):
    for client in (realtime.client, realtime.app.test_client()):
        response = client.get("/api/state")
        assert response.headers["Cache-Control"] == "no-store, private"


def _populate_large_workspace_state(realtime):
    profiles = {}
    for i in range(35):
        members = [
            {"user_id": f"user-{i}-{j}", "email": f"member-{i}-{j}@example.test",
             "name": "Workspace member", "role": "account-owner"}
            for j in range(5)
        ]
        for j in range(5):
            profile = f"entry-{i}-{j}"
            profiles[profile] = {"email": members[j]["email"], "account_id": f"workspace-{i}", "protected": False}
            realtime.db.upsert_mother_snapshot({
                **profiles[profile], "profile": profile, "members": members, "invites": [],
                "seats_used": 5, "seats_entitled": 5, "token_status": "valid",
            })
    team_config.save_all({"accounts": profiles})


@pytest.mark.parametrize("accept", ["gzip", "br, gzip;q=0.8", "*"])
def test_large_state_gzip_preserves_data_and_reduces_wire_bytes(realtime, accept):
    _populate_large_workspace_state(realtime)
    plain = realtime.client.get("/api/state")
    compressed = realtime.client.get("/api/state", headers={"Accept-Encoding": accept})
    assert compressed.headers["Content-Encoding"] == "gzip"
    assert "Accept-Encoding" in compressed.vary
    assert compressed.headers["Cache-Control"] == "no-store, private"
    assert compressed.content_length == len(compressed.data)
    assert json.loads(gzip.decompress(compressed.data)) == plain.get_json()
    assert len(compressed.data) < len(plain.data) / 5


@pytest.mark.parametrize("accept", ["", "identity", "gzip;q=0, *;q=1"])
def test_state_respects_clients_that_do_not_accept_gzip(realtime, accept):
    response = realtime.client.get("/api/state", headers={"Accept-Encoding": accept})
    assert "Content-Encoding" not in response.headers
    assert "Accept-Encoding" in response.vary
    assert response.get_json()["ok"] is True


def test_gzip_sse_flushes_each_state_and_heartbeat_and_releases_slot(realtime):
    _populate_large_workspace_state(realtime)
    with patch.object(webapp, "_MAX_SSE_CLIENTS", 1):
        response = realtime.client.get("/api/events", headers={"Accept-Encoding": "gzip"}, buffered=False)
        try:
            assert response.headers["Content-Encoding"] == "gzip"
            assert response.headers["X-Accel-Buffering"] == "no"
            assert response.headers["Cache-Control"] == "no-store, private"
            assert "Content-Length" not in response.headers
            decoder = zlib.decompressobj(31)
            first_chunk = next(response.response)
            initial = decoder.decompress(first_chunk)
            assert initial.startswith(b"event: state\n") and initial.endswith(b"\n\n")
            assert len(first_chunk) < len(initial) / 5
            heartbeat = decoder.decompress(next(response.response))
            assert heartbeat.startswith(b"event: ping\n") and heartbeat.endswith(b"\n\n")
            version = realtime.db.notify_change()
            changed = decoder.decompress(next(response.response)).decode()
            assert changed.startswith("event: state\n")
            assert json.loads(changed.split("data: ", 1)[1])["version"] == version
            assert not decoder.eof  # each event is readable while the connection stays open
            assert realtime.client.get("/api/events").status_code == 429
        finally:
            response.close()
        replacement = realtime.client.get("/api/events", buffered=False)
        try:
            assert replacement.status_code == 200
        finally:
            replacement.close()


def test_gzip_sse_head_and_disconnected_client_do_not_hold_slots(realtime):
    with patch.object(webapp, "_MAX_SSE_CLIENTS", 1):
        head = realtime.client.head("/api/events", headers={"Accept-Encoding": "gzip"})
        head.close()
        response = realtime.client.get(
            "/api/events", headers={"Accept-Encoding": "gzip"}, buffered=False,
            environ_overrides={"waitress.client_disconnected": lambda: True},
        )
        try:
            decoder = zlib.decompressobj(31)
            assert decoder.decompress(next(response.response)).startswith(b"event: state\n")
            for chunk in response.response:
                decoder.decompress(chunk)
            assert decoder.eof
        finally:
            response.close()
        replacement = realtime.client.get("/api/events", buffered=False)
        try:
            assert replacement.status_code == 200
        finally:
            replacement.close()


def test_gzip_does_not_compress_authentication_errors_or_unrelated_routes(realtime):
    for client, path in [(realtime.app.test_client(), "/api/state"), (realtime.client, "/health")]:
        response = client.get(path, headers={"Accept-Encoding": "gzip"})
        assert "Content-Encoding" not in response.headers
        assert response.get_json() is not None


def test_duplicate_sync_rejected_and_lock_released_after_failure(realtime):
    started = threading.Event()
    release = threading.Event()
    def sync(*args, **kwargs):
        assert kwargs["_relogin_on_401"] is False
        started.set()
        assert release.wait(3)
        raise RuntimeError("upstream unavailable")
    def request_sync():
        client = realtime.app.test_client()
        client.post("/login", json={"password": "test-password"})
        return client.post("/api/mothers/sync", json={"profile": "main"})
    with patch.object(webapp, "sync_mother_snapshot", side_effect=sync):
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(request_sync)
            try:
                assert started.wait(3)
                for action in ("sync", "SYNC", " sync "):
                    duplicate = realtime.client.post("/api/mothers/batch", json={"action": action, "profiles": ["main"]})
                    assert duplicate.status_code == 409
            finally:
                release.set()
            assert "upstream unavailable" in first.result().get_json()["errors"][0]
        assert request_sync().status_code == 200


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


@pytest.mark.parametrize("endpoint,body,expected", [
    ("/api/mothers/sync", {"profile": "entry-a"}, ["entry-a"]),
    ("/api/mothers/sync", {"account_id": "workspace-a"}, ["entry-a"]),
    ("/api/mothers/sync", {"account_id": "workspace-a", "dedup_workspaces": False}, ["entry-a", "entry-a-peer"]),
    ("/api/mothers/batch", {"action": "sync", "profiles": ["entry-a"]}, ["entry-a"]),
    ("/api/mothers/sync", {"dedup_workspaces": True}, ["entry-a", "entry-b"]),
])
def test_sync_requests_only_contact_the_requested_targets(realtime, endpoint, body, expected):
    entries = [
        {"profile": "entry-a", "account_id": "workspace-a", "enabled": True, "has_token": True},
        {"profile": "entry-a-peer", "account_id": "workspace-a", "enabled": True, "has_token": True},
        {"profile": "entry-b", "account_id": "workspace-b", "enabled": True, "has_token": True},
    ]
    with patch.object(webapp, "list_configured_mothers", return_value=entries), patch.object(webapp, "sync_mother_snapshot") as sync:
        response = realtime.client.post(endpoint, json=body)
    assert response.status_code == 200 and response.get_json()["ok"] is True
    assert sorted(call.args[0] for call in sync.call_args_list) == expected


@pytest.mark.parametrize("field", ["profile", "account_id"])
@pytest.mark.parametrize("value", ["", "   ", None])
def test_empty_explicit_sync_target_cannot_fall_back_to_sync_all(realtime, field, value):
    with patch.object(webapp, "sync_mother_snapshot") as sync:
        response = realtime.client.post("/api/mothers/sync", json={field: value, "dedup_workspaces": True})
    assert response.status_code == 400
    assert response.get_json()["ok"] is False
    sync.assert_not_called()


def test_workspace_sync_creates_missing_entry_snapshots_and_reports_partial_errors(realtime):
    entries = [
        {"profile": f"entry-{i}", "account_id": "workspace-a", "enabled": True, "has_token": True}
        for i in range(5)
    ] + [{"profile": "unrelated", "account_id": "workspace-b", "enabled": True, "has_token": True}]
    for entry in (entries[0], entries[1], entries[-1]):
        realtime.db.upsert_mother_snapshot({**entry, "token_status": "valid", "synced_at": "old"})
    unrelated_before = next(s for s in realtime.db.list_mother_snapshots() if s["profile"] == "unrelated")

    def sync_entry(profile, settings, store, **kwargs):
        entry = next(e for e in entries if e["profile"] == profile)
        failed = profile == "entry-3"
        store.upsert_mother_snapshot({**entry, "synced_at": "new", "token_status": "error" if failed else "valid", "last_error": "HTTP 401" if failed else ""})
        if failed:
            raise RuntimeError("HTTP 401")

    with patch.object(webapp, "list_configured_mothers", return_value=entries), patch.object(webapp, "sync_mother_snapshot", side_effect=sync_entry) as sync:
        response = realtime.client.post("/api/mothers/sync", json={"account_id": "workspace-a", "dedup_workspaces": False})
    data = response.get_json()
    assert response.status_code == 200 and data["ok"] is False
    assert data["errors"] == ["entry-3: HTTP 401"]
    assert sorted(call.args[0] for call in sync.call_args_list) == [f"entry-{i}" for i in range(5)]
    rows = [m for m in data["mothers"] if m["account_id"] == "workspace-a"]
    assert len(rows) == 5 and all(m["synced_at"] == "new" for m in rows)
    assert [m["profile"] for m in rows if m["token_status"] == "error"] == ["entry-3"]
    assert next(s for s in realtime.db.list_mother_snapshots() if s["profile"] == "unrelated") == unrelated_before


def test_unknown_workspace_cannot_fall_back_to_sync_all(realtime):
    with patch.object(webapp, "sync_mother_snapshot") as sync:
        response = realtime.client.post("/api/mothers/sync", json={"account_id": "missing", "dedup_workspaces": False})
    assert response.status_code == 404
    sync.assert_not_called()
