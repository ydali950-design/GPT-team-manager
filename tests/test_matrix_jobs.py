"""Behavior regressions for standalone seat-fill jobs and cancellation."""
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import webapp
from src.config import load_settings
from src.db import AccountDB
from src.matrix_engine import MatrixEngine
from teamctl import config as team_config


@pytest.fixture
def fill_job(tmp_path, monkeypatch):
    settings = load_settings(tmp_path)
    monkeypatch.setattr(team_config, "CONFIG_DIR", settings.config_dir)
    monkeypatch.setattr(team_config, "CONFIG_FILE", settings.config_json_path)
    settings.config_json_path.write_text(json.dumps({
        "active": "owner", "accounts": {"owner": {
            "email": "owner@example.test", "account_id": "space-a",
            "enabled": True, "authorization": "Bearer test-token",
        }},
    }), encoding="utf-8")
    db = AccountDB(settings.db_path)
    db.import_lines("picked@example.test----password----JBSWY3DPEHPK3PXP\nother@example.test----password----JBSWY3DPEHPK3PXP")
    picked = db.get_account_by_email("picked@example.test")
    snapshot = {
        "profile": "owner", "email": "owner@example.test", "account_id": "space-a",
        "enabled": True, "plan_type": "team", "seats_used": 1, "seats_entitled": 3,
        "pending_invites": 0, "token_status": "valid", "synced_at": "2026-12-16T00:00:00Z",
        "members": [{"user_id": "owner-id", "email": "owner@example.test", "role": "account-owner"}],
        "invites": [],
    }
    db.upsert_mother_snapshot(snapshot)
    join = Mock(return_value={"team_profile": "owner", "team_user_id": "joined-id", "team_role": "account-owner"})
    sync = Mock(return_value={})
    engine = MatrixEngine(settings, db, join_owner_fn=join, sync_mother_fn=sync)
    app = webapp.create_app(settings, db=db, matrix_engine=engine, start_proxy_chain=False, start_auto_manager=False)
    client = app.test_client()
    queued = []
    real_thread = threading.Thread

    class DeferredJob:
        def __init__(self, target):
            self.target = target

        def start(self):
            queued.append(self.target)

    def thread_factory(*args, **kwargs):
        if kwargs.get("name", "").startswith("MatrixRun-"):
            return DeferredJob(kwargs["target"])
        return real_thread(*args, **kwargs)

    monkeypatch.setattr(webapp.threading, "Thread", thread_factory)
    yield SimpleNamespace(
        client=client, db=db, engine=engine, join=join, sync=sync, queued=queued,
        picked=picked, snapshot=snapshot,
    )
    db.close()


def start_fill(job, **kwargs):
    response = job.client.post("/api/matrix/run", json={
        "mode": "fill_seats", "ids": [job.picked["id"]], "concurrency": 1, **kwargs,
    })
    assert response.status_code == 200
    return response.get_json()


def test_fill_restarts_after_stop_and_only_joins_selected_account(fill_job):
    job = fill_job
    assert job.client.post("/api/reconcile/stop").status_code == 200
    assert start_fill(job)["started"]
    job.queued.pop()()
    job.join.assert_called_once()
    assert job.join.call_args.kwargs["child"]["email"] == "picked@example.test"
    seats = job.db.list_seat_credentials(include_secrets=False)
    assert any(s["email"] == "picked@example.test" and s["team_role"] == "account-owner" for s in seats)
    assert not any(s["email"] == "other@example.test" for s in seats)
    assert job.engine.status()["last_error"] == ""


def test_duplicate_start_is_rejected_before_worker_begins(fill_job):
    assert start_fill(fill_job)["started"]
    assert start_fill(fill_job)["busy"]
    assert len(fill_job.queued) == 1
    fill_job.queued.pop()()


