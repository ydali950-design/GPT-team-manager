"""Every ordinary Team push measures the exact surviving credential before payload creation."""
import json
import socket
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from curl_cffi import requests

from src import sub2_bridge, webapp
from src.reconciler import SeatReconciler
from src.scheduler import TeamBatchScheduler
from src.sub2_bridge import Sub2ApiClient
from teamctl.vendor.oauth_protocol import CodexOAuthResult, ProtocolError
from test_sub2_recovery import CREATE, MISSING, UPDATE, page, push_context


ENTRIES = ("account", "matrix", "automatic")
CHANGES = ("seat_owner", "seat_created", "seat_updated", "seat_kicked", "seat_token", "seat_id_token",
           "seat_mapping", "account_token", "account_mapping", "account_workspace", "account_created",
           "delete_seat", "delete_account", "recreate_seat", "config", "cancel")


def measured(plan="business", remaining=42):
    return {"ok": True, "plan_type": plan, "allowed": remaining != 0, "limit_reached": remaining == 0,
            "primary": {"remaining_percent": remaining, "reset_at": 1900000000},
            "secondary": {"remaining_percent": remaining, "reset_at": 1900500000},
            "checked_at": "measured-at"}


def snapshot(ctx):
    return {table: [dict(row) for row in ctx.db._conn().execute(f"SELECT * FROM {table} ORDER BY id")]
            for table in ("child_accounts", "seat_credentials")}


@pytest.fixture(autouse=True)
def deny_real_network(monkeypatch):
    def denied(*args, **kwargs):
        pytest.fail("Real network is forbidden in Team push tests")
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setattr(requests.Session, "request", denied)


@pytest.fixture
def push_case(push_context, monkeypatch):
    ctx = push_context
    ctx.db.update_fields(ctx.account["id"], plan_type="team")
    ctx.events, ctx.queries, ctx.requests, ctx.fetches = [], [], [], []
    ctx.quota_result = measured()
    ctx.quota_hook = lambda: None
    ctx.request_hook = lambda method, path: None
    ctx.remote_missing = False
    ctx.remote_failure = False

    def quota(**kwargs):
        ctx.events.append("quota")
        ctx.queries.append(kwargs)
        ctx.quota_hook()
        if isinstance(ctx.quota_result, Exception):
            raise ctx.quota_result
        return ctx.quota_result

    def request(method, url, **kwargs):
        path = urlsplit(url).path
        body = json.loads(kwargs["data"]) if kwargs.get("data") else None
        ctx.events.append("request")
        ctx.requests.append((method, path, body))
        ctx.request_hook(method, path)
        if method == "GET":
            assert path == CREATE
            payload, status = page([]), 200
        elif ctx.remote_missing and path == UPDATE:
            payload, status = MISSING, 404
        elif ctx.remote_failure:
            payload, status = {"message": "unavailable"}, 503
        else:
            assert path in (UPDATE, CREATE)
            payload, status = {"data": {"id": 648 if path == UPDATE else 900}}, 200
        return SimpleNamespace(status_code=status, text=json.dumps(payload), json=lambda: payload)

    def factory(cfg):
        return Sub2ApiClient(cfg, http_client=SimpleNamespace(request=request))

    def forbidden_fetch(**kwargs):
        pytest.fail("Existing OAuth must never trigger a new login")

    ctx.runner = TeamBatchScheduler(ctx.settings, ctx.db, quota_fn=quota, oauth_fetcher=forbidden_fetch,
                                    sub2_client_factory=factory, callback_runner=forbidden_fetch)
    ctx.engine._quota_fn = quota
    monkeypatch.setattr(sub2_bridge, "Sub2ApiClient", factory)
    monkeypatch.setattr(webapp, "Sub2ApiClient", factory)
    monkeypatch.setattr(Sub2ApiClient, "_request_interval", 0)
    monkeypatch.setattr(Sub2ApiClient, "_next_request", {})
    save_quota = ctx.db.save_seat_push_quota

    def save(expected, quota, **kwargs):
        ctx.events.append("save")
        return save_quota(expected, quota, **kwargs)
    monkeypatch.setattr(ctx.db, "save_seat_push_quota", save)

    def invoke(entry, *, ids=None, body=None):
        ctx.stop = ctx.runner._stop_event if entry == "account" else ctx.engine._stop_event
        if entry == "account":
            try:
                ctx.runner._step_push_sub2(ctx.account["id"], retry_limit=0)
            except ProtocolError as exc:
                ctx.exception = exc
                return {"pushed": 0, "errors": [str(exc)]}
            return {"pushed": 1, "errors": []}
        if entry == "automatic":
            return SeatReconciler(ctx.settings, ctx.db, ctx.engine).push_unpushed_to_sub2(
                cred_ids=[ctx.seat_id] if ids is None else ids)
        app = webapp.create_app(ctx.settings, db=ctx.db, scheduler=ctx.runner, matrix_engine=ctx.engine,
                                start_auto_manager=False, start_proxy_chain=False)
        response = app.test_client().post("/api/matrix/push-sub2", json=body if body is not None else {
            "ids": [ctx.seat_id] if ids is None else ids})
        assert response.status_code == 200
        return response.get_json()
    ctx.invoke = invoke
    return ctx


