"""Offline Plus push checks across measurement, CAS and remote identity changes."""
from copy import deepcopy
import json
from unittest.mock import Mock

import pytest

from test_plus_service import EMAIL, current, plus, run
from test_sub2_healer import case, oauth, remote
from teamctl.vendor.oauth_protocol import ProtocolError


PERSONAL_ID = "Personal-ID/A+42"
QUOTA = {"ok": True, "plan_type": "plus", "allowed": False,
         "primary": {"remaining_percent": 0}, "secondary": None}


@pytest.fixture(params=["update", "create"])
def push_ready(plus, request):
    plus.healer._oauth_fetcher.return_value = oauth(
        email=EMAIL, account_id=PERSONAL_ID, plan_type="plus",
        access_token="Exact-Access+Token/42", refresh_token="Exact-Refresh+Token/42",
    )
    plus.fake.rows[0]["credentials"]["chatgpt_account_id"] = PERSONAL_ID
    assert run(plus, "oauth")["succeeded"] == 1
    plus.push_kind = request.param
    plus.remote_template = deepcopy(plus.fake.rows[0])
    if plus.push_kind == "create":
        plus.fake.rows = []
    plus.events = []
    plus.measured_quota = deepcopy(QUOTA)
    plus.on_measure = lambda: None
    plus.before_push = current(plus)
    plus.healer.scheduler._pick_proxy = Mock(return_value="http://proxy.example.test:8080")
    for name in ("_oauth_fetcher", "_token_refresher", "_membership_reader", "_workspace_probe"):
        setattr(plus.healer, name, Mock(side_effect=AssertionError("unexpected authentication or Team operation")))
    plus.healer.matrix.run = Mock(side_effect=AssertionError("unexpected Team matrix run"))

    list_accounts = plus.fake.list_accounts
    get_account = plus.fake.get_account
    apply_credentials = plus.fake.apply_oauth_credentials

    def listing():
        plus.events.append("list")
        return list_accounts()

    def detail(sid):
        plus.events.append("detail")
        return get_account(sid)

    def measure(**kwargs):
        plus.events.append("measure")
        plus.on_measure()
        return deepcopy(plus.measured_quota)

    def apply(sid, result, *, sync_groups):
        plus.events.append("update")
        assert json.loads(current(plus)["quota_json"]) == plus.measured_quota
        return apply_credentials(sid, result, sync_groups=sync_groups)

    def create(result, *, name, before_create):
        assert before_create()
        plus.events.append("create")
        assert json.loads(current(plus)["quota_json"]) == plus.measured_quota
        row = deepcopy(plus.remote_template)
        row["id"] = 202
        plus.fake.rows.append(row)
        return {"id": "202"}

    plus.fake.list_accounts = Mock(side_effect=listing)
    plus.fake.get_account = Mock(side_effect=detail)
    plus.fake.apply_oauth_credentials = Mock(side_effect=apply)
    plus.fake.push_missing_oauth_result = Mock(side_effect=create)
    plus.healer.matrix._quota_fn = Mock(side_effect=measure)
    yield plus
    for name in ("_oauth_fetcher", "_token_refresher", "_membership_reader", "_workspace_probe"):
        getattr(plus.healer, name).assert_not_called()
    plus.healer.matrix.run.assert_not_called()


def assert_no_remote_write(plus):
    plus.fake.apply_oauth_credentials.assert_not_called()
    plus.fake.push_missing_oauth_result.assert_not_called()
    assert not plus.fake.applied


def change_local(plus, change):
    account = current(plus)
    if change == "delete":
        plus.healer.plus.store.delete([account["id"]])
    else:
        fields = {
            "token": {"access_token": "changed-token"},
            "refresh": {"refresh_token": "changed-refresh"},
            "mapping": {"sub2_account_id": "909"},
            "source": {"sub2_source": "https://changed.example.test"},
            "note": {"note": "concurrent edit"},
        }[change]
        assert plus.healer.plus.store.update(account["id"], account["revision"], **fields)


