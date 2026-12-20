"""Conservative healing transport and strict verification, using only scripted HTTP."""
import json
import threading
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from src import sub2_bridge
from src.sub2_bridge import Sub2ApiClient, Sub2ApiConfig, classify_sub2_account
from teamctl.vendor.oauth_protocol import CodexOAuthResult, ProtocolError


NOW = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)
DETAIL = "/api/v1/admin/accounts/648"


def account(**changes):
    return {"id": 648, "platform": "openai", "type": "oauth", "status": "active", "schedulable": True,
            "credentials": {"email": "Member@example.test", "chatgpt_account_id": "Space-A"}, **changes}


def sse(*events):
    return "".join("data: " + json.dumps(event) + "\n\n" for event in events)


class ScriptedHTTP:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, urlsplit(url).path, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        status, body = response
        text = body if isinstance(body, str) else json.dumps(body)
        return SimpleNamespace(status_code=status, text=text, json=lambda: json.loads(text))


def client_for(*responses, **config):
    http = ScriptedHTTP(responses)
    client = Sub2ApiClient(Sub2ApiConfig(api_base="https://sub2.example.test", retries=1, **config), http_client=http)
    return client, http


@pytest.fixture(autouse=True)
def no_request_delay(monkeypatch):
    monkeypatch.setattr(Sub2ApiClient, "_request_interval", 0)
    monkeypatch.setattr(Sub2ApiClient, "_next_request", {})


@pytest.mark.parametrize("error,health", [
    ("account_deactivated: 401 rate limit", "deactivated"),
    ("account_deleted", "deactivated"), ("account_banned", "deactivated"),
    ("account_suspended", "deactivated"),
    ("429: invalid_grant", "rate_limited"), ("rate limited: token_expired", "rate_limited"),
    ("usage_limit reached", "rate_limited"), ("too many requests", "rate_limited"),
    ("overloaded: unauthorized", "rate_limited"),
    ("HTTP 401", "needs_relogin"), ("invalid_grant", "needs_relogin"),
    ("token_expired", "needs_relogin"), ("token expired", "needs_relogin"),
    ("refresh token revoked", "needs_relogin"), ("token has been revoked", "needs_relogin"),
    ("invalid_token", "needs_relogin"), ("authentication failed", "needs_relogin"),
    ("token_revoked", "needs_relogin"),
    ("unauthorized", "needs_relogin"), ("unauthenticated", "needs_relogin"),
    ("refresh_token", "error"), ("refresh token", "error"), ("expired", "error"),
    ("refresh_token: upstream timeout", "error"), ("proxy lease expired", "error"),
    ("model_not_found", "error"), ("unknown server error", "error"),
    ("request 40123", "error"), ("request 42912", "error"),
])
def test_classifier_requires_explicit_auth_and_prioritizes_rate_limits(error, health):
    assert classify_sub2_account(account(status="error", error_message=error), now=NOW)["health"] == health


@pytest.mark.parametrize("field", ["rate_limit_reset_at", "overload_until"])
@pytest.mark.parametrize("now", [NOW, NOW.timestamp(), NOW.replace(tzinfo=None)])
def test_future_limits_override_auth_even_on_error_status(field, now):
    raw = account(status="error", error_message="401", **{field: "2026-12-19T13:00:00Z"})
    assert classify_sub2_account(raw, now=now)["health"] == "rate_limited"
    raw["error_message"] = "account_deactivated"
    assert classify_sub2_account(raw, now=now)["health"] == "deactivated"


@pytest.mark.parametrize("stamp", [None, "", "not-a-date", "2026-12-19T11:00:00Z",
                                   "2026-12-19T12:00:00Z", "2026-12-19T13:00:00+01:00"])
def test_past_equal_or_invalid_limits_do_not_hide_auth_failure(stamp):
    raw = account(error_message="invalid_grant", rate_limit_reset_at=stamp, overload_until=stamp)
    assert classify_sub2_account(raw, now=NOW)["health"] == "needs_relogin"


