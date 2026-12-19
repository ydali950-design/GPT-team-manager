"""Manual missing-account pushes, with fabricated credentials and no live services."""
from unittest.mock import Mock

import pytest

from src.sub2_bridge import Sub2ApiClient
from teamctl.vendor.oauth_protocol import ProtocolError
from test_sub2_healer import case, remote, oauth, EMAIL
from test_sub2_recovery import client_for, page, LIST, CREATE


@pytest.fixture(autouse=True)
def no_request_delay(monkeypatch):
    monkeypatch.setattr(Sub2ApiClient, "_request_interval", 0)
    monkeypatch.setattr(Sub2ApiClient, "_next_request", {})


def configure_missing(case):
    case.fake.rows = []
    def push(result, *, name, before_create):
        assert before_create()
        row = remote("201", result.account_id, result.email)
        row.update(status="active", error_message="")
        case.fake.rows.append(row)
        return {"id": "201"}
    case.fake.push_missing_oauth_result = Mock(side_effect=push)


def run(case):
    return case.healer.start("push_missing", credential_ids=[case.cid], background=False)


def test_missing_list_requires_complete_sync_and_never_exposes_credentials(case):
    configure_missing(case)
    assert case.healer.snapshot()["missing_ready"] is False
    case.healer.start("sync", background=False)
    result = case.healer.snapshot()
    assert result["missing_ready"] is True
    assert result["missing_records"] == [{"cred_id": case.cid, "email": EMAIL, "workspace_id": "space-a",
                                         "can_push": True, "message": "远端无此邮箱，可手动推送"}]
    assert "old-at" not in str(result) and "old-rt" not in str(result)
    case.fake.list_accounts = Mock(side_effect=ProtocolError("timeout", code="sub2_http_500"))
    case.healer.start("sync", background=False)
    assert case.healer.snapshot()["missing_ready"] is False


@pytest.mark.parametrize("wid", ["space-a", "space-b"])
def test_existing_email_in_any_workspace_is_not_missing(case, wid):
    case.fake.rows = [remote("202", wid, EMAIL.upper())]
    case.healer.start("sync", background=False)
    assert case.healer.snapshot()["missing_records"] == []


def test_missing_email_in_remote_inventory_fails_closed(case):
    case.fake.rows = [remote("202", email="")]
    case.healer.start("sync", background=False)
    result = case.healer.snapshot()
    assert not result["missing_ready"] and not result["missing_records"]
    assert "缺少邮箱" in result["missing_error"]


@pytest.mark.parametrize("change", ["multi_seat", "discovery", "no_material", "free", "deleted"])
def test_missing_push_preserves_local_exclusions(case, change):
    configure_missing(case)
    if change == "multi_seat":
        case.db.upsert_seat_credential(EMAIL, "space-b", seat_status="active", plan_type="team")
    elif change == "discovery":
        case.db.update_fields(case.aid, discovered_workspaces='["space-a","space-b"]')
    elif change == "no_material":
        case.db.upsert_seat_credential(EMAIL, "space-a", refresh_token="")
    elif change == "free":
        case.db.upsert_seat_credential(EMAIL, "space-a", plan_type="free")
    else:
        case.db.upsert_seat_credential(EMAIL, "space-a", seat_status="removed")
    result = run(case)
    assert result["skipped"] == 1 and result["succeeded"] == 0
    case.fake.push_missing_oauth_result.assert_not_called()


def test_manual_missing_push_binds_new_id_and_does_not_refresh_tokens(case):
    configure_missing(case)
    result = run(case)
    assert result["succeeded"] == 1 and result["failed"] == 0
    assert case.db.get_seat_credential(case.cid, include_secrets=True)["sub2_account_id"] == "201"
    case.healer._token_refresher.assert_not_called()
    case.healer._oauth_fetcher.assert_not_called()
    assert case.fake.applied == [] and case.fake.tests == []
    assert case.healer.snapshot()["missing_records"] == []
    assert case.healer.snapshot()["healer"]["enabled"] is False


def test_patrol_never_pushes_missing_local_accounts(case):
    configure_missing(case)
    case.healer.start("patrol", background=False)
    case.fake.push_missing_oauth_result.assert_not_called()


def test_missing_push_only_uses_selected_ids_and_repeated_push_is_skipped(case):
    configure_missing(case)
    imported = case.db.import_lines("unselected@example.test----fixture-password----JBSWY3DPEHPK3PXP")
    assert imported["added"] == 1
    other = case.db.upsert_seat_credential("unselected@example.test", "space-unselected", seat_status="active",
                                         plan_type="team", access_token="other-at", refresh_token="other-rt")
    assert any(r["cred_id"] == other and r["can_push"] for r in case.healer._missing_rows([]))
    assert run(case)["succeeded"] == 1
    assert case.db.get_seat_credential(other)["sub2_account_id"] == ""
    assert run(case)["skipped"] == 1
    case.fake.push_missing_oauth_result.assert_called_once()


