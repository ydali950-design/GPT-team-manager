"""Enable remote scheduling only after healing succeeds, with durable safe retries."""
from copy import deepcopy
import json
from types import SimpleNamespace
from urllib.parse import urlsplit
from unittest.mock import Mock

import pytest

from src.config import load_settings
from src.sub2_bridge import Sub2ApiClient
from src import sub2_bridge
from test_sub2_healer import case, run, state, remote, EMAIL
from test_plus_service import plus, run as run_plus
from teamctl.vendor.oauth_protocol import ProtocolError


CONFIG = dict(enabled=False, interval_seconds=300, concurrency=1)
KEY = "SUB2_HEAL_ENABLE_SCHEDULING"


def enable(case):
    case.healer.configure(**CONFIG, enable_scheduling=True)


def transport(case):
    calls = []

    def set_schedulable(sid, value=True, *, before_request=None, before_send=None):
        assert case.fake.tests == [sid] or case.fake.tests == [sid, sid]
        if before_request is not None and not before_request():
            raise ProtocolError("stopped", code="sub2_push_cancelled")
        if before_send is not None and not before_send():
            raise ProtocolError("stopped", code="sub2_push_cancelled")
        calls.append((sid, value))
        row = next(row for row in case.fake.rows if str(row["id"]) == sid)
        row["schedulable"] = value
        return {"code": 0, "data": deepcopy(row)}

    case.fake.set_schedulable = Mock(side_effect=set_schedulable)
    return calls


def test_config_defaults_off_persists_and_old_clients_do_not_reset(case):
    assert case.healer.status()["enable_scheduling"] is False
    transport(case)
    for value in (True, False, True):
        response = case.client.post("/api/sub2/healer/config", json={**CONFIG, "enable_scheduling": value})
        assert response.status_code == 200
        assert response.get_json()["healer"]["enable_scheduling"] is value
        assert load_settings(case.settings.project_root).get_bool(KEY) is value
        assert case.client.get("/api/sub2/healer").get_json()["healer"]["enable_scheduling"] is value
    assert case.client.post("/api/sub2/healer/config", json=CONFIG).status_code == 200
    assert case.healer.status()["enable_scheduling"] is True
    case.fake.set_schedulable.assert_not_called()


@pytest.mark.parametrize("value", [None, "true", "false", 0, 1, [], {}])
def test_invalid_config_is_atomic(case, value):
    enable(case)
    before = case.settings.env_path.read_bytes()
    response = case.client.post("/api/sub2/healer/config", json={**CONFIG, "enable_scheduling": value})
    assert response.status_code == 400
    assert case.settings.env_path.read_bytes() == before


def test_default_preserves_remote_disabled(case):
    calls = transport(case)
    assert run(case)["succeeded"] == 1
    assert not calls and not case.fake.rows[0]["schedulable"]
    assert "保持停用" in state(case)["message"]


@pytest.mark.parametrize("mode", ["heal", "patrol"])
def test_verified_team_original_id_is_enabled_and_reflected_immediately(case, mode):
    enable(case)
    calls = transport(case)
    result = run(case) if mode == "heal" else case.healer.start("patrol", background=False)
    assert result["succeeded"] == 1
    assert calls == [("101", True)]
    assert state(case)["state"] == "healthy" and state(case)["schedulable"] is True
    assert "调度已启用" in state(case)["message"]
    assert case.fake.rows[0]["group_ids"] == [7] and case.fake.rows[0]["priority"] == 17
    assert case.fake.applied[0][0] == "101"


def test_plus_healing_also_enables_original_account_without_team_actions(plus):
    enable(plus)
    calls = transport(plus)
    plus.healer._workspace_probe = Mock(side_effect=AssertionError("no team probe"))
    plus.healer._membership_reader = Mock(side_effect=AssertionError("no membership mutation"))
    assert run_plus(plus, "heal")["succeeded"] == 1
    assert calls == [("101", True)]
    assert state(plus)["schedulable"] is True
    plus.healer._workspace_probe.assert_not_called()
    plus.healer._membership_reader.assert_not_called()


def test_already_schedulable_is_not_written_again(case):
    enable(case)
    calls = transport(case)
    case.fake.rows[0]["schedulable"] = True
    assert run(case)["succeeded"] == 1
    assert not calls and state(case)["schedulable"] is True


@pytest.mark.parametrize("mode", ["sync", "heal", "patrol"])
def test_healthy_disabled_accounts_not_bulk_enabled(case, mode):
    enable(case)
    calls = transport(case)
    case.fake.rows[0].update(status="active", error_message="")
    result = run(case) if mode == "heal" else case.healer.start(mode, background=False)
    assert result["succeeded"] == 0
    assert not calls and not case.fake.applied and not case.fake.tests