def change(ctx, kind):
    account_id, email = ctx.account["id"], ctx.account["email"]
    if kind in {"seat_owner", "seat_created", "seat_updated", "seat_id_token"}:
        field, value = {"seat_owner": ("account_id", "new-owner"), "seat_created": ("created_at", "recreated-at"),
                        "seat_updated": ("updated_at", "updated-after-start"),
                        "seat_id_token": ("id_token", "new-id-token")}[kind]
        with ctx.db._conn() as conn:
            conn.execute(f"UPDATE seat_credentials SET {field}=? WHERE id=?", (value, ctx.seat_id))
    elif kind == "seat_kicked":
        ctx.db.upsert_seat_credential(email, "space-a", seat_status="kicked")
    elif kind == "seat_token":
        ctx.db.upsert_seat_credential(email, "space-a", access_token="rotated-access")
    elif kind == "seat_mapping":
        ctx.db.upsert_seat_credential(email, "space-a", sub2_account_id="999")
    elif kind in {"account_token", "account_mapping", "account_workspace"}:
        fields = {"account_token": {"refresh_token": "rotated-refresh"},
                  "account_mapping": {"sub2_account_id": "999"},
                  "account_workspace": {"chatgpt_account_id": "space-new"}}[kind]
        ctx.db.update_fields(account_id, **fields)
    elif kind == "account_created":
        with ctx.db._conn() as conn:
            conn.execute("UPDATE child_accounts SET created_at=? WHERE id=?", ("recreated-account", account_id))
    elif kind == "delete_seat":
        ctx.db.delete_seat_credentials([ctx.seat_id])
    elif kind == "delete_account":
        ctx.db.delete_accounts([account_id])
    elif kind == "recreate_seat":
        seat = dict(ctx.db._conn().execute("SELECT * FROM seat_credentials WHERE id=?", (ctx.seat_id,)).fetchone())
        ctx.db.delete_seat_credentials([ctx.seat_id])
        ctx.db.clear_local_deletions([email])
        seat["created_at"], seat["updated_at"] = "recreated-at", "recreated-at"
        with ctx.db._conn() as conn:
            conn.execute(f"INSERT INTO seat_credentials ({','.join(seat)}) VALUES ({','.join('?' for _ in seat)})",
                         tuple(seat.values()))
    elif kind == "config":
        ctx.settings.env_path.write_text("SUB2API_API_BASE=https://other.example.test\nSUB2API_API_KEY=other-key\n",
                                         encoding="utf-8")
    elif kind == "cancel":
        ctx.stop.set()
    else:
        raise AssertionError(kind)
    ctx.after_change = snapshot(ctx)


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("plan", ["team", "business", "enterprise", "self_serve_business_prolite"])
@pytest.mark.parametrize("remaining", [0, 42])
def test_quota_then_store_then_payload_uses_measured_plan(push_case, entry, plan, remaining):
    ctx = push_case
    ctx.quota_result = measured(plan, remaining)
    before_other = ctx.db.get_seat_credential(ctx.other, include_secrets=True)

    def before_request(method, path):
        for row in (ctx.db.get_seat_credential(ctx.seat_id), ctx.db.get_account(ctx.account["id"])):
            assert row["plan_type"] == plan and row["quota_ok"] == 1
            assert row["quota_5h_pct"] == row["quota_7d_pct"] == remaining
            assert row["quota_allowed"] == int(remaining != 0)
            assert row["quota_checked_at"] == "measured-at"
    ctx.request_hook = before_request
    assert ctx.invoke(entry)["pushed"] == 1
    assert ctx.events == ["quota", "save", "request"]
    assert ctx.queries == [{"access_token": "access", "chatgpt_account_id": "space-a", "proxy": ""}]
    assert ctx.requests[0][2]["credentials"]["plan_type"] == plan
    assert ctx.requests[0][2]["credentials"]["chatgpt_account_id"] == "space-a"
    assert ctx.db.get_seat_credential(ctx.other, include_secrets=True) == before_other


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("failure", [None, {"ok": False}, {"ok": True, "plan_type": "free"},
                                     ProtocolError("quota denied", code="quota_http_401", status=401),
                                     RuntimeError("quota failed")])
