"""Repushing remote-deleted Sub2API accounts must repair only the matching identity."""
import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from src import scheduler, sub2_bridge, webapp
from src.config import load_settings
from src.db import AccountDB
from src.matrix_engine import MatrixEngine
from src.reconciler import SeatReconciler
from src.scheduler import TeamBatchScheduler
from src.sub2_bridge import Sub2ApiClient, Sub2ApiConfig
from teamctl import config as team_config
from teamctl.vendor.oauth_protocol import CodexOAuthResult, ProtocolError


MISSING = {"code": 404, "message": "account not found", "reason": "ACCOUNT_NOT_FOUND"}
APPLY_MISSING = {"code": 404, "message": "Account not found"}
DETAIL = "/api/v1/admin/accounts/648"
LIST = "/api/v1/admin/accounts?page=1&page_size=200"
CREATE = "/api/v1/admin/accounts"
UPDATE = "/api/v1/admin/accounts/648/apply-oauth-credentials"


def page(items, *, number=1, pages=1):
    return {"data": {"items": items, "page": number, "pages": pages, "page_size": 200}}


def remote(aid, email="member@example.test", wid="space-a", **extra):
    return {"id": aid, "name": "member@example.test", "platform": "openai", "type": "oauth",
            "credentials": {"email": email, "chatgpt_account_id": wid}, **extra}


class ScriptedHTTP:
    def __init__(self, steps):
        self.steps = list(steps)
        self.calls = []

    def request(self, method, url, **kwargs):
        parts = urlsplit(url)
        path = parts.path + ("?" + parts.query if parts.query else "")
        self.calls.append((method, path, json.loads(kwargs["data"]) if kwargs.get("data") else None))
        expected_method, expected_path, status, payload = self.steps.pop(0)
        assert (method, path) == (expected_method, expected_path)
        return SimpleNamespace(status_code=status, text=json.dumps(payload), json=lambda: payload)


def client_for(steps):
    http = ScriptedHTTP(steps)
    return Sub2ApiClient(Sub2ApiConfig(api_base="https://sub2.example.test", retries=1), http_client=http), http


@pytest.fixture(autouse=True)
def no_request_delay(monkeypatch):
    monkeypatch.setattr(Sub2ApiClient, "_request_interval", 0)
    monkeypatch.setattr(Sub2ApiClient, "_next_request", {})


@pytest.fixture
def oauth():
    return CodexOAuthResult(email="member@example.test", access_token="access", refresh_token="refresh",
                            id_token="", account_id="space-a", plan_type="team", expires_at="", last_refresh="")


def test_deleted_remote_account_is_created_and_returns_replacement_id(oauth):
    client, http = client_for([
        ("POST", UPDATE, 404, MISSING), ("GET", LIST, 200, page([])),
        ("POST", CREATE, 200, {"data": {"id": 900}}),
    ])
    result = client.push_oauth_result(oauth, existing_account_id="648", name="member")
    assert result["id"] == "900"
    assert result["replaced_id"] == "648"
    assert http.calls[-1][2]["credentials"]["chatgpt_account_id"] == "space-a"
    assert not http.steps


def test_recovery_reuses_exact_identity_beyond_first_page(oauth):
    client, http = client_for([
        ("POST", UPDATE, 404, MISSING),
        ("GET", LIST, 200, page([remote(50, email="other@example.test"), remote(51, wid="space-b"),
                                remote(52, type="apikey")], pages=2)),
        ("GET", "/api/v1/admin/accounts?page=2&page_size=200", 200, page([remote(901)], number=2, pages=2)),
        ("POST", "/api/v1/admin/accounts/901/apply-oauth-credentials", 200, {"data": {"id": 901}}),
    ])
    result = client.push_oauth_result(oauth, existing_account_id="648")
    assert result["id"] == "901" and result["updated"]
    assert not http.steps
    assert not any(path == CREATE for _, path, _ in http.calls)


@pytest.mark.parametrize("status,payload", [(401, {"message": "unauthorized"}), (403, {"message": "forbidden"}),
    (404, {"message": "route not found"}), (429, {"message": "rate limited"}), (500, {"message": "internal error"})])
def test_unrelated_errors_do_not_create_accounts(oauth, status, payload):
    client, http = client_for([("POST", UPDATE, status, payload)])
    with pytest.raises(ProtocolError) as caught:
        client.push_oauth_result(oauth, existing_account_id="648")
    assert caught.value.status == status
    assert len(http.calls) == 1