def test_missing_push_stops_before_create_if_local_account_is_deleted(case):
    configure_missing(case)
    def push(result, *, name, before_create):
        case.db.delete_accounts([case.aid])
        assert not before_create()
        raise ProtocolError("changed", code="sub2_push_cancelled")
    case.fake.push_missing_oauth_result.side_effect = push
    assert run(case)["skipped"] == 1
    assert case.db.get_account_by_email(EMAIL) is None


def test_changed_local_token_before_creation_cancels_push(case):
    configure_missing(case)
    def push(result, *, name, before_create):
        case.db.upsert_seat_credential(EMAIL, "space-a", refresh_token="newer-token")
        assert not before_create()
        raise ProtocolError("changed", code="sub2_push_cancelled")
    case.fake.push_missing_oauth_result.side_effect = push
    assert run(case)["skipped"] == 1
    assert case.db.get_seat_credential(case.cid)["sub2_account_id"] == "101"


def test_mapping_changed_after_create_is_not_overwritten(case):
    configure_missing(case)
    def push(result, *, name, before_create):
        assert before_create()
        case.db.upsert_seat_credential(EMAIL, "space-a", sub2_account_id="999")
        case.fake.rows.append(remote("201", result.account_id, result.email))
        return {"id": "201"}
    case.fake.push_missing_oauth_result.side_effect = push
    result = run(case)
    assert result["failed"] == 1 and "未覆盖" in result["last_error"]
    assert case.db.get_seat_credential(case.cid)["sub2_account_id"] == "999"


@pytest.mark.parametrize("body", [None, [], {}, {"credential_ids": []}, {"credential_ids": "all"},
                                 {"credential_ids": [" "]}, {"credential_ids": [1]},
                                 {"credential_ids": ["x"], "all": True}])
def test_missing_api_rejects_empty_and_malformed_scope(case, body):
    result = case.client.post("/api/sub2/healer/push-missing", json=body)
    assert result.status_code == 400
    assert not case.healer.status()["active"]


def test_missing_api_uses_exact_ids_and_existing_business_lock(case):
    with case.healer.matrix._run_lock:
        result = case.client.post("/api/sub2/healer/push-missing", json={"credential_ids": [case.cid]})
    assert result.status_code == 409
    starter = Mock(return_value=case.healer.status())
    case.healer.start = starter
    assert case.client.post("/api/sub2/healer/push-missing", json={"credential_ids": [case.cid]}).status_code == 200
    starter.assert_called_once_with("push_missing", credential_ids=[case.cid])


def test_deleted_credentials_are_not_recreated_on_binding(case):
    seat = case.db.get_seat_credential(case.cid, include_secrets=True)
    case.db.upsert_seat_credential(EMAIL, "space-a", seat_status="removed")
    assert not case.db.bind_sub2_missing_account(seat, "201")
    assert case.db.get_seat_credential(case.cid)["sub2_account_id"] == "101"


def test_missing_transport_checks_every_page_and_does_not_update_existing_email():
    client, http = client_for([
        ("GET", LIST, 200, page([], pages=2)),
        ("GET", "/api/v1/admin/accounts?page=2&page_size=200", 200,
         page([remote("202", "space-b", EMAIL.upper())], number=2, pages=2)),
    ])
    with pytest.raises(ProtocolError) as err:
        client.push_missing_oauth_result(oauth(), before_create=lambda: True)
    assert err.value.code == "sub2_account_exists"
    assert all(method == "GET" for method, _, _ in http.calls)


def test_missing_transport_creates_only_after_final_local_guard():
    client, http = client_for([("GET", LIST, 200, page([])), ("POST", CREATE, 200, {"data": {"id": 201}})])
    assert client.push_missing_oauth_result(oauth(), before_create=lambda: True)["id"] == "201"
    assert not http.steps
    client, http = client_for([("GET", LIST, 200, page([]))])
    with pytest.raises(ProtocolError) as err:
        client.push_missing_oauth_result(oauth(), before_create=lambda: False)
    assert err.value.code == "sub2_push_cancelled"
    assert len(http.calls) == 1


def test_missing_create_conflict_never_falls_back_to_credential_update():
    client, http = client_for([("GET", LIST, 200, page([])), ("POST", CREATE, 409, {"message": "exists"})])
    with pytest.raises(ProtocolError) as err:
        client.push_missing_oauth_result(oauth(), before_create=lambda: True)
    assert err.value.code == "sub2_account_exists"
    assert not http.steps


