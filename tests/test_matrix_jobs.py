"""Behavior regressions for standalone seat-fill jobs and cancellation."""
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import team_bridge, webapp
from src.config import load_settings
from src.db import AccountDB
from src.matrix_engine import MatrixEngine
from teamctl import config as team_config
from teamctl.vendor.oauth_protocol import ProtocolError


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


def test_joined_owner_becomes_entrance_even_when_followup_sync_fails(fill_job):
    job = fill_job
    job.sync.side_effect = RuntimeError("workspace read unavailable")
    assert start_fill(job)["started"]
    job.queued.pop()()
    state = job.client.get("/api/state").get_json()
    entries = [m for m in state["mothers"] if m["email"] == "picked@example.test"]
    assert len(entries) == 1 and entries[0]["account_id"] == "space-a"
    assert not entries[0].get("synced_at")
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


def test_fill_reads_local_capacity_and_only_syncs_after_join(fill_job, monkeypatch):
    job = fill_job
    def after_join(*args, **kwargs):
        job.join.assert_called_once()
    job.sync.side_effect = after_join
    promote = Mock()
    monkeypatch.setattr(job.engine, "promote_existing_non_owners", promote)
    result = job.engine.fill_workspace_seats(account_ids=[job.picked["id"]])
    promote.assert_not_called()
    assert result["joined"] == result["attempted"] == 1
    assert result["errors"] == []
    job.sync.assert_called_once()
    assert job.sync.call_args.args[0] == "owner"


def test_fill_does_not_contact_full_unrelated_workspace(fill_job):
    job = fill_job
    data = team_config.load_all()
    data["accounts"]["unrelated"] = {
        "email": "unrelated@example.test", "account_id": "space-full",
        "enabled": True, "authorization": "Bearer unrelated-token",
    }
    team_config.save_all(data)
    job.db.upsert_mother_snapshot({**job.snapshot, "profile": "unrelated", "account_id": "space-full", "seats_used": 3})
    def sync(profile, *args, **kwargs):
        assert profile == "owner", "full workspace must not be queried"
    job.sync.side_effect = sync
    result = job.engine.fill_workspace_seats(account_ids=[job.picked["id"]])
    assert result["joined"] == 1
    assert result["errors"] == []
    assert [c.args[0] for c in job.sync.call_args_list] == ["owner"]


def test_fill_stored_pending_invites_reduce_planned_seats(fill_job):
    job = fill_job
    job.db.upsert_mother_snapshot({**job.snapshot, "pending_invites": 1})
    result = job.engine.fill_workspace_seats(concurrency=1)
    assert result["planned"] == result["attempted"] == result["joined"] == 1
    job.join.assert_called_once()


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


@pytest.mark.parametrize("login_ok", [0, 1])
def test_manual_discovery_rechecks_selected_rebound_account(fill_job, monkeypatch, login_ok):
    job = fill_job
    aid = job.picked["id"]
    job.db.update_fields(aid, login_ok=login_ok, rebind_ok=1, web_access_token="existing-token")
    other_before = job.db.get_account_by_email("other@example.test")
    def probe(token, **kwargs):
        assert token == "existing-token"
        assert job.db.get_account(aid)["status"] == "running"
        assert "0/1" in job.engine.status()["message"]
        return []
    discover = Mock(side_effect=probe)
    login = Mock()
    rebind = Mock()
    promote = Mock()
    monkeypatch.setattr(job.engine, "_discover_fn", discover)
    monkeypatch.setattr(job.engine, "_login_discover_fn", login)
    monkeypatch.setattr(job.engine, "_rebind_fn", rebind)
    monkeypatch.setattr(job.engine, "promote_existing_non_owners", promote)
    start_fill(job, mode="discover_group", rebind_2fa=False)
    job.queued.pop()()
    discover.assert_called_once()
    login.assert_not_called()
    rebind.assert_not_called()
    promote.assert_not_called()
    job.sync.assert_not_called()
    assert job.db.get_account_by_email("other@example.test") == other_before
    assert "探活 1/1" in job.engine.status()["last_summary"]
    assert job.engine.status()["last_error"] == ""


