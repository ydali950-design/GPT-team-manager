"""Owners and explicit deletions stay consistent across the two local pools."""
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src import team_bridge as bridge, webapp
from src.config import load_settings
from src.db import AccountDB, account_id_for_email, seat_cred_id
from src.matrix_engine import MatrixEngine
from teamctl import config as team_config


@pytest.fixture
def pools(tmp_path, monkeypatch):
    monkeypatch.setenv("MOTHER_PROFILES", "")
    settings = load_settings(tmp_path)
    monkeypatch.setattr(team_config, "CONFIG_DIR", settings.config_dir)
    monkeypatch.setattr(team_config, "CONFIG_FILE", settings.config_json_path)
    settings.env_path.write_text("AUTO_MANAGE_ENABLED=0\nMOTHER_PROFILES=main,other\n", encoding="utf-8")
    profiles = {
        "main": {"email": "main@example.test", "account_id": "space-a", "authorization": "Bearer main-token", "protected": False},
        "other": {"email": "other@example.test", "account_id": "space-b", "authorization": "Bearer other-token", "protected": False},
    }
    team_config.save_all({"active": "main", "accounts": profiles})
    db = AccountDB(settings.db_path)
    emails = ["main", "peer", "other", "member", "deactivated", "deleted", "running", "locked"]
    db.import_lines("\n".join(f"{name}@example.test----{name}-password----JBSWY3DPEHPK3PXP" for name in emails))
    for name in emails:
        db.update_fields(account_id_for_email(f"{name}@example.test"), web_access_token=f"{name}-token", login_ok=1)
    members = [
        {"email": f"{name}@example.test", "user_id": f"user-{name}", "role": "account-owner"}
        for name in ("main", "peer")
    ]
    snapshot = {
        "profile": "main", "email": "main@example.test", "account_id": "space-a",
        "plan_type": "team", "members": members, "invites": [], "seats_used": 2,
        "seats_entitled": 5, "pending_invites": 0, "token_status": "valid", "synced_at": "old",
    }
    db.upsert_mother_snapshot(snapshot)
    app = webapp.create_app(settings, db=db, start_auto_manager=False, start_proxy_chain=False)
    yield SimpleNamespace(settings=settings, db=db, client=app.test_client(), snapshot=snapshot, profiles=profiles)
    db.close()


def workspace_reads(pools):
    return patch.object(bridge, "_read_workspace_snapshot", return_value=(
        {"in_use": len(pools.snapshot["members"]), "entitled": 5}, pools.snapshot["members"], [],
    ))


def test_workspace_sync_registers_and_authenticates_local_owners_in_one_click(pools):
    p = pools
    with workspace_reads(p), patch.object(webapp, "sync_mother_snapshot", wraps=bridge.sync_mother_snapshot) as sync:
        result = p.client.post("/api/mothers/sync", json={"account_id": "space-a", "dedup_workspaces": False}).get_json()
    assert result["ok"], result
    entries = [m for m in result["mothers"] if m["account_id"] == "space-a"]
    assert {m["email"] for m in entries} == {"main@example.test", "peer@example.test"}
    assert all(m["token_status"] == "valid" and m["synced_at"] != "old" for m in entries)
    assert {call.args[0] for call in sync.call_args_list} == {m["profile"] for m in entries}
    config = team_config.load_all()["accounts"]
    peer = next(m for m in entries if m["email"] == "peer@example.test")
    assert config[peer["profile"]]["authorization"] == "Bearer peer-token"
    assert config[peer["profile"]]["password"] == "peer-password"
    assert peer["profile"] in p.settings.mother_profiles()
    assert config["other"] == p.profiles["other"]
    state = p.client.get("/api/state").get_json()
    space = next(w for w in state["workspaces"] if w["account_id"] == "space-a")
    assert space["mother_count"] == 2 and space["online_count"] == 2
    assert len({m["profile"] for m in state["mothers"]}) == 3
    with workspace_reads(p):
        p.client.post("/api/mothers/sync", json={"account_id": "space-a", "dedup_workspaces": False})
    assert len(team_config.load_all()["accounts"]) == 3