def test_exact_oauth_measured_before_write_and_zero_quota_saved(push_ready):
    plus = push_ready
    team_account = plus.db.get_account(plus.aid, include_secrets=True)
    team_seat = plus.db.get_seat_credential(plus.cid, include_secrets=True)
    assert run(plus, "push")["succeeded"] == 1
    plus.healer.matrix._quota_fn.assert_called_once_with(
        access_token=plus.before_push["access_token"], chatgpt_account_id=PERSONAL_ID,
        proxy="http://proxy.example.test:8080",
    )
    if plus.push_kind == "update":
        assert plus.events == ["list", "detail", "measure", "list", "detail", "update", "detail"]
        sid, result = plus.fake.applied[0]
        assert sid == "101"
        assert plus.fake.apply_oauth_credentials.call_args.kwargs == {"sync_groups": False}
        plus.fake.push_missing_oauth_result.assert_not_called()
    else:
        assert plus.events == ["list", "measure", "list", "create", "detail"]
        result = plus.fake.push_missing_oauth_result.call_args.args[0]
        assert plus.fake.push_missing_oauth_result.call_args.kwargs["name"] == EMAIL
        plus.fake.apply_oauth_credentials.assert_not_called()
    assert vars(result) == vars(plus.healer.plus.oauth_from(plus.before_push))
    assert result.plan_type == "plus"
    saved = current(plus)
    assert json.loads(saved["quota_json"]) == QUOTA
    assert saved["revision"] == plus.before_push["revision"] + 2
    assert saved["status"] == "pushed"
    assert saved["sub2_account_id"] == ("101" if plus.push_kind == "update" else "202")
    assert plus.db.get_account(plus.aid, include_secrets=True) == team_account
    assert plus.db.get_seat_credential(plus.cid, include_secrets=True) == team_seat
    if plus.push_kind == "update":
        for key in ("id", "schedulable", "group_ids", "priority"):
            assert plus.fake.rows[0][key] == plus.remote_template[key]


@pytest.mark.parametrize("response", [
    None, {}, {"ok": False, "plan_type": "plus"},
    *({"ok": True, "plan_type": plan} for plan in ("team", "business", "pro", "free", "Plus", "")),
    {"ok": True, "plan_type": "plus", "primary": {"remaining_percent": 101}},
])
def test_unconfirmed_quota_never_writes_or_reauthenticates(push_ready, response):
    plus = push_ready
    plus.measured_quota = response
    assert run(plus, "push")["failed"] == 1
    assert_no_remote_write(plus)
    saved = current(plus)
    for key in ("quota_json", "access_token", "refresh_token", "plan_type", "sub2_account_id"):
        assert saved[key] == plus.before_push[key]


@pytest.mark.parametrize("error", [
    TimeoutError("quota timeout"),
    ProtocolError("revoked Exact-Access+Token/42 Exact-Refresh+Token/42 new-id",
                  code="token_revoked", status=401, retryable=False),
])
def test_quota_failure_keeps_credentials_for_retry_and_redacts_errors(push_ready, error):
    plus = push_ready
    plus.on_measure = Mock(side_effect=error)
    assert run(plus, "push")["failed"] == 1
    assert_no_remote_write(plus)
    saved = current(plus)
    assert saved["quota_json"] == plus.before_push["quota_json"]
    for key in ("access_token", "refresh_token", "id_token"):
        assert saved[key] == plus.before_push[key]
        assert saved[key] not in saved["message"] + plus.healer.status()["last_error"]
    plus.on_measure = lambda: None
    assert run(plus, "push")["succeeded"] == 1
    assert plus.healer.matrix._quota_fn.call_count == 2


@pytest.mark.parametrize("change", ["stop", "shutdown", "api_base", "api_key"])
def test_cancel_or_config_change_during_measurement_blocks_write(push_ready, change):
    plus = push_ready

    def mutate():
        if change == "stop":
            plus.healer.stop()
        elif change == "shutdown":
            plus.healer._shutdown.set()
        else:
            fields = {"api_base": {"SUB2API_API_BASE": "https://changed.example.test"},
                      "api_key": {"SUB2API_API_KEY": "changed-key"}}[change]
            plus.settings.update_env(fields)

    plus.on_measure = mutate
    assert run(plus, "push")["skipped"] == 1
    assert_no_remote_write(plus)
    assert current(plus)["quota_json"] == plus.before_push["quota_json"]