def test_classifier_uses_current_time_when_not_supplied(monkeypatch):
    monkeypatch.setattr(sub2_bridge.time, "time", lambda: NOW.timestamp())
    assert classify_sub2_account(account(overload_until="2026-12-19T13:00:00"))["health"] == "rate_limited"


def test_classifier_preserves_identity_and_disabled_flag_without_inventing_auth_failure():
    assert classify_sub2_account(account(schedulable=False), now=NOW) == {
        "remote_id": "648", "email": "Member@example.test", "workspace_id": "Space-A",
        "health": "healthy", "error": "", "schedulable": False,
    }
    assert classify_sub2_account(account(status="error"), now=NOW)["health"] == "error"
    assert classify_sub2_account(account(temp_unschedulable_reason="unknown problem"), now=NOW)["health"] == "error"
    assert classify_sub2_account(account(temp_unschedulable_reason="invalid_grant"), now=NOW)["health"] == "needs_relogin"


@pytest.mark.parametrize("credentials", [None, [], {}, {"account_id": "Space-B"}])
def test_classifier_never_uses_display_name_for_identity(credentials):
    result = classify_sub2_account(account(name="other@example.test", credentials=credentials), now=NOW)
    assert result["email"] == ""
    assert result["workspace_id"] == ("Space-B" if credentials else "")


def test_classifier_redacts_credentials_and_bounds_error():
    secrets = {"access_token": "private-access", "refresh_token": "private-refresh", "id_token": "private-id"}
    raw = account(credentials={**account()["credentials"], "account_id": "Space-B", **secrets},
                  error_message="invalid_grant " + " ".join(secrets.values()) + "x" * 1000)
    result = classify_sub2_account(raw, now=NOW)
    assert result["workspace_id"] == "Space-A" and result["health"] == "needs_relogin"
    assert len(result["error"]) <= 500
    assert all(secret not in json.dumps(result) for secret in secrets.values())


def test_long_error_does_not_hide_deactivation_or_rate_limit_priority():
    for marker, health in [("account_deactivated", "deactivated"), ("429", "rate_limited")]:
        result = classify_sub2_account(account(error_message="401 " + "x" * 1000,
                                              temp_unschedulable_reason=marker), now=NOW)
        assert result["health"] == health and len(result["error"]) <= 500


@pytest.mark.parametrize("wrapped", [True, False])
def test_detail_unwraps_and_checks_exact_identity(wrapped):
    raw = account()
    client, http = client_for((200, {"code": 0, "data": raw} if wrapped else raw))
    assert client.get_account("648") == raw
    assert [(method, path) for method, path, _ in http.calls] == [("GET", DETAIL)]


@pytest.mark.parametrize("payload", [
    None, [], {}, {"data": None}, {"data": []}, {"data": "invalid"},
    {"data": account(id=649)}, {"data": account(id="0648")}, {"data": account(id=True)},
    {"data": account(id=648.0)}, {"data": account(credentials=None)}, {"data": account(credentials=[])},
    {"data": account(platform="OpenAI")}, {"data": account(platform="other")},
    {"data": account(type="OAuth")}, {"data": account(type="apikey")},
    {"code": 401, "data": account()}, {"code": "0", "data": account()},
    {"code": False, "data": account()}, "not json",
])
def test_detail_rejects_malformed_or_mismatched_accounts(payload):
    client, http = client_for((200, payload))
    with pytest.raises(ProtocolError) as caught:
        client.get_account(648)
    assert caught.value.code == "sub2_invalid_account" and not caught.value.retryable
    assert len(http.calls) == 1