def test_missing_error_redacts_tokens_and_admin_error_stops_batch(case):
    configure_missing(case)
    case.fake.push_missing_oauth_result.side_effect = RuntimeError("old-at old-rt private-password secret-api-key")
    result = run(case)
    assert result["failed"] == 1
    assert all(secret not in result["last_error"] for secret in ("old-at", "old-rt", "private-password", "secret-api-key"))
    case.fake.push_missing_oauth_result.side_effect = ProtocolError("denied", code="sub2_http_401", status=401)
    result = run(case)
    assert result["phase"] == "stopped" and "管理接口鉴权失败" in result["last_error"]


def test_missing_inventory_is_invalidated_when_destination_changes(case):
    configure_missing(case)
    case.healer.start("sync", background=False)
    case.settings.update_env({"SUB2API_API_BASE": "https://other.example.test"})
    assert case.healer.snapshot()["missing_ready"] is False


@pytest.mark.parametrize("data", [
    {"items": [], "page": 1, "page_size": 200, "total": 201},
    {"items": [], "page": 1, "page_size": 200, "pages": 1, "total": 2},
    {"items": [], "page": 2, "page_size": 200, "pages": 2},
    {"items": [], "page": 1, "page_size": 200, "pages": "1"},
    {"items": [], "page": 1, "page_size": 200, "pages": 0},
])
def test_incomplete_or_invalid_pagination_never_proves_missing(data):
    client, http = client_for([("GET", LIST, 200, {"code": 0, "data": data})])
    with pytest.raises(ProtocolError) as err:
        client.push_missing_oauth_result(oauth(), before_create=lambda: True)
    assert err.value.code == "sub2_invalid_accounts"
    assert [c[0] for c in http.calls] == ["GET"]


@pytest.mark.parametrize("code", [500, "0", False])
def test_list_business_error_never_proves_missing(code):
    client, http = client_for([("GET", LIST, 200, {"code": code, **page([])})])
    with pytest.raises(ProtocolError):
        client.push_missing_oauth_result(oauth(), before_create=lambda: True)
    assert len(http.calls) == 1


def test_changed_pagination_total_is_not_treated_as_complete():
    first, second = page([], pages=2), page([], number=2, pages=1)
    client, http = client_for([("GET", LIST, 200, first),
                             ("GET", "/api/v1/admin/accounts?page=2&page_size=200", 200, second)])
    with pytest.raises(ProtocolError):
        client.push_missing_oauth_result(oauth(), before_create=lambda: True)
    assert all(c[0] == "GET" for c in http.calls)


def test_create_business_error_never_returns_success_id():
    client, http = client_for([("GET", LIST, 200, page([])),
                             ("POST", CREATE, 200, {"code": 500, "data": {"id": 201}})])
    with pytest.raises(ProtocolError) as err:
        client.push_missing_oauth_result(oauth(), before_create=lambda: True)
    assert err.value.code == "sub2_invalid_account"


@pytest.mark.parametrize("field,value", [("email", "other@example.test"), ("chatgpt_account_id", "other-space"),
                                       ("chatgpt_account_id", " space-a "), ("chatgpt_account_id", 1),
                                       ("account_id", "other-space")])
def test_created_identity_is_verified_before_binding(case, field, value):
    configure_missing(case)
    create = case.fake.push_missing_oauth_result.side_effect
    def push(result, **kwargs):
        response = create(result, **kwargs)
        case.fake.rows[-1]["credentials"][field] = value
        return response
    case.fake.push_missing_oauth_result.side_effect = push
    result = run(case)
    assert result["failed"] == 1 and "身份核对失败" in result["last_error"]
    assert case.db.get_seat_credential(case.cid)["sub2_account_id"] == "101"


@pytest.mark.parametrize("during", ["create", "detail"])
def test_destination_change_after_create_does_not_bind_old_destination(case, during):
    configure_missing(case)
    target = case.fake.push_missing_oauth_result.side_effect if during == "create" else case.fake.get_account
    def changed(*args, **kwargs):
        result = target(*args, **kwargs)
        case.settings.update_env({"SUB2API_API_BASE": "https://other.example.test"})
        return result
    if during == "create":
        case.fake.push_missing_oauth_result.side_effect = changed
    else:
        case.fake.get_account = changed
    result = run(case)
    assert result["failed"] == 1 and "目标配置已变化" in result["last_error"]
    assert case.db.get_seat_credential(case.cid)["sub2_account_id"] == "101"


def test_final_guard_runs_after_request_slot_wait(monkeypatch):
    client, http = client_for([("GET", LIST, 200, page([]))])
    valid, waits = True, 0
    def wait(base):
        nonlocal valid, waits
        waits += 1
        if waits == 2:
            valid = False
    monkeypatch.setattr(client, "_wait_request_slot", wait)
    with pytest.raises(ProtocolError) as err:
        client.push_missing_oauth_result(oauth(), before_create=lambda: valid)
    assert err.value.code == "sub2_push_cancelled" and waits == 2
    assert [c[0] for c in http.calls] == ["GET"]