@pytest.mark.parametrize("stage", ["quota", "apply", "test", "unknown_test", "failed_test"])
def test_failed_healing_never_enables(case, stage):
    enable(case)
    calls = transport(case)
    error = ProtocolError("temporary", code="network_error")
    if stage == "quota":
        case.healer.matrix._quota_fn.side_effect = error
    elif stage == "apply":
        case.fake.apply_error = error
    elif stage == "test":
        case.fake.test_error = error
    else:
        case.fake.test_result = dict(ok=None if stage == "unknown_test" else False, health="error", message="failed")
    assert run(case)["succeeded"] == 0
    assert not calls and not case.fake.rows[0]["schedulable"]


def test_enable_failure_retries_only_verification_and_scheduling_after_restart(case):
    enable(case)
    calls = transport(case)
    implementation = case.fake.set_schedulable.side_effect
    case.fake.set_schedulable.side_effect = ProtocolError("timeout secret-api-key new-at", code="timeout")
    assert run(case)["failed"] == 1
    assert state(case)["state"] == "pending_verification"
    assert "启用调度未完成" in state(case)["message"]
    assert "secret-api-key" not in str(case.healer.snapshot()) and "new-at" not in str(case.healer.snapshot())
    assert state(case)["last_healed_at"] == ""
    case.healer.settings = load_settings(case.settings.project_root)
    case.fake.set_schedulable.side_effect = implementation
    case.clock.now += 901
    assert run(case)["succeeded"] == 1
    assert calls == [("101", True)]
    assert case.fake.tests == ["101", "101"] and len(case.fake.applied) == 1
    case.healer._token_refresher.assert_called_once()
    case.healer._oauth_fetcher.assert_not_called()


def test_unconfirmed_remote_readback_stays_pending(case):
    enable(case)
    transport(case)
    case.fake.set_schedulable.side_effect = lambda *args, **kwargs: {"code": 0, "data": {"id": 101, "schedulable": True}}
    assert run(case)["failed"] == 1
    assert state(case)["state"] == "pending_verification" and state(case)["schedulable"] is False


@pytest.mark.parametrize("change", ["remote_email", "remote_space", "remote_deleted", "local_deleted", "kicked",
                                     "mapping", "credential", "multi", "rate_limit", "deactivated", "missing_flag"])
def test_identity_or_health_change_during_test_blocks_enable(case, change):
    enable(case)
    calls = transport(case)
    original = case.fake.test_account

    def after_test(*args, **kwargs):
        result = original(*args, **kwargs)
        if change == "remote_email":
            case.fake.rows[0]["credentials"]["email"] = "other@example.test"
        elif change == "remote_space":
            case.fake.rows[0]["credentials"]["chatgpt_account_id"] = "different-space"
        elif change == "remote_deleted":
            case.fake.rows.clear()
        elif change == "local_deleted":
            case.db.delete_accounts([case.aid])
        elif change == "kicked":
            case.db.upsert_seat_credential(EMAIL, "space-a", seat_status="kicked")
        elif change == "mapping":
            case.db.upsert_seat_credential(EMAIL, "space-a", sub2_account_id="102")
        elif change == "credential":
            case.db.upsert_seat_credential(EMAIL, "space-a", access_token="replacement")
        elif change == "multi":
            case.fake.rows.append(remote("102", "space-b"))
        elif change == "missing_flag":
            del case.fake.rows[0]["schedulable"]
        else:
            case.fake.rows[0]["error_message"] = "429" if change == "rate_limit" else "account_deactivated"
        return result

    case.fake.test_account = after_test
    assert run(case)["succeeded"] == 0
    assert not calls


@pytest.mark.parametrize("change", ["stop", "disable", "config"])
def test_transport_guard_rechecks_after_rate_wait(case, change, monkeypatch):
    enable(case)
    calls = transport(case)
    implementation = case.fake.set_schedulable.side_effect

    def delayed(*args, **kwargs):
        if change == "stop":
            case.healer.stop()
        elif change == "disable":
            case.healer.configure(**CONFIG, enable_scheduling=False)
        else:
            monkeypatch.setenv("SUB2API_API_BASE", "")
            case.settings.update_env({"SUB2API_API_BASE": "https://different.example.test"})
        return implementation(*args, **kwargs)

    case.fake.set_schedulable.side_effect = delayed
    assert run(case)["succeeded"] == 0
    assert not calls and case.fake.rows[0]["schedulable"] is False