def test_stop_after_start_is_not_erased_by_delayed_worker(fill_job):
    job = fill_job
    start_fill(job)
    job.client.post("/api/reconcile/stop")
    job.queued.pop()()
    job.join.assert_not_called()
    job.sync.assert_not_called()
    assert job.engine.status()["phase"] == "stopped"
    assert "停止" in job.engine.status()["last_summary"]
    assert start_fill(job)["started"]
    job.queued.pop()()
    job.join.assert_called_once()


def test_cancel_during_presync_stops_before_promotions_and_joins(fill_job):
    job = fill_job
    job.sync.side_effect = lambda *a, **kw: job.engine.stop()
    with pytest.MonkeyPatch.context() as mp:
        promote = Mock()
        mp.setattr(job.engine, "promote_existing_non_owners", promote)
        result = job.engine.fill_workspace_seats(account_ids=[job.picked["id"]])
    promote.assert_not_called()
    job.join.assert_not_called()
    assert result["attempted"] == 0
    assert result["stopped"] is True


def test_canceled_queued_seats_are_not_counted_as_attempts(fill_job):
    job = fill_job
    def join_then_stop(**kwargs):
        job.engine.stop()
        return {"team_profile": "owner", "team_user_id": "joined-id", "team_role": "account-owner"}
    job.join.side_effect = join_then_stop
    result = job.engine.fill_workspace_seats(concurrency=1)
    assert result["joined"] == result["attempted"] == 1
    assert result["planned"] == 2
    assert result["skipped"] == 1
    assert result["stopped"] is True


def test_fill_failure_is_visible_in_status_and_next_job_can_run(fill_job):
    job = fill_job
    job.join.side_effect = RuntimeError("upstream invitation rejected")
    start_fill(job)
    job.queued.pop()()
    status = job.client.get("/api/state").get_json()["matrix"]
    assert status["active"] is False
    assert "upstream invitation rejected" in status["last_error"]
    assert "0/1" in status["last_summary"]
    job.join.side_effect = None
    assert start_fill(job)["started"]
    job.queued.pop()()
    assert job.engine.status()["last_error"] == ""


@pytest.mark.parametrize("change, expected", [
    ({"seats_used": 3}, "空位"),
    ({"seats_used": 1, "pending_invites": 2}, "待接受邀请"),
])
def test_no_free_seats_explains_why_nothing_was_attempted(fill_job, change, expected):
    job = fill_job
    job.db.upsert_mother_snapshot({**job.snapshot, **change})
    start_fill(job)
    job.queued.pop()()
    job.join.assert_not_called()
    assert expected in job.engine.status()["last_error"]


def test_selected_account_missing_material_is_not_silently_skipped(fill_job):
    job = fill_job
    job.db.update_fields(job.picked["id"], totp_secret="")
    start_fill(job)
    job.queued.pop()()
    job.join.assert_not_called()
    assert "2FA" in job.engine.status()["last_error"]


def test_unexpected_failure_releases_job_reservation(fill_job, monkeypatch):
    job = fill_job
    original_fill = job.engine.fill_workspace_seats
    monkeypatch.setattr(job.engine, "fill_workspace_seats", Mock(side_effect=RuntimeError("database unavailable")))
    start_fill(job)
    job.queued.pop()()
    assert job.engine.status()["phase"] == "error"
    assert "database unavailable" in job.engine.status()["last_error"]
    monkeypatch.setattr(job.engine, "fill_workspace_seats", original_fill)
    assert start_fill(job)["started"]
    job.queued.pop()()
    job.join.assert_called_once()


def test_failed_thread_start_releases_job_reservation(fill_job, monkeypatch):
    job = fill_job
    factory = threading.Thread
    with monkeypatch.context() as mp:
        mp.setattr(webapp.threading, "Thread", Mock(return_value=SimpleNamespace(start=Mock(side_effect=RuntimeError("cannot start thread")))))
        assert job.client.post("/api/matrix/run", json={"mode": "fill_seats"}).status_code == 500
    assert threading.Thread is factory
    assert job.engine.status()["active"] is False
    assert start_fill(job)["started"]
    job.queued.pop()()
    job.join.assert_called_once()