def test_successful_update_does_not_list_or_create(oauth):
    client, http = client_for([("POST", UPDATE, 200, {"data": {"id": 648}})])
    assert client.push_oauth_result(oauth, existing_account_id="648")["id"] == "648"
    assert len(http.calls) == 1


def test_invalid_lookup_response_cannot_trigger_duplicate_creation(oauth):
    client, http = client_for([("POST", UPDATE, 404, MISSING), ("GET", LIST, 200, {"data": {}})])
    with pytest.raises(ProtocolError):
        client.push_oauth_result(oauth, existing_account_id="648")
    assert len(http.calls) == 2


def test_create_without_id_is_not_reported_successful(oauth):
    client, _ = client_for([("GET", LIST, 200, page([])), ("POST", CREATE, 200, {"data": {}})])
    with pytest.raises(ProtocolError) as caught:
        client.push_oauth_result(oauth)
    assert caught.value.code == "sub2_account_id_missing"


@pytest.fixture
def push_context(tmp_path, monkeypatch):
    settings = load_settings(tmp_path)
    settings.env_path.write_text("SUB2API_API_BASE=https://sub2.example.test\nSUB2API_API_KEY=test-only\nAUTO_MANAGE_ENABLED=0\n", encoding="utf-8")
    monkeypatch.setattr(team_config, "CONFIG_DIR", settings.config_dir)
    monkeypatch.setattr(team_config, "CONFIG_FILE", settings.config_json_path)
    team_config.save_all({"active": "", "accounts": {}})
    db = AccountDB(settings.db_path)
    db.import_lines("member@example.test----password----JBSWY3DPEHPK3PXP")
    account = db.get_account_by_email("member@example.test")
    db.update_fields(account["id"], access_token="access", refresh_token="refresh", chatgpt_account_id="space-a",
                     team_account_id="space-a", sub2_account_id="648", sub2_status="active")
    seat_id = db.upsert_seat_credential(account["email"], "space-a", access_token="access", refresh_token="refresh",
        seat_status="active", plan_type="team", sub2_account_id="648", sub2_status="active")
    other = db.upsert_seat_credential("other@example.test", "space-b", access_token="other-access", refresh_token="other-refresh",
        seat_status="active", plan_type="team", sub2_account_id="700", sub2_status="active")
    def quota(**kwargs):
        return {"ok": True, "plan_type": "team", "allowed": True,
                "primary": {"remaining_percent": 90}, "secondary": {"remaining_percent": 80}}
    monkeypatch.setattr(scheduler, "query_codex_quota", quota)
    engine = MatrixEngine(settings, db, quota_fn=quota)
    yield SimpleNamespace(settings=settings, db=db, account=account, seat_id=seat_id, other=other, engine=engine)
    db.close()


@pytest.mark.parametrize("update_payload", [MISSING, APPLY_MISSING])
@pytest.mark.parametrize("entry", ["account", "matrix", "automatic"])
@pytest.mark.parametrize("create_status", [200, 503])
def test_every_push_path_persists_replacement_only_after_success(push_context, monkeypatch, entry, create_status, update_payload):
    ctx = push_context
    client, http = client_for([
        ("POST", UPDATE, 404, update_payload),
        *([("GET", DETAIL, 404, MISSING)] if update_payload == APPLY_MISSING else []),
        ("GET", LIST, 200, page([])),
        ("POST", CREATE, create_status, {"data": {"id": 900}} if create_status == 200 else {"message": "unavailable"}),
    ])
    monkeypatch.setattr(sub2_bridge, "Sub2ApiClient", lambda cfg: client)
    monkeypatch.setattr(webapp, "Sub2ApiClient", lambda cfg: client)
    before_other = ctx.db.get_seat_credential(ctx.other, include_secrets=True)
    scheduler = TeamBatchScheduler(ctx.settings, ctx.db, sub2_client_factory=lambda cfg: client)
    if entry == "account":
        if create_status == 200:
            scheduler._step_push_sub2(ctx.account["id"], retry_limit=0)
        else:
            with pytest.raises(ProtocolError):
                scheduler._step_push_sub2(ctx.account["id"], retry_limit=0)
        row = ctx.db.get_account(ctx.account["id"])
    else:
        if entry == "matrix":
            app = webapp.create_app(ctx.settings, db=ctx.db, scheduler=scheduler, matrix_engine=ctx.engine,
                                   start_auto_manager=False, start_proxy_chain=False)
            result = app.test_client().post("/api/matrix/push-sub2", json={"ids": [ctx.seat_id]}).get_json()
        else:
            result = SeatReconciler(ctx.settings, ctx.db, ctx.engine).push_unpushed_to_sub2(cred_ids=[ctx.seat_id])
        assert result["pushed"] == (1 if create_status == 200 else 0)
        assert bool(result["errors"]) == (create_status != 200)
        row = ctx.db.get_seat_credential(ctx.seat_id)
    assert row["sub2_account_id"] == ("900" if create_status == 200 else "648")
    if create_status == 200:
        assert row["sub2_status"] == "active" and row["sub2_error"] == ""
    assert ctx.db.get_seat_credential(ctx.other, include_secrets=True) == before_other
    assert not http.steps