def test_failed_quota_blocks_every_remote_request_and_retains_tokens(push_case, entry, failure):
    ctx = push_case
    ctx.quota_result = failure
    assert ctx.invoke(entry)["pushed"] == 0
    assert ctx.events == ["quota"] and not ctx.requests
    for row in (ctx.db.get_seat_credential(ctx.seat_id, include_secrets=True),
                ctx.db.get_account(ctx.account["id"], include_secrets=True)):
        assert row["access_token"] == "access" and row["refresh_token"] == "refresh"
        assert row["plan_type"] == "team" and row["quota_ok"] == 0
        assert row["sub2_account_id"] == "648"


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("kind", CHANGES)
def test_state_changed_during_quota_blocks_remote_and_all_stale_writes(push_case, entry, kind):
    ctx = push_case
    ctx.quota_hook = lambda: change(ctx, kind)
    assert ctx.invoke(entry)["pushed"] == 0
    assert not ctx.requests and ctx.events == ["quota"]
    assert snapshot(ctx) == ctx.after_change


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("kind", CHANGES)
@pytest.mark.parametrize("remote_failure", [False, True])
def test_success_and_error_cannot_overwrite_changed_or_recreated_rows(push_case, entry, kind, remote_failure):
    ctx = push_case
    ctx.remote_failure = remote_failure
    ctx.request_hook = lambda method, path: change(ctx, kind)
    assert ctx.invoke(entry)["pushed"] == 0
    assert len(ctx.requests) == 1
    assert snapshot(ctx) == ctx.after_change


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("kind", ["config", "seat_mapping", "seat_owner", "delete_seat", "recreate_seat", "cancel"])
def test_remote_id_recovery_rechecks_after_lookup_before_create(push_case, entry, kind):
    ctx = push_case
    ctx.remote_missing = True
    ctx.request_hook = lambda method, path: change(ctx, kind) if method == "GET" else None
    assert ctx.invoke(entry)["pushed"] == 0
    assert [(method, path) for method, path, _ in ctx.requests] == [("POST", UPDATE), ("GET", CREATE)]
    assert snapshot(ctx) == ctx.after_change


@pytest.mark.parametrize("entry", ["matrix", "automatic"])
@pytest.mark.parametrize("ids", [[], ["nonexistent"]])
def test_empty_or_missing_selection_does_not_measure_or_push_the_pool(push_case, entry, ids):
    ctx = push_case
    assert ctx.invoke(entry, ids=ids)["pushed"] == 0
    assert ctx.events == []


@pytest.mark.parametrize("entry", ["matrix", "automatic"])
def test_missing_seat_oauth_never_triggers_fetch_or_remote_request(push_case, entry):
    ctx = push_case
    ctx.db.upsert_seat_credential(ctx.account["email"], "space-a", refresh_token="")
    assert ctx.invoke(entry)["pushed"] == 0
    assert ctx.events == []


def test_existing_token_uses_its_exact_account_id_instead_of_selected_team(push_case):
    ctx = push_case
    ctx.db.update_fields(ctx.account["id"], team_account_id="different-current-team")
    assert ctx.invoke("account")["pushed"] == 1
    assert ctx.queries[0]["chatgpt_account_id"] == "space-a"
    assert ctx.requests[0][2]["credentials"]["chatgpt_account_id"] == "space-a"


def test_conflicting_initial_mapping_is_not_silently_replaced(push_case):
    ctx = push_case
    ctx.db.update_fields(ctx.account["id"], sub2_account_id="")
    before = snapshot(ctx)
    assert ctx.invoke("account")["pushed"] == 0
    assert not ctx.events and snapshot(ctx) == before


@pytest.mark.parametrize("has_oauth", [False, True])
def test_account_id_is_not_case_matched_to_a_different_seat_identity(push_case, has_oauth):
    ctx = push_case
    fields = {"team_account_id": "Space-A", "chatgpt_account_id": "Space-A"}
    if not has_oauth:
        fields.update(access_token="", refresh_token="")
    ctx.db.update_fields(ctx.account["id"], **fields)
    before = snapshot(ctx)
    assert ctx.invoke("account")["pushed"] == 0
    assert not ctx.events and snapshot(ctx) == before