def test_registration_requires_live_owner_and_local_account_and_respects_deletions(pools):
    p = pools
    p.db.delete_accounts([account_id_for_email("deleted@example.test")])
    p.db.upsert_seat_credential("locked@example.test", "space-a")
    p.db.delete_seat_credentials([seat_cred_id("locked@example.test", "space-a")])
    p.snapshot["members"] += [
        {"email": "member@example.test", "role": "standard-user"},
        {"email": "deactivated@example.test", "role": "account-owner", "status": "deactivated"},
        {"email": "remote-only@example.test", "role": "account-owner"},
        {"email": "deleted@example.test", "role": "account-owner"},
        {"email": "locked@example.test", "role": "account-owner"},
    ]
    with workspace_reads(p):
        bridge.sync_mother_snapshot("main", p.settings, p.db, _relogin_on_401=False)
    config = team_config.load_all()["accounts"]
    assert {v["email"] for v in config.values()} == {"main@example.test", "peer@example.test", "other@example.test"}
    assert p.db.get_account_by_email("remote-only@example.test") is None


def test_registration_preserves_existing_flags_credentials_and_other_memberships(pools):
    p = pools
    config = team_config.load_all()
    config["accounts"]["peer-b"] = {"email": "peer@example.test", "account_id": "space-b", "authorization": "Bearer keep", "protected": True, "enabled": False}
    team_config.save_all(config)
    p.db.update_fields(account_id_for_email("peer@example.test"), discovered_workspaces='["space-b","space-a"]', team_account_id="space-b")
    before = p.db.get_account_by_email("peer@example.test", include_secrets=True, include_logs=False)
    with workspace_reads(p):
        bridge.sync_mother_snapshot("main", p.settings, p.db, _relogin_on_401=False)
    after_config = team_config.load_all()["accounts"]
    assert after_config["peer-b"] == config["accounts"]["peer-b"]
    assert sum(m.get("email") == "peer@example.test" for m in after_config.values()) == 2
    assert p.db.get_account_by_email("peer@example.test", include_secrets=True, include_logs=False) == before


def test_failed_workspace_read_does_not_register_from_stale_members(pools):
    with patch.object(bridge, "_read_workspace_snapshot", side_effect=RuntimeError("read failed")):
        result = pools.client.post("/api/mothers/sync", json={"account_id": "space-a", "dedup_workspaces": False}).get_json()
    assert not result["ok"]
    assert team_config.load_all()["accounts"] == pools.profiles


def test_existing_same_workspace_entry_keeps_its_credentials_and_flags(pools):
    config = team_config.load_all()
    config["accounts"]["peer-existing"] = {
        "email": "peer@example.test", "account_id": "space-a",
        "authorization": "Bearer explicitly-configured", "protected": True, "enabled": False,
    }
    team_config.save_all(config)
    with workspace_reads(pools):
        bridge.sync_mother_snapshot("main", pools.settings, pools.db, _relogin_on_401=False)
    assert team_config.load_all() == config


def test_single_entry_sync_registers_peers_without_expanding_authentication_scope(pools):
    with workspace_reads(pools), patch.object(webapp, "sync_mother_snapshot", wraps=bridge.sync_mother_snapshot) as sync:
        result = pools.client.post("/api/mothers/sync", json={"profile": "main"}).get_json()
    assert result["ok"]
    assert [call.args[0] for call in sync.call_args_list] == ["main"]
    peer = next(m for m in result["mothers"] if m["email"] == "peer@example.test")
    assert not peer.get("synced_at") and not peer.get("token_status")


def test_new_owner_auth_failure_is_reported_without_false_online_status(pools):
    def read(client, _router):
        if client.profile["email"] == "peer@example.test":
            raise RuntimeError("peer credential rejected")
        return {"in_use": 2, "entitled": 5}, pools.snapshot["members"], []
    with patch.object(bridge, "_read_workspace_snapshot", side_effect=read):
        result = pools.client.post("/api/mothers/sync", json={"account_id": "space-a", "dedup_workspaces": False}).get_json()
    assert not result["ok"] and "peer credential rejected" in result["errors"][0]
    peer = next(m for m in result["mothers"] if m["email"] == "peer@example.test")
    assert peer["token_status"] == "error"


