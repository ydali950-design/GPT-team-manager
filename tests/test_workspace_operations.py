"""Regression coverage for real-time workspace reads and verified invite cleanup."""
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src import team_bridge as bridge
from src.config import Settings
from src.db import AccountDB
from teamctl.api import TeamAPI
from teamctl.client import ApiError, Client
from teamctl.vendor.oauth_protocol import ProtocolError


@pytest.fixture
def workspace(tmp_path):
    settings = Settings(tmp_path, tmp_path / "data", tmp_path / "logs", tmp_path / "config")
    db = AccountDB(settings.db_path)
    profile = {"name": "main", "account_id": "ws-test", "authorization": "Bearer test", "email": "owner@example.com"}
    api = MagicMock()
    client = MagicMock(account_id="ws-test", timeout=40, retries=3, profile=profile)
    client.heal = False
    with patch.object(bridge, "_require_mother_profile", return_value=profile), patch.object(bridge, "Client", return_value=client), patch.object(bridge, "TeamAPI", return_value=api):
        yield SimpleNamespace(settings=settings, db=db, profile=profile, api=api, client=client)
    db.close()


def seed(db, profile="main", account_id="ws-test", **fields):
    db.upsert_mother_snapshot({
        "profile": profile, "account_id": account_id, "email": "owner@example.com",
        "members": [{"email": "owner@example.com", "id": "owner", "role": "account-owner"}],
        "invites": [{"email": "pending@example.com", "id": "invite", "status": "pending"}],
        "pending_invites": 1, "seats_used": 1, "seats_entitled": 5, "token_status": "valid",
        "plan_type": "team", "synced_at": "2026-12-15T00:00:00+00:00", **fields,
    })


def test_clear_waits_for_upstream_and_updates_every_workspace_entry(workspace):
    w = workspace
    for p in ("main", "other-entry"):
        seed(w.db, p)
    seed(w.db, "unrelated", "other-workspace")
    pending = [{"email": "pending@example.com", "id": "invite", "status": "pending"}]
    w.api.invites.side_effect = [pending, pending, []]
    w.api.revoke_invite.return_value = {"success": True}
    with patch.object(bridge.time, "sleep") as sleep:
        result = bridge.mother_clear_pending_invites("main", w.settings, db=w.db)
    assert result["ok"] is True and result["revoked"] == 1
    assert result["pending_invites"] == 0
    sleep.assert_called_once()
    assert w.api.invites.call_count == 3
    for s in w.db.list_mother_snapshots():
        assert s["pending_invites"] == (1 if s["account_id"] == "other-workspace" else 0)
        assert len(s["members"]) == 1 and s["seats_entitled"] == 5
    w.api.seat_report.assert_not_called()


def test_clear_reports_unconfirmed_instead_of_false_success(workspace):
    w = workspace
    seed(w.db)
    pending = [{"email": "pending@example.com", "id": "invite", "status": "pending"}]
    w.api.invites.return_value = pending
    clock = SimpleNamespace(now=0)
    def sleep(seconds):
        clock.now += seconds
    with patch.object(bridge, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep)):
        result = bridge.mother_clear_pending_invites("main", w.settings, db=w.db)
    assert result["ok"] is False and result["revoked"] == 0
    assert "尚未确认" in result["errors"][0]
    assert clock.now == 12
    assert w.db.list_mother_snapshots()[0]["pending_invites"] == 1


def test_clear_handles_partial_failure_and_filters_nonpending(workspace):
    w = workspace
    seed(w.db)
    pending = [{"email": "a@example.com", "id": "a"}, {"email": "b@example.com", "id": "b"}]
    w.api.invites.side_effect = [pending + [{"email": "old@example.com", "status": "revoked"}], [pending[1]]]
    w.api.revoke_invite.side_effect = [{"success": True}, ApiError(403, "denied", "DELETE", "test")]
    result = bridge.mother_clear_pending_invites("main", w.settings, db=w.db)
    assert result["ok"] is False and result["revoked"] == 1 and result["pending_invites"] == 1
    assert "403" in result["errors"][0]
    assert w.api.revoke_invite.call_count == 2


def test_clear_already_empty_refreshes_stale_snapshots(workspace):
    w = workspace
    seed(w.db)
    w.api.invites.return_value = []
    result = bridge.mother_clear_pending_invites("main", w.settings, db=w.db)
    assert result["ok"] is True and result["revoked"] == 0
    assert w.db.list_mother_snapshots()[0]["invites"] == []
    w.api.revoke_invite.assert_not_called()