def test_switch_off_before_success_preserves_disabled(case):
    enable(case)
    calls = transport(case)
    original = case.fake.test_account

    def after_test(*args, **kwargs):
        result = original(*args, **kwargs)
        case.healer.configure(**CONFIG, enable_scheduling=False)
        return result

    case.fake.test_account = after_test
    assert run(case)["succeeded"] == 1
    assert not calls and case.fake.rows[0]["schedulable"] is False


def test_admin_auth_failure_during_enable_stops_job(case):
    enable(case)
    transport(case)
    case.fake.set_schedulable.side_effect = ProtocolError("denied", code="sub2_http_403", status=403)
    result = run(case)
    assert result["phase"] == "stopped" and result["succeeded"] == 0
    assert "管理接口鉴权失败" in result["last_error"]
    assert state(case)["state"] == "pending_verification"


@pytest.mark.parametrize("pool", ["case", "plus"])
@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("change", ["email", "space", "multi", "deactivated"])
def test_actual_transport_revalidates_remote_after_slot_or_429_wait(request, monkeypatch, pool, retry, change):
    subject = request.getfixturevalue(pool)
    enable(subject)
    calls, waits = [], []

    def response(status, payload):
        return SimpleNamespace(status_code=status, text=json.dumps(payload), json=lambda: payload)

    def send(method, url, **kwargs):
        assert method == "POST" and url.endswith("/101/schedulable")
        calls.append(json.loads(kwargs["data"]))
        if retry and len(calls) == 1:
            return response(429, {"message": "rate limited"})
        subject.fake.rows[0]["schedulable"] = True
        return response(200, {"code": 0, "data": deepcopy(subject.fake.rows[0])})

    client = Sub2ApiClient(subject.healer._config(), http_client=SimpleNamespace(request=send))
    monkeypatch.setattr(client, "_retry_after", lambda *_: 0)
    monkeypatch.setattr(Sub2ApiClient, "_next_request", {})

    def wait(_base):
        waits.append(True)
        if len(waits) != (3 if retry else 1):
            return
        row = subject.fake.rows[0]
        if change == "email":
            row["credentials"]["email"] = "different@example.test"
        elif change == "space":
            row["credentials"]["chatgpt_account_id"] = "different-space"
        elif change == "multi":
            subject.fake.rows.append(remote("102", "space-b", email=row["credentials"]["email"]))
        else:
            row["error_message"] = "account_deactivated"

    monkeypatch.setattr(client, "_wait_request_slot", wait)
    subject.fake.set_schedulable = client.set_schedulable
    result = run(subject) if pool == "case" else run_plus(subject, "heal")
    assert result["succeeded"] == 0
    assert len(calls) == int(retry)  # The rejected 429 is the only allowed earlier request.
    assert subject.fake.rows[0]["schedulable"] is False


@pytest.mark.parametrize("pool", ["case", "plus"])
@pytest.mark.parametrize("change", ["stop", "disable"])
def test_guard_checks_cancellation_again_after_local_inventory(request, monkeypatch, pool, change):
    subject = request.getfixturevalue(pool)
    enable(subject)
    calls = transport(subject)
    original = subject.healer._inventory

    def inventory(*args):
        result = original(*args)
        if subject.fake.tests:
            if change == "stop":
                subject.healer.stop()
            else:
                subject.healer.configure(**CONFIG, enable_scheduling=False)
        return result

    monkeypatch.setattr(subject.healer, "_inventory", inventory)
    result = run(subject) if pool == "case" else run_plus(subject, "heal")
    assert result["succeeded"] == 0
    assert not calls and subject.fake.rows[0]["schedulable"] is False