def test_apply_missing_without_reason_confirms_detail_then_relinks(oauth):
    client, http = client_for([
        ("POST", UPDATE, 404, APPLY_MISSING), ("GET", DETAIL, 404, MISSING),
        ("GET", LIST, 200, page([remote(901)])),
        ("POST", "/api/v1/admin/accounts/901/apply-oauth-credentials", 200, {"data": {"id": 901}}),
    ])
    result = client.push_oauth_result(oauth, existing_account_id="648")
    assert result["id"] == "901" and result["replaced_id"] == "648"
    assert not http.steps
    assert not any(path == CREATE for _, path, _ in http.calls)


@pytest.mark.parametrize("status,payload", [
    (200, {"data": remote(648)}),
    (401, {"message": "unauthorized"}),
    (403, {"message": "forbidden"}),
    (404, {"message": "route not found"}),
    (404, APPLY_MISSING),
    (429, {"message": "rate limited"}),
    (500, {"message": "internal error"}),
])
def test_apply_missing_requires_explicit_detail_confirmation(oauth, status, payload):
    client, http = client_for([
        ("POST", UPDATE, 404, APPLY_MISSING), ("GET", DETAIL, status, payload),
    ])
    with pytest.raises(ProtocolError) as caught:
        client.push_oauth_result(oauth, existing_account_id="648")
    assert caught.value.status == (404 if status == 200 else status)
    assert len(http.calls) == 2 and not http.steps


@pytest.mark.parametrize("payload", [
    {"code": 404, "message": "Account not found", "reason": "ROUTE_NOT_FOUND"},
    {"code": 404, "message": "account not found"},
    {"code": 404, "message": "Account not found elsewhere"},
    {"code": "404", "message": "Account not found"},
])
def test_only_documented_apply_error_signature_allows_detail_check(oauth, payload):
    client, http = client_for([("POST", UPDATE, 404, payload)])
    with pytest.raises(ProtocolError):
        client.push_oauth_result(oauth, existing_account_id="648")
    assert len(http.calls) == 1


def test_missing_local_mapping_updates_remote_account_on_later_page(oauth):
    client, http = client_for([
        ("GET", LIST, 200, page([remote(50, wid="space-b"), remote(51, email="other@example.test"),
                                remote(52, type="apikey")], pages=2)),
        ("GET", "/api/v1/admin/accounts?page=2&page_size=200", 200, page([remote(901)], number=2, pages=2)),
        ("POST", "/api/v1/admin/accounts/901/apply-oauth-credentials", 200, {"data": {"id": 901}}),
    ])
    result = client.push_oauth_result(oauth)
    assert result["id"] == "901" and result["updated"]
    assert not http.steps and not any(path == CREATE for _, path, _ in http.calls)


@pytest.mark.parametrize("status,payload", [(200, {"data": {}}), (401, {}), (403, {}), (429, {}), (500, {})])
def test_missing_local_mapping_never_creates_after_lookup_failure(oauth, status, payload):
    client, http = client_for([("GET", LIST, status, payload)])
    with pytest.raises(ProtocolError):
        client.push_oauth_result(oauth)
    assert len(http.calls) == 1 and not http.steps
    assert http.calls[0][:2] == ("GET", LIST)


@pytest.mark.parametrize("field", ["email", "account_id"])
def test_missing_identity_does_not_create_unmatchable_account(oauth, field):
    from dataclasses import replace
    client, http = client_for([])
    with pytest.raises(ProtocolError) as caught:
        client.push_oauth_result(replace(oauth, **{field: ""}))
    assert caught.value.code == "sub2_identity_missing"
    assert not http.calls


