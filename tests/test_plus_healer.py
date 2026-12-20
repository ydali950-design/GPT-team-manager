"""Plus credentials share durable repair phases, never Team membership operations."""
from unittest.mock import Mock

import pytest

from test_plus_service import plus, run, current, EMAIL
from test_sub2_healer import case, remote, oauth
from teamctl.vendor.oauth_protocol import ProtocolError


def record(plus):
    return next(r for r in plus.healer.snapshot()["records"] if r["remote_id"] == "101")


def test_plus_material_only_can_heal_without_team_seat(plus):
    plus.healer._membership_reader = Mock(side_effect=AssertionError("no Team member lookup"))
    assert run(plus, "heal")["succeeded"] == 1
    assert plus.healer._oauth_fetcher.call_args.kwargs["target_workspace_id"] == "personal-a"
    assert current(plus)["plan_type"] == "plus"
    assert current(plus)["sub2_account_id"] == "101"
    assert record(plus)["state"] == "healthy"
    assert not record(plus)["can_repair_mapping"]
    assert plus.db.get_account_by_email(EMAIL) is None
    assert len(plus.db.list_seat_credentials(limit=None)) == 1
    plus.healer._membership_reader.assert_not_called()


def test_plus_automated_patrol_uses_local_refresh_token(plus):
    run(plus, "oauth")
    plus.healer._oauth_fetcher.reset_mock()
    assert plus.healer.start("patrol", background=False)["succeeded"] == 1
    plus.healer._token_refresher.assert_called_once()
    plus.healer._oauth_fetcher.assert_not_called()


def test_plus_explicit_revocation_does_not_enter_team_full_recovery(plus):
    run(plus, "oauth")
    plus.healer._oauth_fetcher.reset_mock()
    plus.fake.rows[0]['error_message'] = 'token_revoked'
    plus.healer._workspace_probe = Mock(side_effect=AssertionError('no Team probe'))
    plus.healer.scheduler._sms_client_factory = Mock(side_effect=AssertionError('no new Team SMS flow'))
    assert run(plus, 'heal')['succeeded'] == 1
    plus.healer._token_refresher.assert_called_once()
    plus.healer._oauth_fetcher.assert_not_called()
    plus.healer._workspace_probe.assert_not_called()
    plus.healer.scheduler._sms_client_factory.assert_not_called()
    assert record(plus)['recovery_code'] == ''


@pytest.mark.parametrize("conflict", ["remote", "team_seat", "team_primary", "team_discovered"])
def test_multi_space_email_skips_plus_healing(plus, conflict):
    if conflict == "remote":
        plus.fake.rows.append(remote(sid="102", email=EMAIL, wid="team-b"))
    elif conflict == "team_seat":
        plus.db.upsert_seat_credential(EMAIL, "team-b", seat_status="active")
    else:
        plus.db.import_lines(EMAIL + "----test-password----JBSWY3DPEHPK3PXP")
        acc = plus.db.get_account_by_email(EMAIL)
        plus.db.update_fields(acc["id"], **({"team_account_id": "team-b"} if conflict == "team_primary"
                                           else {"discovered_workspaces": '["team-b"]'}))
    assert run(plus, "heal")["succeeded"] == 0
    assert record(plus)["state"] == "multi_workspace"
    assert not plus.fake.applied
    plus.healer._oauth_fetcher.assert_not_called()


def test_deleted_plus_not_resurrected_by_patrol(plus):
    run(plus, "oauth")
    plus.healer.plus.store.delete([plus.plus["id"]])
    assert plus.healer.start("patrol", background=False)["succeeded"] == 0
    assert record(plus)["state"] == "locally_deleted"
    assert not plus.fake.applied


def test_wrong_plan_from_refresh_is_never_applied(plus):
    run(plus, "oauth")
    plus.healer._token_refresher.return_value = oauth(email=EMAIL, account_id="personal-a", plan_type="team")
    assert run(plus, "heal")["failed"] == 1
    assert not plus.fake.applied
    assert record(plus)["state"] == "identity_mismatch"


