"""Selected mapping repairs verify live membership without rotating any credentials."""
import json
from copy import deepcopy
from unittest.mock import Mock

import pytest

from teamctl.vendor.oauth_protocol import ProtocolError
from test_sub2_healer import case, remote, EMAIL


@pytest.fixture
def stale(case):
    case.db.upsert_seat_credential(EMAIL, "space-a", sub2_account_id="99")
    case.db.update_fields(case.aid, sub2_account_id="99")
    case.healer._membership_reader = Mock(return_value={"workspace_id": "space-a", "members": [
        {"email": EMAIL, "status": "active", "role": "account-owner"}]})
    return case


def run(case, ids=None):
    return case.healer.start("repair_mappings", ["101"] if ids is None else ids, background=False)


def mapping(case):
    return case.db.get_seat_credential(case.cid, include_secrets=True)["sub2_account_id"]


def test_verified_repair_changes_only_mapping_and_audits_backup(stale):
    before = stale.db.get_seat_credential(stale.cid, include_secrets=True)
    remote_before = deepcopy(stale.fake.rows)
    result = run(stale)
    assert result["succeeded"] == 1 and result["failed"] == result["skipped"] == 0
    assert mapping(stale) == stale.db.get_account(stale.aid)["sub2_account_id"] == "101"
    after = stale.db.get_seat_credential(stale.cid, include_secrets=True)
    assert {k: v for k, v in before.items() if k not in {"sub2_account_id", "updated_at"}} == {
        k: v for k, v in after.items() if k not in {"sub2_account_id", "updated_at"}}
    stale.healer._token_refresher.assert_not_called()
    stale.healer._oauth_fetcher.assert_not_called()
    assert stale.fake.applied == stale.fake.tests == [] and stale.fake.rows == remote_before
    audit = stale.db.list_sub2_mapping_audit(stale.healer._source(), result["mapping_run_id"])
    assert len(audit) == 1 and audit[0]["id"] == result["mapping_results"][0]["audit_id"]
    folder = stale.settings.log_dir / "sub2-mapping-repair" / result["mapping_run_id"]
    backup = json.loads((folder / "before.json").read_text(encoding="utf-8"))
    assert backup["rows"][0]["seat"]["sub2_account_id"] == "99"
    assert json.loads((folder / "results.json").read_text(encoding="utf-8"))["results"] == result["mapping_results"]
    assert all(secret not in str(stale.healer.snapshot()) + str(audit) for secret in ("old-rt", "old-at", "private-password"))
    assert run(stale)["skipped"] == 1


def test_current_primary_mapping_allows_stale_seat_repair(stale):
    stale.db.update_fields(stale.aid, sub2_account_id="101")
    result = run(stale)
    assert result["succeeded"] == 1 and result["failed"] == result["skipped"] == 0
    assert mapping(stale) == "101"
    assert stale.db.get_account(stale.aid)["sub2_account_id"] == "101"
    audit = stale.db.list_sub2_mapping_audit(stale.healer._source(), result["mapping_run_id"])[0]
    assert audit["account_old_remote_id"] == "101" and audit["account_changed"] == 0


def test_preview_requires_sync_and_exposes_exact_binding(stale):
    assert not stale.healer.snapshot()["mapping_ready"]
    stale.healer.start("sync", background=False)
    row = stale.healer.snapshot()["records"][0]
    assert row["can_repair_mapping"] and not row["can_heal"] and row["bound_remote_id"] == "99"
    stale.healer._membership_reader.assert_not_called()


def test_duplicate_preserves_bound_row_and_is_never_healed(stale):
    stale.fake.rows.append(remote("99"))
    result = run(stale)
    assert result["skipped"] == 1 and mapping(stale) == "99"
    rows = {r["remote_id"]: r for r in stale.healer.snapshot()["records"]}
    assert rows["101"]["state"] == "duplicate_remote"
    assert not rows["101"]["can_heal"] and not rows["101"]["can_repair_mapping"]
    assert rows["99"]["state"] == "needs_relogin"
    stale.healer._membership_reader.assert_not_called()


def test_same_email_record_without_workspace_is_not_unique(stale):
    stale.fake.rows.append(remote("102", wid=""))
    result = run(stale)
    assert result["skipped"] == 1 and mapping(stale) == "99"
    stale.healer._membership_reader.assert_not_called()


@pytest.mark.parametrize("change", ["remote_multi", "local_multi", "discovered_multi", "duplicate", "wrong_old_identity", "removed", "deleted", "running", "primary_conflict"])
def test_mapping_guards_remain_closed(stale, change):
    if change == "remote_multi":
        stale.fake.rows.append(remote("102", wid="space-b"))
    elif change == "local_multi":
        stale.db.upsert_seat_credential(EMAIL, "space-b", seat_status="active")
    elif change == "discovered_multi":
        stale.db.update_fields(stale.aid, discovered_workspaces='["space-a", "space-b"]')
    elif change == "duplicate":
        stale.fake.rows.append(remote("102"))
    elif change == "wrong_old_identity":
        stale.fake.rows.append(remote("99", email="different@example.test"))
    elif change == "removed":
        stale.db.upsert_seat_credential(EMAIL, "space-a", seat_status="removed")
    elif change == "deleted":
        stale.db.delete_accounts([stale.aid])
    elif change == "running":
        stale.db.update_fields(stale.aid, status="running")
    else:
        stale.db.update_fields(stale.aid, sub2_account_id="98")
    assert run(stale)["succeeded"] == 0
    stale.healer._membership_reader.assert_not_called()
    assert not stale.db.list_sub2_mapping_audit(stale.healer._source())