def test_missing_local_mapping_creates_only_after_exact_identity_not_found(oauth):
    client, http = client_for([
        ("GET", LIST, 200, page([remote(50, wid="space-b"), remote(51, email="other@example.test")])),
        ("POST", CREATE, 200, {"data": {"id": 900}}),
    ])
    assert client.push_oauth_result(oauth)["id"] == "900"
    assert not http.steps


@pytest.mark.parametrize("entry", ["account", "matrix", "automatic"])
def test_missing_mapping_relinks_and_persists_on_every_push_path(push_context, monkeypatch, entry):
    ctx = push_context
    ctx.db.update_fields(ctx.account["id"], sub2_account_id="")
    ctx.db.upsert_seat_credential(ctx.account["email"], "space-a", sub2_account_id="")
    client, http = client_for([
        ("GET", LIST, 200, page([remote(901)])),
        ("POST", "/api/v1/admin/accounts/901/apply-oauth-credentials", 200, {"data": {"id": 901}}),
    ])
    monkeypatch.setattr(sub2_bridge, "Sub2ApiClient", lambda cfg: client)
    monkeypatch.setattr(webapp, "Sub2ApiClient", lambda cfg: client)
    scheduler = TeamBatchScheduler(ctx.settings, ctx.db, sub2_client_factory=lambda cfg: client)
    before_other = ctx.db.get_seat_credential(ctx.other, include_secrets=True)
    if entry == "account":
        scheduler._step_push_sub2(ctx.account["id"], retry_limit=0)
        row = ctx.db.get_account(ctx.account["id"])
    else:
        if entry == "matrix":
            app = webapp.create_app(ctx.settings, db=ctx.db, scheduler=scheduler, matrix_engine=ctx.engine,
                                   start_auto_manager=False, start_proxy_chain=False)
            result = app.test_client().post("/api/matrix/push-sub2", json={"ids": [ctx.seat_id]}).get_json()
        else:
            result = SeatReconciler(ctx.settings, ctx.db, ctx.engine).push_unpushed_to_sub2(cred_ids=[ctx.seat_id])
        assert result["pushed"] == 1 and not result["errors"]
        row = ctx.db.get_seat_credential(ctx.seat_id)
    assert row["sub2_account_id"] == "901" and row["sub2_status"] == "active"
    assert ctx.db.get_seat_credential(ctx.other, include_secrets=True) == before_other
    assert not http.steps


def test_concurrent_clients_create_identity_once_then_update(oauth):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    rows, creates, updates = [], [], []
    barrier = threading.Barrier(4)
    def request(method, url, **kwargs):
        path = urlsplit(url).path
        if method == "GET":
            payload = page(list(rows))
            time.sleep(0.03)
        elif path == CREATE:
            aid = 900 + len(creates)
            creates.append(aid)
            rows.append(remote(aid))
            payload = {"data": {"id": aid}}
        else:
            updates.append(path)
            payload = {"data": {}}
        return SimpleNamespace(status_code=200, text=json.dumps(payload), json=lambda: payload)
    def push(_):
        client = Sub2ApiClient(Sub2ApiConfig(api_base="https://sub2.example.test"),
                              http_client=SimpleNamespace(request=request))
        barrier.wait(timeout=5)
        return client.push_oauth_result(oauth)["id"]
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(push, range(4)))
    assert results == ["900"] * 4 and creates == [900]
    assert updates == ["/api/v1/admin/accounts/900/apply-oauth-credentials"] * 3


@pytest.mark.parametrize("status", [400, 404, 405, 422])
def test_account_push_failure_cannot_fall_back_to_callback_creation(push_context, status):
    ctx = push_context
    ctx.db.update_fields(ctx.account["id"], sub2_account_id="")
    ctx.db.upsert_seat_credential(ctx.account["email"], "space-a", sub2_account_id="")
    client, http = client_for([("GET", LIST, status, {"message": "lookup failed"})])
    scheduler = TeamBatchScheduler(ctx.settings, ctx.db, sub2_client_factory=lambda cfg: client)
    with pytest.raises(ProtocolError) as caught:
        scheduler._step_push_sub2(ctx.account["id"], retry_limit=0)
    assert caught.value.status == status
    assert len(http.calls) == 1 and http.calls[0][:2] == ("GET", LIST)
    assert ctx.db.get_account(ctx.account["id"])["sub2_account_id"] == ""
