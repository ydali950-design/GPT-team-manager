"""Kicking an entry switches to a remaining member without resurrecting it."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from src import team_bridge as bridge, webapp
from src.config import load_settings
from src.db import AccountDB, seat_cred_id
from teamctl import config as team_config


@pytest.fixture
def kick_pool(tmp_path, monkeypatch):
    monkeypatch.setenv("MOTHER_PROFILES", "")
    settings = load_settings(tmp_path)
    monkeypatch.setattr(team_config, "CONFIG_DIR", settings.config_dir)
    monkeypatch.setattr(team_config, "CONFIG_FILE", settings.config_json_path)
    settings.env_path.write_text("AUTO_MANAGE_ENABLED=0\nMOTHER_PROFILES=main,peer,backup,main-other\n", encoding="utf-8")
    profiles = {
        name: {"email": f"{email}@example.test", "account_id": wid,
               "authorization": f"Bearer {name}", "protected": False}
        for name, email, wid in (("main", "main", "space-a"), ("peer", "peer", "space-a"),
                                 ("backup", "backup", "space-a"), ("main-other", "main", "space-b"))
    }
    team_config.save_all({"active": "main", "accounts": profiles})
    db = AccountDB(settings.db_path)
    db.import_lines("\n".join(f"{name}@example.test----password----JBSWY3DPEHPK3PXP" for name in ("main", "peer", "backup")))
    members = [{"id": f"user-{name}", "email": f"{name}@example.test", "role": "account-owner"}
               for name in ("main", "peer", "backup")]
    for name, profile in profiles.items():
        db.upsert_mother_snapshot({**profile, "profile": name, "members": deepcopy(members), "invites": [],
                                  "seats_used": 3, "seats_entitled": 5, "pending_invites": 0,
                                  "plan_type": "team", "token_status": "valid", "synced_at": "old"})
        db.upsert_seat_credential(profile["email"], profile["account_id"], seat_status="active")
    api = Mock()
    api.members.side_effect = lambda: deepcopy(members)

    def remove(uid):
        members[:] = [m for m in members if m["id"] != uid]
        return {"success": True, "billing_notice": None, "policy_notice": None}

    api.remove_member.side_effect = remove
    reads = []

    def read(client, router):
        reads.append(client.profile["name"])
        assert client.profile["email"] in {m["email"] for m in members}, "revoked entry used for refresh"
        return {"in_use": len(members), "entitled": 5}, deepcopy(members), []

    app = webapp.create_app(settings, db=db, start_auto_manager=False, start_proxy_chain=False)
    with patch.object(bridge, "TeamAPI", return_value=api), patch.object(bridge, "_read_workspace_snapshot", side_effect=read) as reader:
        yield SimpleNamespace(settings=settings, db=db, client=app.test_client(), api=api, reader=reader,
                              members=members, profiles=profiles, reads=reads, read=read)
    db.close()


def test_self_kick_deletes_only_this_workspace_entry_and_refreshes_with_peer(kick_pool):
    p = kick_pool
    account_before = p.db.get_account_by_email("main@example.test", include_secrets=True, include_logs=False)
    other_before = next(s for s in p.db.list_mother_snapshots() if s["profile"] == "main-other")
    result = p.client.post("/api/mothers/main/kick", json={"target": "user-main"}).get_json()
    assert result["ok"], result
    assert p.reads == ["peer"]
    assert set(team_config.load_all()["accounts"]) == {"peer", "backup", "main-other"}
    assert "main" not in p.settings.mother_profiles()
    assert team_config.load_all()["active"] == "peer"
    assert p.db.get_account_by_email("main@example.test", include_secrets=True, include_logs=False) == account_before
    assert p.db.get_seat_credential(seat_cred_id("main@example.test", "space-a"))["seat_status"] == "kicked"
    assert p.db.get_seat_credential(seat_cred_id("main@example.test", "space-b"))["seat_status"] == "active"
    assert not p.db.is_locally_deleted("main@example.test", "space-a")
    assert next(s for s in p.db.list_mother_snapshots() if s["profile"] == "main-other") == other_before
    entries = [m for m in result["mothers"] if m["account_id"] == "space-a"]
    assert {m["profile"] for m in entries} == {"peer", "backup"}
    assert all(len(m["members"]) == 2 and m["seats_used"] == 2 and m["synced_at"] != "old" for m in entries)
    assert next(w for w in result["workspaces"] if w["account_id"] == "space-a")["primary_profile"] == "peer"
    p.api.remove_member.assert_called_once_with("user-main")


def test_kicking_peer_keeps_operator_and_removes_peer_entry(kick_pool):
    p = kick_pool
    result = p.client.post("/api/mothers/main/kick", json={"target": "peer@example.test"}).get_json()
    assert result["ok"]
    assert p.reads == ["main"]
    assert "peer" not in team_config.load_all()["accounts"]
    assert p.db.get_account_by_email("peer@example.test") is not None


def test_duplicate_disabled_entry_of_removed_identity_is_also_deleted(kick_pool):
    p = kick_pool
    config = team_config.load_all()
    config["accounts"]["main-duplicate"] = {**config["accounts"]["main"], "enabled": False}
    team_config.save_all(config)
    p.db.upsert_mother_snapshot({**p.db.list_mother_snapshots()[0], "profile": "main-duplicate"})
    body = p.client.post("/api/mothers/main/kick", json={"target": "user-main"}).get_json()
    assert body["ok"]
    assert set(team_config.load_all()["accounts"]) == {"peer", "backup", "main-other"}
    assert all(m["profile"] != "main-duplicate" for m in body["mothers"])


@pytest.mark.parametrize("response", [{"success": False}, {}])
def test_unacknowledged_delete_does_not_remove_local_entry(kick_pool, response):
    p = kick_pool
    p.api.remove_member.side_effect = None
    p.api.remove_member.return_value = response
    before = p.db.list_mother_snapshots()
    result = p.client.post("/api/mothers/main/kick", json={"target": "user-main"})
    assert result.status_code == 400
    assert not result.get_json()["ok"]
    assert team_config.load_all()["accounts"] == p.profiles
    assert p.db.list_mother_snapshots() == before
    p.reader.assert_not_called()


def test_remaining_entry_failure_is_reported_with_cleaned_payload(kick_pool):
    p = kick_pool
    p.reader.side_effect = RuntimeError("remaining entry unavailable")
    result = p.client.post("/api/mothers/main/kick", json={"target": "user-main"})
    body = result.get_json()
    assert result.status_code == 400 and not body["ok"]
    assert body["code"] == "member_refresh_failed"
    assert "已踢出" in body["error"] and "remaining entry unavailable" in body["error"]
    assert "main" not in team_config.load_all()["accounts"]
    entries = [m for m in body["mothers"] if m["account_id"] == "space-a"]
    assert all(len(m["members"]) == 2 and m["seats_used"] == 2 for m in entries)
    assert {call.args[0].profile["name"] for call in p.reader.call_args_list} == {"peer", "backup"}
    p.api.remove_member.assert_called_once()


def test_refresh_falls_back_within_workspace(kick_pool):
    p = kick_pool

    def read(client, router):
        if client.profile["name"] == "peer":
            raise RuntimeError("peer denied")
        return p.read(client, router)

    p.reader.side_effect = read
    body = p.client.post("/api/mothers/main/kick", json={"target": "user-main"}).get_json()
    assert body["ok"]
    assert p.reads == ["backup"]
    assert next(w for w in body["workspaces"] if w["account_id"] == "space-a")["primary_profile"] == "backup"


def test_stale_members_cannot_recreate_removed_entry(kick_pool):
    p = kick_pool
    old_members = deepcopy(p.members)
    returned_stale = False

    def read(client, router):
        nonlocal returned_stale
        assert "main" not in team_config.load_all()["accounts"]
        if not returned_stale:
            returned_stale = True
            return {"in_use": 3, "entitled": 5}, old_members, []
        return p.read(client, router)

    p.reader.side_effect = read
    body = p.client.post("/api/mothers/main/kick", json={"target": "user-main"}).get_json()
    assert body["ok"]
    assert "main" not in team_config.load_all()["accounts"]
    assert all(len(m["members"]) == 2 for m in body["mothers"] if m["account_id"] == "space-a")


def test_unconfirmed_members_reports_error_without_marking_healthy_peer_bad(kick_pool):
    p = kick_pool
    old_members = deepcopy(p.members)
    p.reader.side_effect = lambda *_: ({"in_use": 3, "entitled": 5}, old_members, [])
    with patch.object(bridge.time, "sleep"), patch.object(bridge.time, "monotonic", side_effect=[0, 20, 20, 20]):
        result = p.client.post("/api/mothers/main/kick", json={"target": "user-main"})
    assert result.status_code == 400
    assert "仍包含被移除成员" in result.get_json()["error"]
    assert "main" not in team_config.load_all()["accounts"]
    peer = next(s for s in p.db.list_mother_snapshots() if s["profile"] == "peer")
    assert peer["token_status"] == "valid"
    assert len(peer["members"]) == 2


@pytest.mark.parametrize("guard", ["protected", "last-owner", "missing-id"])
def test_kick_guards_preserve_data(kick_pool, guard):
    p = kick_pool
    config = team_config.load_all()
    if guard == "protected":
        config["accounts"]["main"]["protected"] = True
    elif guard == "last-owner":
        config["accounts"]["peer"]["enabled"] = False
        config["accounts"]["backup"]["enabled"] = False
    else:
        p.members[0].pop("id")
    team_config.save_all(config)
    result = p.client.post("/api/mothers/main/kick", json={"target": "main@example.test"})
    assert not result.get_json()["ok"]
    p.api.remove_member.assert_not_called()
    assert team_config.load_all() == config