@pytest.mark.parametrize("response", [None, {}, {"workspace_id": "Space-a", "members": [{"email": EMAIL, "status": "active"}]},
    {"workspace_id": "space-a", "members": []}, {"workspace_id": "space-a", "members": [{"email": EMAIL, "status": "deactivated"}]},
    {"workspace_id": "space-a", "members": [{"email": EMAIL}]},
    {"workspace_id": "space-a", "members": [{"email": EMAIL, "status": "active"}] * 2}])
def test_current_membership_must_be_exact_and_active(stale, response):
    stale.healer._membership_reader.return_value = response
    assert run(stale)["skipped"] == 1 and mapping(stale) == "99"


def test_membership_failure_has_no_snapshot_fallback_or_secret_leak(stale):
    stale.healer._membership_reader.side_effect = ProtocolError("profile-secret-upstream-body", code="workspace_membership_unverified")
    result = run(stale)
    assert result["failed"] == 1 and mapping(stale) == "99"
    assert "profile-secret" not in str(result)


@pytest.mark.parametrize("change", ["local_mapping", "local_deleted", "remote_duplicate", "old_reappears", "remote_space", "config", "cancel"])
def test_changes_during_membership_read_prevent_rebinding(stale, change):
    def membership(*args, **kwargs):
        if change == "local_mapping":
            stale.db.upsert_seat_credential(EMAIL, "space-a", sub2_account_id="98")
        elif change == "local_deleted":
            stale.db.delete_accounts([stale.aid])
        elif change == "remote_duplicate":
            stale.fake.rows.append(remote("102"))
        elif change == "old_reappears":
            stale.fake.rows.append(remote("99"))
        elif change == "remote_space":
            stale.fake.rows[0]["credentials"]["chatgpt_account_id"] = "space-b"
        elif change == "config":
            stale.settings.update_env({"SUB2API_API_BASE": "https://other.example.test"})
        else:
            stale.healer.stop()
        return {"workspace_id": "space-a", "members": [{"email": EMAIL, "status": "active"}]}
    stale.healer._membership_reader.side_effect = membership
    assert run(stale)["succeeded"] == 0
    assert not stale.db.list_sub2_mapping_audit("https://sub2.example.test")


def test_detail_must_confirm_both_workspace_fields(stale):
    stale.fake.rows[0]["credentials"]["account_id"] = "space-b"
    assert run(stale)["failed"] == 1 and mapping(stale) == "99"
    stale.healer._membership_reader.assert_not_called()


def test_old_id_omitted_from_inventory_but_existing_in_detail_is_not_rebound(stale):
    original = stale.fake.get_account
    stale.fake.get_account = lambda sid: remote("99", email="other@example.test") if sid == "99" else original(sid)
    assert run(stale)["failed"] == 1 and mapping(stale) == "99"


def test_old_id_lookup_error_is_not_deletion(stale):
    original = stale.fake.get_account
    def get(sid):
        if sid == "99":
            raise ProtocolError("temporary", code="sub2_http_500")
        return original(sid)
    stale.fake.get_account = get
    assert run(stale)["failed"] == 1 and mapping(stale) == "99"


def test_failed_backup_aborts_before_membership_or_mapping(stale, monkeypatch):
    monkeypatch.setattr(stale.healer, "_backup_mapping_run", Mock(side_effect=OSError("disk full")))
    result = run(stale)
    assert result["succeeded"] == 0 and "disk full" in result["last_error"]
    assert mapping(stale) == "99"
    stale.healer._membership_reader.assert_not_called()


def test_repair_only_selected_ids_and_no_automatic_mapping_repair(stale):
    assert run(stale, ["999"])["skipped"] == 1 and mapping(stale) == "99"
    stale.healer.start("patrol", background=False)
    assert mapping(stale) == "99"
    stale.healer._membership_reader.assert_not_called()
    assert run(stale, ["101", "101"])["total"] == 1


@pytest.mark.parametrize("body", [{}, {"remote_ids": []}, {"remote_ids": [101]}, {"remote_ids": ["0"]}, {"remote_ids": ["101"], "all": True}])
def test_repair_endpoint_rejects_empty_or_implicit_scope(stale, body):
    assert stale.client.post("/api/sub2/healer/repair-mappings", json=body).status_code == 400
    assert not stale.healer.status()["active"] and mapping(stale) == "99"


def test_api_audit_is_source_scoped_and_contains_no_credentials(stale):
    result = run(stale)
    response = stale.client.get("/api/sub2/healer/mapping-audit", query_string={"run_id": result["mapping_run_id"]})
    assert response.status_code == 200 and len(response.json["records"]) == 1
    assert "private-password" not in response.text and "old-rt" not in response.text
    stale.settings.update_env({"SUB2API_API_BASE": "https://other.example.test"})
    assert stale.client.get("/api/sub2/healer/mapping-audit").json["records"] == []