@pytest.mark.parametrize("sync_groups", [None, True, False])
def test_apply_can_disable_group_sync_without_changing_default(sync_groups):
    client, http = client_for((200, {"data": {"id": 648}}), (200, {}), group_ids=(7, 8))
    oauth = CodexOAuthResult(email="member@example.test", account_id="space-a", access_token="private-access",
                            refresh_token="private-refresh", id_token="private-id", plan_type="team",
                            expires_at="", last_refresh="")
    kwargs = {} if sync_groups is None else {"sync_groups": sync_groups}
    assert client.apply_oauth_credentials(648, oauth, **kwargs) == {"data": {"id": 648}}
    expected = [("POST", DETAIL + "/apply-oauth-credentials")]
    if sync_groups is not False:
        expected.append(("PUT", DETAIL))
        assert json.loads(http.calls[1][2]["data"]) == {"group_ids": [7, 8]}
    assert [(method, path) for method, path, _ in http.calls] == expected
    assert json.loads(http.calls[0][2]["data"]) == sub2_bridge.build_apply_oauth_payload(oauth)


@pytest.mark.parametrize("remote_id,returned_id", [(648, 648), ("648", 648), (648, "648"), ("648", "648")])
@pytest.mark.parametrize("schedulable", [True, False])
@pytest.mark.parametrize("wrapped", [True, False])
def test_set_schedulable_posts_only_flag_and_returns_confirmed_payload(remote_id, returned_id, schedulable, wrapped):
    raw = account(id=returned_id, schedulable=schedulable, group_ids=[7, 8], priority=73)
    payload = {"code": 0, "data": raw} if wrapped else {"code": 0, **raw}
    client, http = client_for((200, payload), api_key="private-api", group_ids=(99,), priority=12)
    assert client.set_schedulable(remote_id, schedulable) == payload
    assert len(http.calls) == 1
    method, path, request = http.calls[0]
    assert (method, path) == ("POST", DETAIL + "/schedulable")
    assert json.loads(request["data"]) == {"schedulable": schedulable}
    assert request["headers"]["x-api-key"] == "private-api"
    assert client.cfg.group_ids == (99,) and client.cfg.priority == 12


def test_set_schedulable_defaults_to_enabling():
    payload = {"code": 0, "data": {"id": 1, "schedulable": True}}
    client, http = client_for((200, payload))
    assert client.set_schedulable(1) == payload
    assert http.calls[0][:2] == ("POST", "/api/v1/admin/accounts/1/schedulable")
    assert json.loads(http.calls[0][2]["data"]) == {"schedulable": True}


@pytest.mark.parametrize("remote_id", [
    None, "", True, False, 0, -1, 648.0, [], {}, b"648", "0", "00", "0648", "+648", "-648",
    "648.0", " 648", "648 ", "648\n", "６４８", "648/clear-error", "648?other=1", "private-input",
])
def test_set_schedulable_refuses_invalid_ids_before_guard_or_request(remote_id):
    client, http = client_for()
    def guard():
        pytest.fail("Invalid IDs must be rejected before transport")
    with pytest.raises(ProtocolError) as caught:
        client.set_schedulable(remote_id, before_request=guard)
    assert caught.value.code == "sub2_invalid_account_id" and not caught.value.retryable
    assert "private-input" not in str(caught.value) and not http.calls


@pytest.mark.parametrize("schedulable", [None, 0, 1, 0.0, 1.0, "true", "false", "", [], {}])
def test_set_schedulable_refuses_non_boolean_input(schedulable):
    client, http = client_for()
    def guard():
        pytest.fail("Invalid flags must be rejected before transport")
    with pytest.raises(ProtocolError) as caught:
        client.set_schedulable(648, schedulable, before_request=guard)
    assert caught.value.code == "sub2_invalid_schedulable" and not caught.value.retryable
    assert not http.calls