def test_verification_network_failure_preserves_already_confirmed_results(workspace):
    w = workspace
    seed(w.db)
    invites = [{"email": "a@example.com", "id": "a"}, {"email": "b@example.com", "id": "b"}]
    w.api.invites.side_effect = [invites, [invites[1]], ApiError(503, "unavailable", "GET", "test")]
    with patch.object(bridge.time, "sleep"):
        result = bridge.mother_clear_pending_invites("main", w.settings, db=w.db)
    assert result["ok"] is False and result["revoked"] == 1
    assert result["revoked_emails"] == ["a@example.com"]
    assert w.db.list_mother_snapshots()[0]["invites"] == [invites[1]]
    assert "查询失败" in result["errors"][0]


def test_clear_404_is_only_success_after_verified_absence(workspace):
    w = workspace
    seed(w.db)
    w.api.invites.side_effect = [[{"email": "pending@example.com", "id": "invite"}], []]
    w.api.revoke_invite.side_effect = ApiError(404, {"detail": "Invite not found"}, "DELETE", "test")
    assert bridge.mother_clear_pending_invites("main", w.settings, db=w.db)["revoked"] == 1


def test_revoke_does_not_fall_back_to_unsupported_id_route():
    client = MagicMock(account_id="ws-test")
    client.delete.side_effect = ApiError(404, {"detail": "Invite not found"}, "DELETE", "test")
    with pytest.raises(ApiError):
        TeamAPI(client).revoke_invite(email="pending@example.com", invite_id="invite")
    assert client.delete.call_count == 1
    assert client.delete.call_args.kwargs["json_body"] == {"email_address": "pending@example.com"}


def test_snapshot_reads_overlap_with_independent_sessions_and_bounded_retries():
    barrier = threading.Barrier(3)
    readers = []
    def new_reader(**kwargs):
        reader = SimpleNamespace(profile=kwargs["profile"], session=MagicMock())
        readers.append(reader)
        return reader
    class API:
        def __init__(self, client):
            self.client = client
        def seat_report(self):
            barrier.wait(2)
            return {"entitled": 5}
        def members(self):
            barrier.wait(2)
            return []
        def invites(self):
            barrier.wait(2)
            return []
    owner = SimpleNamespace(profile={"authorization": "test"}, timeout=40, retries=3, heal=False)
    with patch.object(bridge, "Client", side_effect=new_reader), patch.object(bridge, "TeamAPI", API):
        assert bridge._read_workspace_snapshot(owner, None) == ({"entitled": 5}, [], [])
    assert len(readers) == 3 and len({id(r.profile) for r in readers}) == 3
    for reader in readers:
        assert reader.timeout == 12 and reader.retries == 1 and reader.heal is False
        reader.session.close.assert_called_once()


def test_failed_sync_preserves_members_invites_and_capacity(workspace):
    w = workspace
    seed(w.db)
    before = w.db.list_mother_snapshots()[0]
    with patch.object(bridge, "_read_workspace_snapshot", side_effect=ApiError(503, "unavailable", "GET", "test")):
        with pytest.raises(ApiError):
            bridge.sync_mother_snapshot("main", w.settings, w.db)
    after = w.db.list_mother_snapshots()[0]
    assert after["token_status"] == "error"
    for key in ("members", "invites", "seats_used", "seats_entitled", "pending_invites", "synced_at"):
        assert after[key] == before[key]


def test_sync_shares_latest_members_without_overwriting_entry_auth(workspace):
    w = workspace
    seed(w.db, "main")
    seed(w.db, "other-entry", token_status="error", last_error="expired")
    seed(w.db, "unrelated", "other-workspace")
    unrelated_before = next(s for s in w.db.list_mother_snapshots() if s["profile"] == "unrelated")
    with patch.object(bridge, "_read_workspace_snapshot", return_value=({"entitled": 5, "in_use": 1}, [], [])):
        bridge.sync_mother_snapshot("main", w.settings, w.db)
    other = next(s for s in w.db.list_mother_snapshots() if s["profile"] == "other-entry")
    assert other["invites"] == [] and other["pending_invites"] == 0
    assert other["token_status"] == "error" and other["last_error"] == "expired"
    assert next(s for s in w.db.list_mother_snapshots() if s["profile"] == "unrelated") == unrelated_before


