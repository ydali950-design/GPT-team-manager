"""Plus pool contracts, isolation and selected-only operations; no real network."""
from copy import deepcopy
from unittest.mock import Mock

import pytest

from test_sub2_healer import case, remote, oauth

EMAIL = "plus@example.test"
MATERIAL = EMAIL + "----plus-password----JBSWY3DPEHPK3PXP"


@pytest.fixture
def plus(case):
    case.healer.plus.store.import_lines(MATERIAL)
    case.plus = case.healer.plus.store.get_by_email(EMAIL, include_secrets=True)
    case.healer._oauth_fetcher = Mock(return_value=oauth(email=EMAIL, account_id="personal-a", plan_type="plus"))
    case.healer._token_refresher = Mock(return_value=oauth(email=EMAIL, account_id="personal-a", plan_type="plus"))
    case.healer.matrix._quota_fn = Mock(return_value={"ok": True, "plan_type": "plus", "primary": {"remaining_percent": 80}, "secondary": None})
    case.fake.rows = [remote(email=EMAIL, wid="personal-a")]
    case.fake.rows[0]["credentials"]["plan_type"] = "plus"
    return case


def run(plus, mode):
    return plus.healer.start("plus_" + mode, credential_ids=[plus.plus["id"]], background=False)


def current(plus):
    return plus.healer.plus.store.get(plus.plus["id"], include_secrets=True)


def test_plus_import_isolated_and_no_secrets_in_api(plus):
    assert plus.db.get_account_by_email(EMAIL) is None
    assert all(row["email"] != EMAIL for row in plus.db.list_seat_credentials(limit=None))
    data = plus.client.get("/api/plus/accounts").get_json()
    assert data["accounts"][0]["has_password"] is True
    for key in ("password", "totp_secret", "access_token", "refresh_token", "id_token"):
        assert key not in data["accounts"][0]
    assert "plus-password" not in str(data)
    assert plus.client.get("/api/plus/accounts").headers["Cache-Control"] == "no-store, private"


def test_plus_oauth_and_quota_do_not_run_team_operations(plus):
    plus.healer.matrix.run = Mock(side_effect=AssertionError("Team operation"))
    plus.healer._membership_reader = Mock(side_effect=AssertionError("Team member lookup"))
    before = deepcopy(plus.db.get_account(plus.aid, include_secrets=True))
    assert run(plus, "oauth")["succeeded"] == 1
    assert plus.healer._oauth_fetcher.call_args.kwargs["target_workspace_id"] == ""
    assert current(plus)["workspace_id"] == "personal-a"
    assert run(plus, "quota")["succeeded"] == 1
    assert plus.healer.matrix._quota_fn.call_args.kwargs["chatgpt_account_id"] == "personal-a"
    assert plus.db.get_account(plus.aid, include_secrets=True) == before
    plus.healer._membership_reader.assert_not_called()


@pytest.mark.parametrize("changes", [{"plan_type": "team"}, {"email": "other@example.test"}, {"account_id": ""}])
def test_nonplus_or_wrong_identity_never_saved(plus, changes):
    plus.healer._oauth_fetcher.return_value = oauth(**({"email": EMAIL, "account_id": "personal-a", "plan_type": "plus"} | changes))
    assert run(plus, "oauth")["failed"] == 1
    assert not current(plus)["access_token"]
    assert not plus.fake.applied


def test_explicit_target_id_remains_exact_after_refresh(plus):
    assert run(plus, "oauth")["succeeded"] == 1
    plus.healer._token_refresher.return_value = oauth(email=EMAIL, account_id="PERSONAL-A", plan_type="plus")
    assert run(plus, "oauth")["failed"] == 1
    assert current(plus)["workspace_id"] == "personal-a"


def test_push_updates_original_preserving_remote_settings(plus):
    run(plus, "oauth")
    assert run(plus, "push")["succeeded"] == 1
    assert current(plus)["sub2_account_id"] == "101"
    assert len(plus.fake.applied) == 1
    assert plus.fake.rows[0]["schedulable"] is False
    assert plus.fake.rows[0]["group_ids"] == [7]
    assert plus.fake.rows[0]["priority"] == 17


@pytest.mark.parametrize("conflict", ["duplicate", "team", "other_id"])
def test_push_rejects_conflicting_remote_identity(plus, conflict):
    run(plus, "oauth")
    if conflict == "duplicate":
        second = deepcopy(plus.fake.rows[0])
        second["id"] = 102
        plus.fake.rows.append(second)
    elif conflict == "team":
        plus.fake.rows[0]["credentials"]["plan_type"] = "team"
    else:
        plus.fake.rows[0]["credentials"]["chatgpt_account_id"] = "other-personal"
    assert run(plus, "push")["failed"] == 1
    assert not plus.fake.applied


def test_push_missing_is_explicit_and_rechecks_identity(plus):
    run(plus, "oauth")
    plus.fake.rows = []
    def create(result, *, name, before_create):
        assert before_create()
        row = remote(sid="202", email=EMAIL, wid="personal-a")
        row["credentials"]["plan_type"] = "plus"
        plus.fake.rows.append(row)
        return {"id": "202"}
    plus.fake.push_missing_oauth_result = Mock(side_effect=create)
    assert run(plus, "push")["succeeded"] == 1
    assert current(plus)["sub2_account_id"] == "202"
    assert not plus.fake.applied


def test_empty_selection_and_team_modes_are_rejected(plus):
    for mode in ("oauth", "quota", "push", "heal", "fill_seats", "harvest"):
        assert plus.client.post("/api/plus/run", json={"mode": mode, "account_ids": []}).status_code == 400
    assert not plus.healer.status()["active"]
    plus.healer._oauth_fetcher.assert_not_called()


def test_edit_revision_and_delete_stay_in_plus_pool(plus):
    aid = plus.plus["id"]
    rev = current(plus)["revision"]
    assert plus.client.patch(f"/api/plus/accounts/{aid}", json={"revision": rev, "note": "test"}).status_code == 200
    assert plus.client.patch(f"/api/plus/accounts/{aid}", json={"revision": rev, "note": "stale"}).status_code == 409
    assert plus.client.patch(f"/api/plus/accounts/{aid}", json={"revision": rev, "workspace_id": "bad"}).status_code == 400
    assert plus.client.post("/api/plus/accounts/delete", json={"account_ids": [aid]}).get_json()["deleted"] == 1
    assert plus.db.get_account(plus.aid) is not None
    assert plus.db.get_seat_credential(plus.cid) is not None
    assert plus.client.get("/api/plus/accounts").get_json()["accounts"] == []


def test_maintenance_lock_blocks_plus_import_and_run(plus):
    plus.healer.mutation_lock.acquire()
    try:
        assert plus.client.post("/api/plus/accounts/import", json={"text": MATERIAL}).status_code == 409
        assert plus.client.post("/api/plus/run", json={"mode": "oauth", "account_ids": [plus.plus["id"]]}).status_code == 409
    finally:
        plus.healer.mutation_lock.release()


def test_plus_api_auth_required(plus):
    plus.settings.update_env({"WEBUI_PASSWORD": "protected-test"})
    assert plus.client.get("/api/plus/accounts").status_code == 401
    assert plus.client.post("/api/plus/run", json={"mode": "oauth", "account_ids": [plus.plus["id"]]}).status_code == 401