@pytest.mark.parametrize("payload", [
    None, [], {}, "not json", {"code": 0}, {"code": 0, "data": None}, {"code": 0, "data": []},
    {"code": 0, "data": "invalid"}, {"code": 0, "data": {}},
    {"code": 0, "data": {"schedulable": True}}, {"code": 0, "data": {"id": 648}},
    *[{"code": 0, "data": {"id": value, "schedulable": True}}
      for value in (None, 649, "0648", "648 ", "６４８", True, 648.0, [], {})],
    *[{"code": 0, "data": {"id": 648, "schedulable": value}}
      for value in (None, False, "true", "false", 1, 0, [], {})],
    {"data": {"id": 648, "schedulable": True}}, {"id": 648, "schedulable": True},
    *[{"code": value, "data": {"id": 648, "schedulable": True}}
      for value in (None, False, True, "0", 0.0, 200, 401)],
    {"code": 0, "id": 648, "schedulable": True, "data": None},
    {"code": 0, "id": 648, "schedulable": True, "data": {"id": 649, "schedulable": True}},
])
def test_set_schedulable_rejects_invalid_or_incomplete_confirmation(payload):
    client, http = client_for((200, payload))
    with pytest.raises(ProtocolError) as caught:
        client.set_schedulable(648)
    assert caught.value.code == "sub2_invalid_schedulable" and not caught.value.retryable
    assert len(http.calls) == 1


@pytest.mark.parametrize("schedulable,returned", [(False, True), (False, 0), (False, "false"), (True, 1)])
def test_set_schedulable_requires_exact_boolean_for_both_directions(schedulable, returned):
    client, http = client_for((200, {"code": 0, "data": {"id": 1, "schedulable": returned}}))
    with pytest.raises(ProtocolError):
        client.set_schedulable(1, schedulable)
    assert len(http.calls) == 1


def test_set_schedulable_rejects_boolean_returned_id_for_id_one():
    client, _ = client_for((200, {"code": 0, "data": {"id": True, "schedulable": True}}))
    with pytest.raises(ProtocolError):
        client.set_schedulable(1)


def test_set_schedulable_final_guard_runs_after_nested_read_budget_wait(monkeypatch):
    client, http = client_for()
    events = []
    def slot(_base):
        events.append("wait")
    def prepare():
        events.append("remote-check")
        return True
    def final():
        events.append("final-check")
        return False
    monkeypatch.setattr(client, "_wait_request_slot", slot)
    with pytest.raises(ProtocolError) as caught:
        client.set_schedulable(648, before_request=prepare, before_send=final)
    assert caught.value.code == "sub2_push_cancelled"
    assert events == ["wait", "remote-check", "wait", "final-check"]
    assert not http.calls


def test_set_schedulable_invalid_confirmation_does_not_expose_response_secrets():
    secrets = ["private-api", "private-access", "private-refresh", "private-id"]
    payload = {"code": 401, "message": " ".join(secrets), "data": account(credentials={
        "access_token": secrets[1], "refresh_token": secrets[2], "id_token": secrets[3],
    })}
    client, _ = client_for((200, payload), api_key=secrets[0])
    with pytest.raises(ProtocolError) as caught:
        client.set_schedulable(648)
    assert all(secret not in str(caught.value) for secret in secrets)


def test_set_schedulable_network_error_is_redacted_and_not_replayed():
    client, http = client_for(RuntimeError("private-api failed"), api_key="private-api")
    client.cfg.retries = 3
    with pytest.raises(ProtocolError) as caught:
        client.set_schedulable(648)
    assert caught.value.code == "sub2_network_error" and caught.value.retryable
    assert "private-api" not in str(caught.value) and len(http.calls) == 1


def test_set_schedulable_checks_guard_after_request_slot_wait(monkeypatch):
    client, http = client_for()
    valid, checks = True, []
    def wait(base):
        nonlocal valid
        valid = False
    def guard():
        checks.append(valid)
        return valid
    monkeypatch.setattr(client, "_wait_request_slot", wait)
    with pytest.raises(ProtocolError) as caught:
        client.set_schedulable(648, before_request=guard)
    assert caught.value.code == "sub2_push_cancelled" and not caught.value.retryable
    assert checks == [False] and not http.calls


@pytest.mark.parametrize("cancel", ["guard", "event"])
def test_set_schedulable_cancelled_before_request_never_writes(cancel):
    client, http = client_for()
    client.cancel_event = threading.Event()
    if cancel == "event":
        client.cancel_event.set()
    with pytest.raises(ProtocolError) as caught:
        client.set_schedulable(648, before_request=lambda: cancel != "guard")
    assert caught.value.code == ("sub2_cancelled" if cancel == "event" else "sub2_push_cancelled")
    assert not caught.value.retryable and not http.calls