def test_workspace_routes_to_healthy_entry_and_uses_healthy_snapshot():
    rows = [
        {"profile": "healthy", "account_id": "ws", "has_token": True, "token_status": "valid", "synced_at": "2026-01-01", "seats_entitled": 5, "seats_used": 2},
        {"profile": "failed", "account_id": "ws", "has_token": True, "token_status": "error", "synced_at": "2026-12-01", "seats_entitled": 0},
    ]
    spaces, stats = bridge.build_workspaces_summary(rows)
    assert spaces[0]["primary_profile"] == "healthy"
    assert stats["seats_free"] == 3


def test_login_failure_does_not_create_an_occupying_invite(workspace):
    w = workspace
    w.api.find_member.return_value = None
    w.api.find_invite.return_value = None
    with patch.object(bridge.authflow, "web_login", side_effect=ProtocolError("login failed", code="test")):
        with pytest.raises(ProtocolError):
            bridge.ensure_child_joined_as_owner(child={"email": "child@example.com", "password": "test", "totp_secret": "test"}, mother_profile="main", settings=w.settings)
    w.api.invite.assert_not_called()


def test_refresh_failure_after_accept_401_still_cleans_up(workspace):
    w = workspace
    w.api.find_member.return_value = None
    w.api.find_invite.return_value = None
    w.api.wait_invite_gone.return_value = True
    with patch.object(bridge, "_is_jwt_expired", return_value=False), patch.object(bridge, "accept_team_invite_as_child", side_effect=ProtocolError("expired", status=401)), patch.object(bridge.authflow, "web_login", side_effect=ProtocolError("login failed")):
        with pytest.raises(ProtocolError):
            bridge.ensure_child_joined_as_owner(child={"email": "child@example.com", "web_access_token": "token", "password": "test", "totp_secret": "test"}, mother_profile="main", settings=w.settings)
    w.api.revoke_invite.assert_called_once_with(email="child@example.com")
    w.api.wait_invite_gone.assert_called_once_with("child@example.com")


def test_zero_retries_is_respected(tmp_path):
    with patch("teamctl.client.config.ensure_dirs"), patch("teamctl.client.config.get_proxy_pool", return_value=[]), patch.object(Client, "_make_session", return_value=(MagicMock(), False)):
        client = Client(profile={"retries": 0})
    assert client.retries == 0


@pytest.mark.parametrize("fail_counts", [False, True])
def test_seat_report_propagates_401_for_central_auth_refresh(fail_counts):
    client = MagicMock(account_id="ws-test")
    error = ApiError(401, "expired", "GET", "test")
    client.get.side_effect = [{"seats_entitled": 5}, error] if fail_counts else [error]
    with pytest.raises(ApiError) as exc:
        TeamAPI(client).seat_report()
    assert exc.value.status == 401


def test_missing_seat_capacity_is_not_saved_as_zero(workspace):
    w = workspace
    seed(w.db)
    w.api.seat_report.return_value = {"_sub_error": 503, "entitled": None, "maximum_seats": None}
    w.api.members.return_value = []
    w.api.invites.return_value = []
    with pytest.raises(ProtocolError) as exc:
        bridge.sync_mother_snapshot("main", w.settings, w.db)
    assert exc.value.code == "workspace_seats_unavailable"
    assert w.db.list_mother_snapshots()[0]["seats_entitled"] == 5


@pytest.mark.parametrize("retries", [0, 1])
def test_successful_auth_refresh_replays_even_on_final_network_attempt(retries):
    session = MagicMock()
    responses = [SimpleNamespace(status_code=500, text="unavailable", headers={})] * retries
    responses += [SimpleNamespace(status_code=401, text="expired", headers={}), SimpleNamespace(status_code=200, text='{"ok":true}', headers={}, json=lambda: {"ok": True})]
    session.request.side_effect = responses
    with patch("teamctl.client.config.ensure_dirs"), patch("teamctl.client.config.get_proxy_pool", return_value=[]), patch.object(Client, "_make_session", return_value=(session, False)):
        client = Client(profile={"retries": retries})
    def heal():
        client._healed = True
        return True
    with patch.object(client, "_try_heal", side_effect=heal), patch.object(client, "_log"), patch("teamctl.client.time.sleep"):
        assert client.get("/test") == {"ok": True}
    assert session.request.call_count == retries + 2
