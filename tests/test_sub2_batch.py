"""Selection, rate limits and background delivery without contacting upstream services."""
import json
import threading
from email.utils import formatdate
from types import SimpleNamespace

import pytest

from src import sub2_bridge, webapp
from src.sub2_bridge import Sub2ApiClient, Sub2ApiConfig
from teamctl.vendor.oauth_protocol import ProtocolError
from test_sub2_recovery import push_context


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=1000.0, waits=[])
    def sleep(delay):
        clock.waits.append(delay)
        clock.now += delay
    monkeypatch.setattr(sub2_bridge.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(sub2_bridge.time, "time", lambda: clock.now)
    monkeypatch.setattr(sub2_bridge.time, "sleep", sleep)
    monkeypatch.setattr(Sub2ApiClient, "_next_request", {})
    return clock


def limited_client(clock, responses):
    calls = []
    def request(method, url, **kw):
        calls.append((clock.now, method, url, kw.get("data")))
        status, headers = responses.pop(0)
        return SimpleNamespace(status_code=status, headers=headers, text="rate limited",
                               json=lambda: {"message": "rate limited"} if status == 429 else {"data": {"id": 10}})
    return Sub2ApiClient(Sub2ApiConfig(api_base="https://sub2.test"),
                        http_client=SimpleNamespace(request=request)), calls


@pytest.mark.parametrize("header", ["10", formatdate(1010, usegmt=True)])
def test_429_waits_then_retries_same_payload(clock, header):
    client, calls = limited_client(clock, [(429, {"Retry-After": header}), (200, {})])
    progress = []
    client.on_rate_limit = lambda delay, attempt: progress.append((delay, attempt))
    assert client._request_json("POST", "/api/v1/admin/accounts", {"name": "selected"})["data"]["id"] == 10
    assert calls[1][0] - calls[0][0] == 10
    assert calls[0][1:] == calls[1][1:]
    assert progress == [(10, 1)]


def test_429_without_header_has_bounded_exponential_cooldown(clock):
    client, calls = limited_client(clock, [(429, {})] * 4)
    with pytest.raises(ProtocolError) as err:
        client._request_json("POST", "/api/v1/admin/accounts", {})
    assert err.value.status == 429
    assert [c[0] for c in calls] == [1000, 1060, 1180, 1420]
    assert len(calls) == 4


def test_request_budget_and_cooldown_are_shared_between_clients(clock):
    first, one = limited_client(clock, [(429, {"Retry-After": "10"})])
    first.cfg.retries = 1
    second, two = limited_client(clock, [(200, {}), (200, {})])
    with pytest.raises(ProtocolError):
        first._request_json("POST", "/api/v1/admin/accounts", {})
    second._request_json("GET", "/api/v1/admin/accounts")
    second._request_json("GET", "/api/v1/admin/accounts")
    assert [x[0] for x in one + two] == [1000, 1010, 1011]


def test_stop_during_cooldown_prevents_next_request(clock):
    client, calls = limited_client(clock, [(429, {"Retry-After": "100"})])
    client.cancel_event = threading.Event()
    client.on_rate_limit = lambda *_: client.cancel_event.set()
    with pytest.raises(ProtocolError) as err:
        client._request_json("POST", "/api/v1/admin/accounts", {})
    assert err.value.code == "sub2_cancelled" and len(calls) == 1


@pytest.mark.parametrize("status", [401, 403, 404, 500, 503])
def test_other_statuses_are_not_replayed_as_rate_limits(clock, status):
    client, calls = limited_client(clock, [(status, {})])
    with pytest.raises(ProtocolError) as err:
        client._request_json("POST", "/api/v1/admin/accounts", {})
    assert err.value.status == status and len(calls) == 1


@pytest.fixture
def job(push_context, monkeypatch):
    ctx = push_context
    queued, pushed = [], []
    real_thread = threading.Thread
    def spawn(*args, **kwargs):
        if kwargs.get("name") in {"Sub2Push", "SeatReconciler", "MatrixRun-full"}:
            return SimpleNamespace(start=lambda: queued.append(kwargs["target"]))
        return real_thread(*args, **kwargs)
    def push(oauth, **kwargs):
        pushed.append((oauth.email, oauth.account_id))
        return {"id": "900"}
    client = SimpleNamespace(push_oauth_result=push)
    monkeypatch.setattr(webapp.threading, "Thread", spawn)
    monkeypatch.setattr(webapp, "Sub2ApiClient", lambda cfg: client)
    app = webapp.create_app(ctx.settings, db=ctx.db, matrix_engine=ctx.engine,
                           start_auto_manager=False, start_proxy_chain=False)
    ctx.http, ctx.queued, ctx.pushed, ctx.client = app.test_client(), queued, pushed, client
    return ctx


def start(job, **body):
    return job.http.post("/api/matrix/push-sub2", json={"background": True, **body})


def test_selected_accounts_resolve_all_their_seats_and_never_other_accounts(job):
    job.db.upsert_seat_credential(job.account["email"], "space-c", seat_status="active", plan_type="team",
                                  access_token="a", refresh_token="r")
    r = start(job, account_ids=[job.account["id"], job.account["id"]])
    assert r.status_code == 200 and r.json["total"] == 2 and r.json["started"]
    assert job.pushed == []  # HTTP returns before any slow remote request.
    assert job.engine.status()["active"]
    job.queued.pop()()
    assert set(job.pushed) == {(job.account["email"], "space-a"), (job.account["email"], "space-c")}
    assert job.engine.status()["sub2_result"]["pushed"] == 2


def test_selected_no_oauth_is_reported_without_falling_back_to_all(job):
    job.db.import_lines("missing@example.test----pw----JBSWY3DPEHPK3PXP")
    aid = job.db.get_account_by_email("missing@example.test")["id"]
    response = start(job, account_ids=[aid])
    assert response.json["total"] == 0 and response.json["skipped_accounts"] == 1
    job.queued.pop()()
    assert job.pushed == [] and "missing@example.test" in job.engine.status()["sub2_result"]["skipped_details"][0]


@pytest.mark.parametrize("body", [{"account_ids": []}, {"account_ids": "x"}, {"ids": [None]},
                                  {"account_ids": ["x"], "ids": ["y"]}])
def test_invalid_selection_cannot_broaden_scope(job, body):
    assert start(job, **body).status_code == 400
    assert not job.queued and not job.pushed


def test_workspace_filter_is_applied_to_selected_accounts(job):
    assert start(job, account_ids=[job.account["id"]], workspace_id="space-b").json["total"] == 0
    job.queued.pop()()
    assert not job.pushed


def test_large_batch_has_no_20_or_100_item_limit_and_counts_every_error(job):
    job.db.import_lines("\n".join(f"m{i}@example.test----password----JBSWY3DPEHPK3PXP" for i in range(125)))
    ids = [job.db.upsert_seat_credential(f"m{i}@example.test", "space-many", seat_status="active", plan_type="team",
                                       access_token="a", refresh_token="r") for i in range(125)]
    def fail(oauth, **kw):
        job.pushed.append(oauth.email)
        if int(oauth.email[1:].split("@")[0]) < 30:
            raise ProtocolError("limited", status=429)
        return {"id": "new"}
    job.client.push_oauth_result = fail
    assert start(job, ids=ids).json["total"] == 125
    job.queued.pop()()
    result = job.engine.status()["sub2_result"]
    assert result["processed"] == 125 and result["pushed"] == 95
    assert result["failed"] == len(result["errors"]) == 30
    assert len(job.pushed) == 125


def test_duplicate_start_is_rejected_and_stop_preserves_unprocessed_rows(job):
    before = job.db.get_seat_credential(job.seat_id, include_secrets=True)
    assert start(job, ids=[job.seat_id]).json["started"]
    assert start(job, ids=[job.seat_id]).status_code == 409
    job.http.post("/api/matrix/stop")
    job.queued.pop()()
    assert job.engine.status()["sub2_result"]["cancelled"] == 1
    assert job.db.get_seat_credential(job.seat_id, include_secrets=True) == before
    assert not job.pushed
    assert start(job, ids=[job.seat_id]).json["started"]
    job.queued.pop()()
    assert len(job.pushed) == 1


def test_kicked_while_queued_is_not_pushed_or_reactivated(job):
    start(job, ids=[job.seat_id])
    job.db.upsert_seat_credential(job.account["email"], "space-a", seat_status="kicked")
    job.queued.pop()()
    assert not job.pushed
    assert job.db.get_seat_credential(job.seat_id)["seat_status"] == "kicked"


def test_new_push_has_no_ui_page_limit(job):
    for i in range(2002):
        job.db.upsert_seat_credential(f"all{i}@example.test", "space-a", seat_status="active", plan_type="team",
                                      access_token="a", refresh_token="r")
    assert start(job).json["total"] == 2004
    job.engine.stop()
    job.queued.pop()()


@pytest.mark.parametrize("route,body", [("/api/reconcile/run", {}), ("/api/matrix/run", {"mode": "full"})])
def test_full_reserves_push_lock_before_worker_starts_and_preserves_stop(job, route, body):
    assert job.http.post(route, json=body).json["started"]
    assert start(job, ids=[job.seat_id]).status_code == 409
    job.http.post("/api/reconcile/stop")
    job.queued.pop()()
    assert job.engine._stop_event.is_set()
    assert not job.engine.status()["active"]
    assert not job.engine._run_lock.locked()
    assert not job.pushed
    assert start(job, ids=[job.seat_id]).json["started"]
    job.queued.pop()()
    assert len(job.pushed) == 1


def test_direct_full_job_cannot_clear_push_cancellation(job):
    from src.reconciler import SeatReconciler
    assert start(job, ids=[job.seat_id]).json["started"]
    job.engine.stop()
    full = SeatReconciler(job.settings, job.db, job.engine)
    assert full.run_full()["busy"]
    assert job.engine._stop_event.is_set()
    job.queued.pop()()
    assert not job.pushed


@pytest.mark.parametrize("route,body", [("/api/reconcile/run", {}), ("/api/matrix/run", {"mode": "full"}),
                                      ("/api/matrix/push-sub2", {"background": True})])
def test_failed_thread_start_releases_reservation(job, monkeypatch, route, body):
    def fail():
        raise RuntimeError("thread unavailable")
    monkeypatch.setattr(webapp.threading, "Thread", lambda **kw: SimpleNamespace(start=fail))
    assert job.http.post(route, json=body).status_code == 500
    assert not job.engine.status()["active"] and not job.engine._run_lock.locked()


def test_error_details_and_state_never_echo_oauth_or_api_credentials(job):
    secrets = ["sensitive-access-111", "sensitive-refresh-222", "sensitive-id-333", "test-only"]
    job.db.upsert_seat_credential(job.account["email"], "space-a", access_token=secrets[0],
                                  refresh_token=secrets[1], id_token=secrets[2])
    def fail(*args, **kw):
        raise ProtocolError("remote response " + " ".join(secrets) + "x" * 2000, status=400)
    job.client.push_oauth_result = fail
    start(job, ids=[job.seat_id])
    job.queued.pop()()
    result = job.engine.status()["sub2_result"]
    assert result["failed"] == 1 and len(result["errors"][0]) < 600
    exposed = job.http.get("/api/matrix/credentials").get_data(as_text=True)
    assert all(secret not in exposed for secret in secrets)
    assert "[已隐藏]" in result["errors"][0]


def test_http_error_redacts_nested_credentials_before_leaving_client(clock):
    secrets = ["at-private-value", "rt-private-value", "id-private-value", "api-private-value"]
    def request(*args, **kw):
        return SimpleNamespace(status_code=400, text="", json=lambda: {"message": " ".join(secrets)})
    client = Sub2ApiClient(Sub2ApiConfig(api_base="https://sub2.test", api_key=secrets[3]),
                          http_client=SimpleNamespace(request=request))
    with pytest.raises(ProtocolError) as exc:
        client._request_json("POST", "/api/v1/admin/accounts", {
            "credentials": dict(zip(("access_token", "refresh_token", "id_token"), secrets[:3]))})
    assert all(s not in str(exc.value) for s in secrets)
    assert "HTTP 400" in str(exc.value)