@pytest.mark.parametrize("change", ["token", "refresh", "mapping", "source", "note", "delete"])
def test_local_change_during_measurement_preserves_new_state(push_ready, change):
    plus = push_ready
    changed = []

    def mutate():
        change_local(plus, change)
        changed.append(plus.healer.plus.store.get(plus.plus["id"], include_secrets=True, include_deleted=True))

    plus.on_measure = mutate
    assert run(plus, "push")["skipped"] == 1
    assert_no_remote_write(plus)
    assert plus.healer.plus.store.get(plus.plus["id"], include_secrets=True, include_deleted=True) == changed[0]
    if change == "delete":
        assert current(plus) is None


@pytest.mark.parametrize("change", ["token", "delete"])
def test_quota_cas_rejects_change_after_precheck(push_ready, change):
    plus = push_ready
    update = plus.healer.plus.store.update

    def race(aid, revision, **fields):
        if "quota_json" in fields:
            change_local(plus, change)
        return update(aid, revision, **fields)

    plus.healer.plus.store.update = Mock(side_effect=race)
    assert run(plus, "push")["failed"] == 1
    assert_no_remote_write(plus)
    if change == "delete":
        assert current(plus) is None
    else:
        assert current(plus)["access_token"] == "changed-token"
        assert current(plus)["quota_json"] == plus.before_push["quota_json"]


@pytest.mark.parametrize("change", [
    "duplicate", "other_workspace", "wrong_plan", "account_id", "missing_email",
    "removed", "replaced", "team_seat",
])
def test_full_identity_rechecked_after_measurement(push_ready, change):
    plus = push_ready

    def mutate():
        row = deepcopy(plus.remote_template)
        if change == "team_seat":
            plus.db.upsert_seat_credential(EMAIL, "team-other", seat_status="active")
        elif change == "removed":
            if plus.push_kind == "update":
                plus.fake.rows.clear()
            else:
                row["id"] = 303
                plus.fake.rows.append(row)
        elif change == "replaced":
            row["id"] = 303
            plus.fake.rows = [row]
        elif change in {"duplicate", "other_workspace"}:
            row["id"] = 303
            if change == "other_workspace":
                row["credentials"]["chatgpt_account_id"] = "team-other"
            plus.fake.rows.append(row)
        else:
            if change == "wrong_plan":
                row["credentials"]["plan_type"] = "team"
            elif change == "account_id":
                row["credentials"]["account_id"] = "conflicting-personal"
            else:
                row["credentials"].pop("email")
            plus.fake.rows = [row]

    plus.on_measure = mutate
    assert run(plus, "push")["failed"] == 1
    assert_no_remote_write(plus)
    assert current(plus)["sub2_account_id"] == plus.before_push["sub2_account_id"]
    assert json.loads(current(plus)["quota_json"]) == QUOTA
    assert current(plus)["status"] == "error"


@pytest.mark.parametrize("field,value", [
    ("email", "other@example.test"), ("chatgpt_account_id", "other-personal"),
    ("account_id", "conflicting-personal"), ("plan_type", "business"),
])
def test_detail_identity_is_rechecked_after_measurement(plus, field, value):
    assert run(plus, "oauth")["succeeded"] == 1
    original_get = plus.fake.get_account

    def detail(sid):
        row = original_get(sid)
        if plus.healer.matrix._quota_fn.called:
            row["credentials"][field] = value
        return row

    plus.fake.get_account = Mock(side_effect=detail)
    plus.fake.push_missing_oauth_result = Mock()
    assert run(plus, "push")["failed"] == 1
    assert not plus.fake.applied
    plus.fake.push_missing_oauth_result.assert_not_called()


@pytest.mark.parametrize("change", ["token", "delete", "stop", "config"])
def test_final_local_guard_runs_after_second_remote_read(push_ready, change):
    plus = push_ready
    listing = plus.fake.list_accounts.side_effect

    def list_then_change():
        rows = listing()
        if "measure" in plus.events:
            if change == "stop":
                plus.healer.stop()
            elif change == "config":
                plus.settings.update_env({"SUB2API_API_KEY": "changed-key"})
            else:
                change_local(plus, change)
        return rows

    plus.fake.list_accounts.side_effect = list_then_change
    assert run(plus, "push")["skipped"] == 1
    assert_no_remote_write(plus)