def test_workspace_delete_removes_same_identity_from_both_pools_and_cannot_reappear(pools):
    p = pools
    config = team_config.load_all()
    config["accounts"]["main-second"] = {**config["accounts"]["main"], "account_id": "space-b"}
    team_config.save_all(config)
    p.db.upsert_mother_snapshot({**p.snapshot, "profile": "main-second", "account_id": "space-b"})
    p.db.upsert_seat_credential("main@example.test", "space-a")
    p.db.upsert_seat_credential("main@example.test", "space-b")
    p.db.append_log(account_id_for_email("main@example.test"), "delete this account log")
    stale_account = p.db.get_account_by_email("main@example.test", include_secrets=True)
    result = p.client.post("/api/mothers/batch", json={"action": "delete", "profiles": ["main"]}).get_json()
    assert set(result["deleted"]) == {"main", "main-second"}
    assert p.db.get_account_by_email("main@example.test") is None
    assert p.db.list_seat_credentials(email="main@example.test") == []
    assert p.db.get_account_logs(account_id_for_email("main@example.test")) == []
    assert p.db.is_locally_deleted("main@example.test")
    assert team_config.load_all()["accounts"] == {"other": config["accounts"]["other"]}
    assert "main" not in p.settings.mother_profiles()
    assert p.db.list_mother_snapshots() == []
    p.db.migrate_legacy_mothers_to_unified(config["accounts"])
    bridge.auto_group_discovered_workspaces(stale_account, [{"account_id": "space-a", "role": "account-owner"}], p.settings, p.db)
    MatrixEngine(p.settings, p.db).sync_workspace_members_to_matrix()
    assert p.db.get_account_by_email("main@example.test") is None
    assert p.db.list_seat_credentials(email="main@example.test") == []
    assert all(m["email"] != "main@example.test" for m in team_config.load_all()["accounts"].values())
    state = p.client.get("/api/state").get_json()
    assert all(a["email"] != "main@example.test" for a in state["accounts"])


@pytest.mark.parametrize("guard", ["running", "account-protected", "peer-protected"])
def test_workspace_delete_respects_running_and_protected_accounts(pools, guard):
    p = pools
    if guard == "running":
        p.db.update_fields(account_id_for_email("main@example.test"), status="running")
    elif guard == "account-protected":
        p.db.update_fields(account_id_for_email("main@example.test"), is_protected=1)
    else:
        config = team_config.load_all()
        config["accounts"]["protected-peer"] = {**config["accounts"]["main"], "account_id": "space-b", "protected": True}
        team_config.save_all(config)
    before = deepcopy(team_config.load_all())
    result = p.client.post("/api/mothers/batch", json={"action": "delete", "profiles": ["main"]}).get_json()
    assert result["deleted"] == []
    assert p.db.get_account_by_email("main@example.test") is not None
    assert team_config.load_all() == before
    assert not p.db.is_locally_deleted("main@example.test")


def test_empty_delete_selection_cannot_delete_all_entries(pools):
    before = deepcopy(team_config.load_all())
    response = pools.client.post("/api/mothers/batch", json={"action": "delete", "profiles": []})
    assert response.status_code == 400
    assert team_config.load_all() == before


def test_database_delete_failure_preserves_profiles_and_snapshots(pools):
    before = deepcopy(team_config.load_all())
    pools.db._conn().execute("CREATE TRIGGER refuse_pool_delete BEFORE DELETE ON child_accounts BEGIN SELECT RAISE(ABORT, 'blocked'); END")
    pools.db._conn().commit()
    with pytest.raises(Exception, match="blocked"):
        bridge.delete_mothers(["main"], pools.settings, pools.db, delete_account=True)
    assert team_config.load_all() == before
    assert pools.db.get_account_by_email("main@example.test") is not None
    assert not pools.db.is_locally_deleted("main@example.test")
    assert len(pools.db.list_mother_snapshots()) == 1


def test_account_delete_removes_all_own_entries_and_preserves_other_members(pools):
    p = pools
    config = team_config.load_all()
    config["accounts"]["main-second"] = {**config["accounts"]["main"], "account_id": "space-b"}
    config["accounts"]["peer"] = {**config["accounts"]["main"], "email": "peer@example.test"}
    team_config.save_all(config)
    p.settings.update_env({"MOTHER_PROFILES": "main,main-second,peer,other"})
    for profile in ["main-second", "peer"]:
        p.db.upsert_mother_snapshot({**p.snapshot, **config["accounts"][profile], "profile": profile})
    for wid in ["space-a", "space-b"]:
        p.db.upsert_seat_credential("main@example.test", wid)
    p.db.append_log(account_id_for_email("main@example.test"), "removed log")
    peer_before = next(s for s in p.db.list_mother_snapshots() if s["profile"] == "peer")
    stale_account = p.db.get_account_by_email("main@example.test", include_secrets=True)
    aid = stale_account["id"]
    with patch.object(bridge, "_read_workspace_snapshot") as upstream:
        response = p.client.post("/api/accounts/delete", json={"ids": [aid]})
        upstream.assert_not_called()
    result = response.get_json()
    assert response.status_code == 200 and result["deleted"] == 1
    assert result["deleted_ids"] == [aid]
    assert set(result["deleted_profiles"]) == {"main", "main-second"}
    assert p.db.get_account(aid) is None
    assert p.db.list_seat_credentials(email="main@example.test") == []
    assert p.db.get_account_logs(aid) == []
    assert p.db.is_locally_deleted("main@example.test")
    remaining = {k: v for k, v in config["accounts"].items() if k in {"peer", "other"}}
    assert team_config.load_all()["accounts"] == remaining
    assert team_config.load_all()["active"] in remaining
    assert p.settings.mother_profiles() == ["peer", "other"]
    assert p.db.list_mother_snapshots() == [peer_before]
    p.db.migrate_legacy_mothers_to_unified(config["accounts"])
    bridge.auto_group_discovered_workspaces(stale_account, [{"account_id": "space-a", "role": "account-owner"}], p.settings, p.db)
    MatrixEngine(p.settings, p.db).sync_workspace_members_to_matrix()
    assert p.db.get_account(aid) is None
    assert team_config.load_all()["accounts"] == remaining
    state = p.client.get("/api/state").get_json()
    assert all(a["id"] != aid for a in state["accounts"])
    assert {m["profile"] for m in state["mothers"]} == {"peer", "other"}