def test_automatic_discovery_keeps_skip_rule(fill_job, monkeypatch):
    job = fill_job
    job.db.update_fields(job.picked["id"], rebind_ok=1)
    login = Mock()
    monkeypatch.setattr(job.engine, "_login_discover_fn", login)
    result = job.engine.discover_and_group_accounts([job.picked["id"]], rebind_2fa=False)
    assert result["processed"] == 0
    login.assert_not_called()


def test_manual_discovery_401_relogs_once_without_rotating_2fa(fill_job, monkeypatch):
    job = fill_job
    aid = job.picked["id"]
    job.db.update_fields(aid, login_ok=1, rebind_ok=1, web_access_token="old-token")
    discover = Mock(side_effect=ProtocolError("HTTP 401", status=401))
    login = Mock(return_value={"access_token": "fresh-token", "discovered_workspaces": []})
    rebind = Mock()
    monkeypatch.setattr(job.engine, "_discover_fn", discover)
    monkeypatch.setattr(job.engine, "_login_discover_fn", login)
    monkeypatch.setattr(job.engine, "_rebind_fn", rebind)
    start_fill(job, mode="discover_group", rebind_2fa=False)
    job.queued.pop()()
    discover.assert_called_once()
    login.assert_called_once()
    rebind.assert_not_called()
    assert job.db.get_account(aid, include_secrets=True)["web_access_token"] == "fresh-token"
    assert job.engine.status()["last_error"] == ""


@pytest.mark.parametrize("error", [
    ProtocolError("upstream unavailable"),
    ProtocolError("HTTP 403", code="workspace_discovery_http", status=403),
])
def test_manual_discovery_error_visible_and_known_spaces_preserved(fill_job, monkeypatch, error):
    job = fill_job
    aid = job.picked["id"]
    job.db.update_fields(aid, login_ok=1, rebind_ok=1, web_access_token="token", discovered_workspaces='["known-space"]')
    monkeypatch.setattr(job.engine, "_discover_fn", Mock(side_effect=error))
    start_fill(job, mode="discover_group", rebind_2fa=False)
    job.queued.pop()()
    assert str(error) in job.engine.status()["last_error"]
    assert "探活 0/1" in job.engine.status()["last_summary"]
    row = job.db.get_account(aid)
    assert row["status"] == "failed"
    assert row["account_health"] == "healthy"
    assert json.loads(row["discovered_workspaces"]) == ["known-space"]


def test_manual_discovery_syncs_only_discovered_selected_space(fill_job, monkeypatch):
    job = fill_job
    job.db.update_fields(job.picked["id"], login_ok=1, rebind_ok=1, web_access_token="token")
    monkeypatch.setattr(job.engine, "_discover_fn", Mock(return_value=[{
        "account_id": "selected-space", "plan_type": "team", "role": "account-owner",
    }]))
    promote = Mock()
    monkeypatch.setattr(job.engine, "promote_existing_non_owners", promote)
    start_fill(job, mode="discover_group", rebind_2fa=False)
    job.queued.pop()()
    job.sync.assert_called_once()
    profile = team_config.load_profile(job.sync.call_args.args[0])
    assert profile["email"] == job.picked["email"]
    assert profile["account_id"] == "selected-space"
    promote.assert_not_called()
    assert "识别空间 1" in job.engine.status()["last_summary"]
    assert job.db.get_account(job.picked["id"])["stage"] == "已发现工作空间"


@pytest.mark.parametrize("stage", ["有席位待拉满", "已发现工作空间"])
def test_discovery_stage_follows_seat_changes_without_rewriting_history(fill_job, stage):
    job = fill_job
    aid = job.picked["id"]
    job.db.update_fields(aid, status="success", stage=stage, message="登录成功，发现 1 个工作空间")
    job.db.upsert_seat_credential(job.picked["email"], "space-a", seat_status="active", plan_type="team")
    original = job.db.get_account(aid)
    for used, entitled, pending, expected in [
        (5, 5, 0, "空间已满"),
        (2, 5, 1, "有空位待拉满（2）"),
        (1, 5, 4, "待接受邀请（4）"),
        (5, 5, 1, "空间已满"),
        (0, 0, 0, "席位待同步"),
    ]:
        job.db.upsert_mother_snapshot({**job.snapshot, "seats_used": used, "seats_entitled": entitled, "pending_invites": pending})
        version = job.db.version()
        state = job.client.get("/api/state").get_json()
        row = next(a for a in state["accounts"] if a["id"] == aid)
        assert row["stage"] == expected
        assert row["message"] == original["message"]
        assert job.db.get_account(aid) == original
        assert job.db.version() == version
    job.sync.assert_not_called()