@pytest.mark.parametrize("conflict", ["duplicate", "wrong_plan", "source"])
def test_existing_protection_blocks_before_measurement(push_ready, conflict):
    plus = push_ready
    row = deepcopy(plus.remote_template)
    if conflict == "source":
        change_local(plus, "source")
    elif conflict == "wrong_plan":
        row["credentials"]["plan_type"] = "team"
        plus.fake.rows = [row]
    else:
        second = deepcopy(row)
        second["id"] = 303
        plus.fake.rows = [row, second]
    assert run(plus, "push")["failed"] == 1
    plus.healer.matrix._quota_fn.assert_not_called()
    assert_no_remote_write(plus)


def test_selected_push_does_not_measure_or_mutate_unselected_accounts(push_ready):
    plus = push_ready
    other_email = "other-plus@example.test"
    plus.healer.plus.store.import_lines(other_email + "----other-password----JBSWY3DPEHPK3PXP")
    other = plus.healer.plus.store.get_by_email(other_email, include_secrets=True)
    other = plus.healer.plus.store.update(other["id"], other["revision"], workspace_id="personal-b",
        plan_type="plus", access_token="other-at", refresh_token="other-rt")
    other_row = remote(sid="404", email=other_email, wid="personal-b")
    other_row["credentials"]["plan_type"] = "plus"
    plus.fake.rows.append(deepcopy(other_row))
    assert plus.healer.start("plus_push", credential_ids=[plus.plus["id"], plus.plus["id"]],
                             background=False)["succeeded"] == 1
    plus.healer.matrix._quota_fn.assert_called_once()
    assert plus.healer.plus.store.get(other["id"], include_secrets=True) == other
    assert next(row for row in plus.fake.rows if row["id"] == 404) == other_row


@pytest.mark.parametrize("push_ready", ["create"], indirect=True)
@pytest.mark.parametrize("change", ["token", "delete", "stop", "config"])
def test_create_callback_retains_last_moment_state_protection(push_ready, change):
    plus = push_ready

    def create(result, *, name, before_create):
        assert before_create()
        if change == "stop":
            plus.healer.stop()
        elif change == "config":
            plus.settings.update_env({"SUB2API_API_KEY": "changed-key"})
        else:
            change_local(plus, change)
        assert not before_create()
        raise ProtocolError("creation cancelled", code="sub2_push_cancelled", retryable=False)

    plus.fake.push_missing_oauth_result.side_effect = create
    assert run(plus, "push")["succeeded"] == 0
    assert not plus.fake.rows and not plus.fake.applied
    assert "create" not in plus.events


@pytest.mark.parametrize("old_id", ["101", "909"])
def test_existing_mapping_and_explicit_absent_id_rebinding_remain_supported(push_ready, old_id):
    plus = push_ready
    account = current(plus)
    assert plus.healer.plus.store.update(account["id"], account["revision"],
        sub2_source="https://sub2.example.test", sub2_account_id=old_id)
    assert run(plus, "push")["succeeded"] == 1
    assert current(plus)["sub2_account_id"] == ("101" if plus.push_kind == "update" else "202")
    if plus.push_kind == "update":
        assert [sid for sid, _ in plus.fake.applied] == ["101"]
        for key in ("id", "schedulable", "group_ids", "priority"):
            assert plus.fake.rows[0][key] == plus.remote_template[key]


def test_old_mapping_reassigned_during_measurement_never_updates_or_creates(push_ready):
    plus = push_ready
    account = current(plus)
    assert plus.healer.plus.store.update(account["id"], account["revision"], sub2_account_id="909")

    def reassign():
        row = deepcopy(plus.remote_template)
        row["id"] = 909
        row["credentials"]["email"] = "other@example.test"
        plus.fake.rows.append(row)

    plus.on_measure = reassign
    assert run(plus, "push")["failed"] == 1
    assert_no_remote_write(plus)
    assert current(plus)["sub2_account_id"] == "909"