@pytest.mark.parametrize("cancel", [None, "guard", "event"])
def test_set_schedulable_rechecks_guard_on_rate_limit_and_does_not_retry_after_cancellation(monkeypatch, cancel):
    payload = {"code": 0, "data": {"id": 648, "schedulable": True}}
    client, http = client_for((429, {"message": "rate limited"}), (200, payload))
    client.cfg.retries = 3
    client.cancel_event = threading.Event()
    valid, checks, limits = True, [], []
    def guard():
        checks.append(valid)
        return valid
    def rate_limited(delay, attempt):
        nonlocal valid
        limits.append(attempt)
        if cancel == "guard":
            valid = False
        elif cancel == "event":
            client.cancel_event.set()
    client.on_rate_limit = rate_limited
    monkeypatch.setattr(client, "_retry_after", lambda response, attempt: 0)
    if cancel is None:
        assert client.set_schedulable(648, before_request=guard) == payload
        assert checks == [True, True] and len(http.calls) == 2
    else:
        with pytest.raises(ProtocolError) as caught:
            client.set_schedulable(648, before_request=guard)
        assert caught.value.code == ("sub2_cancelled" if cancel == "event" else "sub2_push_cancelled")
        assert not caught.value.retryable and len(http.calls) == 1 and len(http.responses) == 1
        assert checks == ([True] if cancel == "event" else [True, False])
    assert limits == [1]


@pytest.mark.parametrize("body", [
    "", "data: {", "data: []\n\n", {"code": 0}, {"code": 0, "data": {"success": True}},
    sse({"type": "test_start", "success": True}), sse({"type": "test_complete"}),
    *[sse({"type": "test_complete", "success": value}) for value in (None, "true", "false", 1, 0)],
    sse({"type": "TEST_COMPLETE", "success": True}),
    'data: {"type": "test_complete", "success": true}',
    'data: {"type": "test_complete", "success": true}\n',
    'data: {"type": "test_complete", "success": false, "success": true}\n\n',
    'data: {"type": "error", "type": "test_complete", "success": true}\n\n',
    'data: {"type": "test_complete", "success": true, "message": NaN}\n\n',
    sse({"type": "test_complete", "success": True}) + "data: {\n\n",
    sse({"type": "test_complete", "success": True}) + "data: {",
    sse({"type": "test_complete", "success": True}, {}),
    sse({"type": "test_complete", "success": True}, {"type": "test_complete", "success": "true"}),
])
def test_verification_never_accepts_empty_incomplete_or_malformed_success(body):
    client, http = client_for((200, body))
    result = client.test_account(648)
    assert result["ok"] is None and result["health"] == "pending_verification"
    assert set(result) == {"ok", "health", "message"} and len(http.calls) == 1


@pytest.mark.parametrize("timeout", [20.0, 90.0])
def test_verification_requires_explicit_boolean_completion_and_long_timeout(timeout):
    body = ': keepalive\r\n\r\ndata: {"type": "test_start"}\r\n\r\n'
    body += 'data: {"type": "test_complete",\r\ndata: "success": true}\r\n\r\n'
    client, http = client_for((200, body), timeout=timeout)
    assert client.test_account(648)["ok"] is True
    method, path, request = http.calls[0]
    assert (method, path) == ("POST", DETAIL + "/test")
    assert json.loads(request["data"]) == {"model_id": "gpt-6-sol"}
    assert request["timeout"] == max(60.0, timeout)
    assert request["headers"]["Accept"] == "text/event-stream, application/json"
    assert client.cfg.timeout == timeout and len(http.calls) == 1