@pytest.mark.parametrize("pool", ["case", "plus"])
def test_nested_remote_reads_and_schedule_post_share_rate_budget(request, monkeypatch, pool):
    subject = request.getfixturevalue(pool)
    enable(subject)
    clock = SimpleNamespace(now=10000.0)
    calls = []

    def sleep(seconds):
        clock.now += seconds

    monkeypatch.setattr(sub2_bridge, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    monkeypatch.setattr(Sub2ApiClient, "_request_interval", 1.0)
    monkeypatch.setattr(Sub2ApiClient, "_next_request", {})

    def send(method, url, **kwargs):
        path = urlsplit(url).path
        assert not calls or clock.now - calls[-1][2] >= 1.0
        calls.append((method, path, clock.now))
        if method == "GET" and path == "/api/v1/admin/accounts":
            data = {"items": deepcopy(subject.fake.rows), "page": 1, "page_size": 200, "pages": 1,
                    "total": len(subject.fake.rows)}
        elif method == "GET" and path == "/api/v1/admin/accounts/101":
            data = deepcopy(subject.fake.rows[0])
        else:
            assert method == "POST" and path == "/api/v1/admin/accounts/101/schedulable"
            assert json.loads(kwargs["data"]) == {"schedulable": True}
            subject.fake.rows[0]["schedulable"] = True
            data = deepcopy(subject.fake.rows[0])
        payload = {"code": 0, "data": data}
        return SimpleNamespace(status_code=200, text=json.dumps(payload), json=lambda: payload)

    client = Sub2ApiClient(subject.healer._config(), http_client=SimpleNamespace(request=send))
    subject.fake.get_account = client.get_account
    subject.fake.list_accounts = client.list_accounts
    subject.fake.set_schedulable = client.set_schedulable
    result = run(subject) if pool == "case" else run_plus(subject, "heal")
    assert result["succeeded"] == 1
    assert [method for method, _, _ in calls].count("POST") == 1
    assert subject.fake.rows[0]["schedulable"] is True


@pytest.mark.parametrize("pool", ["case", "plus"])
@pytest.mark.parametrize("change", ["email", "space", "multi", "deactivated", "stop", "disable", "unchanged", "repeat"])
def test_shared_429_during_final_slot_rechecks_remote_before_scheduling(request, monkeypatch, pool, change):
    subject = request.getfixturevalue(pool)
    enable(subject)
    clock = SimpleNamespace(now=10000.0, armed=False)
    calls, checks = [], []

    def sleep(seconds):
        if clock.armed:
            clock.armed = False
            row = subject.fake.rows[0]
            if change == "email":
                row["credentials"]["email"] = "changed@example.test"
            elif change == "space":
                row["credentials"]["chatgpt_account_id"] = "changed-space"
            elif change == "multi":
                subject.fake.rows.append(remote("102", "space-b", email=row["credentials"]["email"]))
            elif change == "deactivated":
                row["error_message"] = "account_deactivated"
            elif change == "stop":
                subject.healer.stop()
            elif change == "disable":
                subject.healer.configure(**CONFIG, enable_scheduling=False)
        clock.now += seconds

    monkeypatch.setattr(sub2_bridge, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    monkeypatch.setattr(Sub2ApiClient, "_request_interval", 1.0)
    monkeypatch.setattr(Sub2ApiClient, "_next_request", {})

    def response(status, data):
        payload = {"code": 0, "data": data}
        return SimpleNamespace(status_code=status, headers={"Retry-After": "60"},
                               text=json.dumps(payload), json=lambda: deepcopy(payload))

    def send(method, url, **kwargs):
        path = urlsplit(url).path
        assert not calls or clock.now - calls[-1][2] >= 1.0
        calls.append((method, path, clock.now))
        if method == "GET" and path == "/api/v1/admin/accounts":
            return response(200, {"items": subject.fake.rows, "page": 1, "page_size": 200,
                                  "pages": 1, "total": len(subject.fake.rows)})
        if method == "GET" and path == "/api/v1/admin/accounts/101":
            return response(200, subject.fake.rows[0])
        assert method == "POST" and path == "/api/v1/admin/accounts/101/schedulable"
        assert json.loads(kwargs["data"]) == {"schedulable": True}
        subject.fake.rows[0]["schedulable"] = True
        return response(200, subject.fake.rows[0])

    client = Sub2ApiClient(subject.healer._config(), http_client=SimpleNamespace(request=send))
    client.cfg.retries = 2
    other_cfg = deepcopy(client.cfg)
    other_cfg.retries = 1

    def limited(method, url, **kwargs):
        calls.append((method, urlsplit(url).path, clock.now))
        return response(429, {})

    other = Sub2ApiClient(other_cfg, http_client=SimpleNamespace(request=limited))
    subject.fake.get_account = client.get_account
    subject.fake.list_accounts = client.list_accounts

    def schedule(sid, value=True, *, before_request=None, before_send=None):
        def prepare():
            ready = before_request()
            checks.append(clock.now)
            if ready and (len(checks) == 1 or change == "repeat"):
                with pytest.raises(ProtocolError) as caught:
                    other.get_account("101")
                assert caught.value.status == 429
                clock.armed = True
            return ready
        return client.set_schedulable(sid, value, before_request=prepare, before_send=before_send)

    subject.fake.set_schedulable = schedule
    result = run(subject) if pool == "case" else run_plus(subject, "heal")
    posts = [item for item in calls if item[0] == "POST"]
    assert len(posts) == int(change == "unchanged")
    assert result["succeeded"] == int(change == "unchanged")
    assert subject.fake.rows[0]["schedulable"] is (change == "unchanged")
    if change == "unchanged":
        assert len(checks) == 2 and state(subject)["state"] == "healthy"
    if change == "repeat":
        assert len(checks) == 2 and state(subject)["state"] == "pending_verification"