def test_pending_verification_retry_does_not_rotate_again(plus):
    plus.fake.test_error = ProtocolError("timeout", code="timeout")
    assert run(plus, "heal")["failed"] == 1
    assert record(plus)["state"] == "pending_verification"
    plus.clock.now += 901
    plus.fake.test_error = None
    assert run(plus, "heal")["succeeded"] == 1
    assert len(plus.fake.applied) == 1
    assert plus.healer._oauth_fetcher.call_count == 1


def test_remote_deleted_never_created_by_heal(plus):
    plus.fake.rows = []
    plus.fake.push_missing_oauth_result = Mock(side_effect=AssertionError("must not create"))
    assert run(plus, "heal")["skipped"] == 1
    plus.fake.push_missing_oauth_result.assert_not_called()


def test_plus_selected_does_not_heal_other_plus_account(plus):
    other = "other-plus@example.test"
    plus.healer.plus.store.import_lines(other + "----other-password----JBSWY3DPEHPK3PXP")
    row = remote(sid="102", email=other, wid="personal-b")
    row["credentials"]["plan_type"] = "plus"
    plus.fake.rows.append(row)
    assert run(plus, "heal")["succeeded"] == 1
    assert [sid for sid, _ in plus.fake.applied] == ["101"]


@pytest.mark.parametrize("mode", ["oauth", "heal"])
def test_actual_refresh_error_code_falls_back_to_targeted_login(plus, mode):
    run(plus, "oauth")
    plus.healer._oauth_fetcher.reset_mock()
    plus.healer._token_refresher.side_effect = ProtocolError("expired", code="refresh_token_invalid", status=400)
    assert run(plus, mode)["succeeded"] == 1
    assert plus.healer._oauth_fetcher.call_args.kwargs["target_workspace_id"] == "personal-a"


@pytest.mark.parametrize("deleted", [False, True])
def test_unverified_plus_import_or_deletion_does_not_capture_team_identity(case, deleted):
    email = case.fake.rows[0]["credentials"]["email"]
    case.healer.plus.store.import_lines(email + "----plus-password----JBSWY3DPEHPK3PXP")
    row = case.healer.plus.store.get_by_email(email)
    if deleted:
        case.healer.plus.store.delete([row["id"]])
    assert case.healer.start("heal", ["101"], background=False)["succeeded"] == 1
    assert case.db.get_seat_credential(case.cid, include_secrets=True)["refresh_token"] == "new-rt"


def test_duplicate_diagnostic_does_not_replace_bound_plus_state(plus):
    assert run(plus, "heal")["succeeded"] == 1
    extra = remote(sid="102", email=EMAIL, wid="personal-a")
    extra["credentials"]["plan_type"] = "plus"
    plus.fake.rows.append(extra)
    plus.healer.start("sync", background=False)
    row = plus.healer.plus.snapshot()["accounts"][0]
    assert row["sub2_account_id"] == "101" and row["heal_state"] == "healthy"


def test_verified_plus_plan_drift_never_routes_to_team(plus):
    run(plus, "oauth")
    plus.fake.rows[0]["credentials"]["plan_type"] = "team"
    assert run(plus, "heal")["succeeded"] == 0
    assert record(plus)["state"] == "identity_mismatch"
    assert not plus.fake.applied


def test_conflicting_remote_account_id_fields_never_apply(plus):
    plus.fake.rows[0]["credentials"]["account_id"] = "different-personal"
    assert run(plus, "heal")["succeeded"] == 0
    assert record(plus)["state"] == "identity_mismatch"
    assert not plus.fake.applied


def test_malformed_existing_team_identity_blocks_plus_healing(plus):
    plus.db.import_lines(EMAIL + "----test-password----JBSWY3DPEHPK3PXP")
    account = plus.db.get_account_by_email(EMAIL)
    plus.db.update_fields(account["id"], discovered_workspaces='{}')
    assert run(plus, "heal")["succeeded"] == 0
    assert record(plus)["state"] == "identity_mismatch"
    assert not plus.fake.applied