@pytest.mark.parametrize("status,stage", [("running", "探活查席位"), ("failed", "失败"), ("success", "完成")])
def test_capacity_display_preserves_other_task_progress(fill_job, status, stage):
    job = fill_job
    job.db.update_fields(job.picked["id"], status=status, stage=stage)
    job.db.upsert_seat_credential(job.picked["email"], "space-a")
    state = job.client.get("/api/state").get_json()
    row = next(a for a in state["accounts"] if a["id"] == job.picked["id"])
    assert (row["status"], row["stage"]) == (status, stage)


def test_discovery_stage_ignores_other_spaces_and_kicked_memberships(fill_job):
    job = fill_job
    job.db.update_fields(job.picked["id"], status="success", stage="有席位待拉满", joined_ok=1, team_account_id="space-a")
    job.db.upsert_seat_credential(job.picked["email"], "space-a", seat_status="kicked")
    state = job.client.get("/api/state").get_json()
    row = next(a for a in state["accounts"] if a["id"] == job.picked["id"])
    assert state["workspace_stats"]["seats_free"] == 2
    assert row["stage"] == "席位待同步"


def test_discovery_stage_requires_current_membership_not_only_a_legacy_workspace_id(fill_job):
    job = fill_job
    job.db.update_fields(job.picked["id"], status="success", stage="有席位待拉满", joined_ok=1, team_account_id="space-a")
    job.db.upsert_mother_snapshot({**job.snapshot, "seats_used": 3})
    state = job.client.get("/api/state").get_json()
    row = next(a for a in state["accounts"] if a["id"] == job.picked["id"])
    assert row["seat_creds"] == []
    assert row["stage"] == "席位待同步"


def test_discovery_stage_waits_for_missing_workspace_capacity(fill_job):
    job = fill_job
    job.db.update_fields(job.picked["id"], status="success", stage="有席位待拉满")
    job.db.upsert_seat_credential(job.picked["email"], "space-a")
    job.db.upsert_seat_credential(job.picked["email"], "not-synced")
    state = job.client.get("/api/state").get_json()
    row = next(a for a in state["accounts"] if a["id"] == job.picked["id"])
    assert row["stage"] == "席位待同步"


def test_manual_discovery_reports_ineligible_selection(fill_job):
    job = fill_job
    job.db.update_fields(job.picked["id"], totp_secret="")
    start_fill(job, mode="discover_group", rebind_2fa=False)
    job.queued.pop()()
    assert "2FA" in job.engine.status()["last_error"]


@pytest.mark.parametrize("status,payload", [(401, {}), (403, {}), (500, {}), (200, None), (200, {}), (200, ValueError("invalid JSON"))])
def test_discovery_http_errors_are_not_empty_workspace_success(monkeypatch, status, payload):
    response = Mock(status_code=status)
    if isinstance(payload, Exception):
        response.json.side_effect = payload
    else:
        response.json.return_value = payload
    session = Mock()
    session.get.return_value = response
    context = Mock()
    context.__enter__ = Mock(return_value=session)
    context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(team_bridge, "_cffi_session", Mock(return_value=context))
    with pytest.raises(ProtocolError) as err:
        team_bridge.discover_account_workspaces("test-token")
    if status != 200:
        assert err.value.status == status


def test_discovery_valid_empty_accounts_is_success(monkeypatch):
    response = Mock(status_code=200)
    response.json.return_value = {"accounts": {}}
    session = Mock()
    session.get.return_value = response
    context = Mock()
    context.__enter__ = Mock(return_value=session)
    context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(team_bridge, "_cffi_session", Mock(return_value=context))
    assert team_bridge.discover_account_workspaces("test-token") == []