@pytest.mark.parametrize("event_type", ["error", "test_complete"])
@pytest.mark.parametrize("message,health", [
    ("401 invalid_grant", "needs_relogin"), ("429 token_expired", "rate_limited"),
    ("account_deactivated", "deactivated"), ("model_not_found", "error"),
    ("model not supported", "error"), ("model overloaded", "rate_limited"), ("refresh_token", "error"),
])
def test_failed_verification_classifies_error_and_never_retries_another_model(event_type, message, health):
    client, http = client_for((200, sse({"type": event_type, "success": False, "error": message})))
    assert client.test_account(648) == {"ok": False, "health": health, "message": message}
    assert len(http.calls) == 1


@pytest.mark.parametrize("reverse", [True, False])
def test_error_event_cannot_be_overridden_by_success_and_api_key_is_redacted(reverse):
    events = [{"type": "error", "message": "model_not_found private-api"},
              {"type": "test_complete", "success": True}]
    client, _ = client_for((200, sse(*(events[::-1] if reverse else events))), api_key="private-api")
    result = client.test_account(648)
    assert result["ok"] is False and result["health"] == "error"
    assert "model_not_found" in result["message"] and "private-api" not in result["message"]


def test_verification_classifies_full_error_before_truncating_message():
    client, _ = client_for((200, sse({"type": "error", "error": "401 " + "x" * 1000 + " account_deactivated"})))
    result = client.test_account(648)
    assert result["ok"] is False and result["health"] == "deactivated" and len(result["message"]) <= 500


@pytest.mark.parametrize("status", [200, 500])
def test_known_remote_tokens_are_redacted_before_any_transport_truncation(status):
    secret = "unique-private-remote-token"
    message = "x" * 490 + secret
    body = sse({"type": "error", "error": message}) if status == 200 else {"message": message}
    client, _ = client_for((status, body))
    if status == 200:
        output = client.test_account(648, extra_secrets=[secret])["message"]
    else:
        with pytest.raises(ProtocolError) as caught:
            client.test_account(648, extra_secrets=[secret])
        output = str(caught.value)
    assert "unique-pr" not in output


@pytest.mark.parametrize("method", ["get_account", "test_account", "set_schedulable"])
@pytest.mark.parametrize("status", [401, 403, 404, 429, 500])
def test_transport_http_errors_stay_protocol_errors_and_redact_api_key(method, status):
    client, http = client_for((status, {"message": "private-api failed"}), api_key="private-api")
    with pytest.raises(ProtocolError) as caught:
        getattr(client, method)(648)
    assert caught.value.status == status and "private-api" not in str(caught.value)
    assert len(http.calls) == 1


def test_verification_network_error_and_cancellation_remain_protocol_errors():
    client, http = client_for(RuntimeError("private-api failed"), api_key="private-api")
    with pytest.raises(ProtocolError) as caught:
        client.test_account(648)
    assert caught.value.code == "sub2_network_error" and "private-api" not in str(caught.value)
    client.cancel_event = threading.Event()
    client.cancel_event.set()
    with pytest.raises(ProtocolError) as caught:
        client.test_account(648)
    assert caught.value.code == "sub2_cancelled" and len(http.calls) == 1


@pytest.mark.parametrize("method", ["get_account", "test_account"])
def test_missing_id_makes_no_request(method):
    client, http = client_for()
    with pytest.raises(ProtocolError) as caught:
        getattr(client, method)("")
    assert caught.value.code == "sub2_account_id_missing" and not http.calls


def test_timeout_override_keeps_default_and_request_pacing(monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(Sub2ApiClient, "_request_interval", 1.0)
    monkeypatch.setattr(sub2_bridge.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(sub2_bridge.time, "sleep", lambda delay: setattr(clock, "now", clock.now + delay))
    client, http = client_for((200, {}), (200, {}), (200, {}), timeout=25)
    client._request_raw("GET", DETAIL)
    client._request_raw("GET", DETAIL, timeout_override=70)
    client._request_raw("GET", DETAIL)
    assert [call[2]["timeout"] for call in http.calls] == [25, 70, 25]
    assert clock.now == 1002.0