@pytest.mark.parametrize("guard", ["running", "account-protected", "peer-protected"])
def test_account_delete_skips_guarded_identity_in_both_pools(pools, guard):
    p = pools
    aid = account_id_for_email("main@example.test")
    if guard == "running":
        p.db.update_fields(aid, status="running")
    elif guard == "account-protected":
        p.db.update_fields(aid, is_protected=1)
    else:
        config = team_config.load_all()
        config["accounts"]["locked-copy"] = {**config["accounts"]["main"], "protected": True}
        team_config.save_all(config)
    before = deepcopy(team_config.load_all())
    snapshots = p.db.list_mother_snapshots()
    result = p.client.post("/api/accounts/delete", json={"ids": [aid]}).get_json()
    assert result["deleted"] == 0
    assert result["skipped_running"] == (1 if guard == "running" else 0)
    assert result["skipped_protected"] == (0 if guard == "running" else 1)
    assert p.db.get_account(aid) is not None
    assert team_config.load_all() == before
    assert p.db.list_mother_snapshots() == snapshots
    assert not p.db.is_locally_deleted("main@example.test")


def test_account_batch_delete_counts_unique_existing_accounts_and_keeps_running(pools):
    p = pools
    ids = [account_id_for_email(f"{name}@example.test") for name in ["main", "member", "running"]]
    p.db.update_fields(ids[2], status="running")
    result = p.client.post("/api/accounts/delete", json={"ids": ids + [ids[0], "missing"]}).get_json()
    assert result["deleted"] == 2
    assert set(result["deleted_ids"]) == set(ids[:2])
    assert result["deleted_profiles"] == ["main"]
    assert result["skipped_running"] == 1
    assert result["skipped_protected"] == 0
    assert p.db.get_account(ids[2]) is not None
    assert set(team_config.load_all()["accounts"]) == {"other"}


def test_account_delete_empty_selection_and_database_failure_preserve_both_pools(pools):
    p = pools
    before = deepcopy(team_config.load_all())
    assert p.client.post("/api/accounts/delete", json={"ids": []}).status_code == 400
    p.db._conn().execute("CREATE TRIGGER refuse_reverse_delete BEFORE DELETE ON child_accounts BEGIN SELECT RAISE(ABORT, 'blocked'); END")
    p.db._conn().commit()
    response = p.client.post("/api/accounts/delete", json={"ids": [account_id_for_email("main@example.test")]})
    assert response.status_code == 500
    assert team_config.load_all() == before
    assert p.db.get_account_by_email("main@example.test") is not None
    assert not p.db.is_locally_deleted("main@example.test")
    assert len(p.db.list_mother_snapshots()) == 1


def test_account_delete_resolves_snapshot_email_and_cleans_only_orphaned_own_snapshot(pools):
    p = pools
    config = team_config.load_all()
    config["accounts"]["main"].pop("email")
    team_config.save_all(config)
    p.db.upsert_mother_snapshot({**p.snapshot, "profile": "orphan"})
    p.db.upsert_mother_snapshot({**p.snapshot, "profile": "other"})
    other_before = next(s for s in p.db.list_mother_snapshots() if s["profile"] == "other")
    result = p.client.post("/api/accounts/delete", json={"ids": [account_id_for_email("main@example.test")]}).get_json()
    assert result["deleted"] == 1 and result["deleted_profiles"] == ["main"]
    assert set(team_config.load_all()["accounts"]) == {"other"}
    assert p.db.list_mother_snapshots() == [other_before]