def prepare_missing_oauth(ctx, remote_id):
    ctx.db.update_fields(ctx.account["id"], access_token="", refresh_token="", sub2_account_id=remote_id)
    ctx.db.upsert_seat_credential(ctx.account["email"], "space-a", access_token="", refresh_token="",
                                  sub2_account_id=remote_id)

    def fetch(**kwargs):
        ctx.events.append("fetch")
        ctx.fetches.append(kwargs)
        assert kwargs["target_workspace_id"] == "space-a" and kwargs["email"] == ctx.account["email"]
        assert not ctx.requests
        return CodexOAuthResult(email=ctx.account["email"], access_token="fresh-access", refresh_token="fresh-refresh",
                                id_token="fresh-id", account_id="space-a", plan_type="team",
                                expires_at="2099-01-01T00:00:00Z", last_refresh="fresh-at")
    ctx.runner._oauth_fetcher = fetch


@pytest.mark.parametrize("remote_id", ["", "648"])
@pytest.mark.parametrize("quota_failure", [False, True])
def test_missing_oauth_fetches_targeted_persists_measures_then_pushes(push_case, remote_id, quota_failure):
    ctx = push_case
    prepare_missing_oauth(ctx, remote_id)
    if quota_failure:
        ctx.quota_result = ProtocolError("quota unavailable", code="quota_http_401", status=401)

    def during_quota():
        for row in (ctx.db.get_account(ctx.account["id"], include_secrets=True),
                    ctx.db.get_seat_credential(ctx.seat_id, include_secrets=True)):
            assert row["access_token"] == "fresh-access" and row["refresh_token"] == "fresh-refresh"
        assert not ctx.requests
    ctx.quota_hook = during_quota
    assert ctx.invoke("account")["pushed"] == int(not quota_failure)
    assert ctx.events[:2] == ["fetch", "quota"]
    assert ctx.queries[0]["access_token"] == "fresh-access"
    if quota_failure:
        assert not ctx.requests
        ctx.quota_result = measured()
        assert ctx.invoke("account")["pushed"] == 1
    assert len(ctx.fetches) == 1
    assert all(body["credentials"]["plan_type"] == "business" for method, path, body in ctx.requests if method == "POST")


@pytest.mark.parametrize("kind", CHANGES)
def test_missing_oauth_fetch_cannot_write_after_local_change(push_case, kind):
    ctx = push_case
    prepare_missing_oauth(ctx, "")
    fetch = ctx.runner._oauth_fetcher

    def changed_fetch(**kwargs):
        result = fetch(**kwargs)
        change(ctx, kind)
        return result
    ctx.runner._oauth_fetcher = changed_fetch
    assert ctx.invoke("account")["pushed"] == 0
    assert ctx.events == ["fetch"]
    assert snapshot(ctx) == ctx.after_change


@pytest.mark.parametrize("field,value", [("email", "wrong@example.test"), ("account_id", "space-other"),
                                        ("access_token", ""), ("refresh_token", "")])
def test_missing_oauth_rejects_wrong_identity_or_incomplete_fetch(push_case, field, value):
    from dataclasses import replace
    ctx = push_case
    prepare_missing_oauth(ctx, "")
    fetch = ctx.runner._oauth_fetcher
    ctx.runner._oauth_fetcher = lambda **kwargs: replace(fetch(**kwargs), **{field: value})
    assert ctx.invoke("account")["pushed"] == 0
    assert ctx.events == ["fetch"]
    assert ctx.db.get_account(ctx.account["id"], include_secrets=True)["access_token"] == ""


def test_quota_failure_in_scheduler_job_preserves_fresh_credentials_and_active_seat(push_case):
    ctx = push_case
    prepare_missing_oauth(ctx, "")
    ctx.quota_result = ProtocolError("account_deactivated", code="account_deactivated", status=401)
    assert not ctx.runner._run_one_item({"id": ctx.account["id"], "mode": "push_sub2"}, retry_limit=0)
    row = ctx.db.get_seat_credential(ctx.seat_id, include_secrets=True)
    assert row["access_token"] == "fresh-access" and row["seat_status"] == "active"
    assert ctx.db.get_account(ctx.account["id"])["error_code"] == "account_deactivated"
    assert not ctx.requests
