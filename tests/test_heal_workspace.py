"""Offline contract tests: fresh login, complete discovery, seats and membership."""
from copy import deepcopy
from threading import Event
from traceback import format_exception
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import quote
import socket
import sqlite3

import pytest
import requests
from curl_cffi import requests as cffi_requests

from src import heal_workspace as probe
from teamctl import authflow, config
from teamctl.client import Client
from teamctl.vendor import protocol_login
from teamctl.vendor.oauth_protocol import ProtocolError


EMAIL = "member@example.test"
WORKSPACE = "Workspace-A"
PASSWORD = "fixture-password"
TOTP = "fixture-totp"
TOKEN = "fixture-web-access"
DISCOVERY_URL = "https://chatgpt.com/backend-api/accounts/check/v4-2023-04-27"
SUBSCRIPTION_URL = "https://chatgpt.com/backend-api/subscriptions"
REAL_PROTOCOL_SESSION = protocol_login.ProtocolSession


def workspace(workspace_id=WORKSPACE, plan="team", **fields):
    item = {"account": {"account_id": workspace_id, "plan_type": plan,
                        "structure": "workspace" if plan in ("team", "business", "enterprise", "edu")
                        else "personal", "is_deactivated": False, **fields}}
    if plan == "team":
        item["entitlement"] = {"subscription_plan": "chatgptteamplan"}
    return item


def discovery(*entries):
    return {"accounts": list(entries or (workspace(),))}


def member(index=0, **fields):
    return {"id": f"user-{index}", "account_user_id": f"membership-{index}",
            "email": EMAIL if index == 0 else f"member{index}@example.test",
            "role": "standard-user", "status": "active", **fields}


def page(items=None, total=None, **fields):
    items = [member()] if items is None else items
    return {"items": items, "total": len(items) if total is None else total, **fields}


@pytest.fixture
def env(monkeypatch):
    state = SimpleNamespace(
        responses=[discovery(), {"plan_type": "team", "seats_in_use": 1, "seats_entitled": 5}, page()],
        login_data={"user": {"email": EMAIL}, "accessToken": TOKEN},
        transports=[], sessions=[], calls=[], expected_workspace=WORKSPACE, close_error=None,
    )
    forbidden = []

    def forbid(obj, name):
        stub = Mock(side_effect=AssertionError(f"Forbidden operation: {name}"))
        monkeypatch.setattr(obj, name, stub)
        forbidden.append(stub)

    # Transport is replaced before any probe call, with independent guards
    # against real HTTP, sockets, Client repair and local persistence.
    for obj, names in (
        (requests.Session, ("request",)), (cffi_requests.Session, ("request",)),
        (socket.socket, ("connect", "connect_ex")), (socket, ("create_connection",)),
        (sqlite3, ("connect",)), (Client, ("__init__",)),
        (config, ("ensure_dirs", "load_all", "save_all", "load_profile", "save_profile")),
        (authflow, ("web_login", "login", "login_or_web", "refresh", "refresh_with_cookie", "save_token",
                    "apply_to_profile", "load_tokens")),
        (protocol_login, ("refresh_with_cookie",)),
    ):
        for name in names:
            forbid(obj, name)

    class OfflineTransport:
        def __init__(self):
            self.cookies = SimpleNamespace(set=Mock())
            self.responses = list(state.responses)
            self.closed = 0
            state.transports.append(self)

        def request(self, method, url, **kwargs):
            state.calls.append((method, url, deepcopy(kwargs)))
            assert method == "GET"
            assert kwargs["allow_redirects"] is False
            assert kwargs["timeout"] == 12.0
            assert kwargs["headers"]["authorization"] == f"Bearer {TOKEN}"
            if url == DISCOVERY_URL:
                assert "chatgpt-account-id" not in kwargs["headers"]
                assert kwargs["params"] is None
            elif url == SUBSCRIPTION_URL:
                assert kwargs["headers"]["chatgpt-account-id"] == state.expected_workspace
                assert kwargs["params"] == {"account_id": state.expected_workspace}
            else:
                assert url == ("https://chatgpt.com/backend-api/accounts/"
                               + quote(state.expected_workspace, safe="") + "/users")
                assert kwargs["headers"]["chatgpt-account-id"] == state.expected_workspace
                assert kwargs["headers"]["x-openai-target-route"] == "/backend-api/accounts/:account_id/users"
            assert self.responses, "Unexpected retry or additional endpoint"
            response = self.responses.pop(0)
            if callable(response):
                response = response()
            if isinstance(response, Exception):
                raise response
            status, payload = response if isinstance(response, tuple) else (200, response)
            json_fn = Mock(side_effect=ValueError("fixture-secret-json")) if payload == "invalid-json" else (
                lambda: deepcopy(payload))
            return SimpleNamespace(status_code=status, json=json_fn)

        def close(self):
            self.closed += 1
            if state.close_error is not None:
                raise state.close_error

    def create_session(**kwargs):
        session = REAL_PROTOCOL_SESSION(http_session=OfflineTransport(), **kwargs)
        state.sessions.append(session)
        return session

    state.factory = Mock(side_effect=create_session)
    state.login = Mock(side_effect=lambda **_: protocol_login.ProtocolLoginResult(
        session=deepcopy(state.login_data), session_token="fixture-session-cookie"))
    monkeypatch.setattr(protocol_login, "ProtocolSession", state.factory)
    monkeypatch.setattr(protocol_login, "login_with_password", state.login)
    yield state
    assert all(transport.closed == 1 for transport in state.transports)
    # Assert again outside the helper's exception handling, so a prohibited
    # request cannot make a negative test pass by being wrapped as a refusal.
    allowed_urls = {DISCOVERY_URL, SUBSCRIPTION_URL,
                    "https://chatgpt.com/backend-api/accounts/"
                    + quote(state.expected_workspace, safe="") + "/users"}
    for method, url, kwargs in state.calls:
        assert method == "GET" and url in allowed_urls
        assert kwargs["allow_redirects"] is False
        assert kwargs["timeout"] == 12.0
        assert kwargs["headers"]["authorization"] == f"Bearer {TOKEN}"
    for stub in forbidden:
        stub.assert_not_called()


def read(**fields):
    return probe.read_team_heal_workspace(**{
        "email": EMAIL, "password": PASSWORD, "totp_secret": TOTP,
        "workspace_id": WORKSPACE, **fields,
    })


def refused(code="identity_mismatch", **fields):
    with pytest.raises(ProtocolError) as error:
        read(**fields)
    assert error.value.code == code
    assert error.value.retryable is False
    assert "fixture" not in str(error.value)
    assert error.value.__context__ is None or error.value.__suppress_context__
    return error.value


def test_fresh_login_returns_only_nonsecret_proof_with_gets_and_no_writes(env):
    event = Event()
    result = read(proxy="http://127.0.0.1:9999", cancel_event=event)
    assert result == {"email": EMAIL, "workspace_id": WORKSPACE,
                      "seats_used": 1, "seats_entitled": 5}
    assert len(env.calls) == 3
    kwargs = env.login.call_args.kwargs
    assert kwargs == {"email": EMAIL, "password": PASSWORD, "totp_secret": TOTP,
                      "proxy": "http://127.0.0.1:9999", "timeout": 30.0,
                      "session": env.sessions[0], "cancel_event": event, "log": kwargs["log"]}
    assert kwargs["log"]("fixture-secret") is None
    assert env.factory.call_args.kwargs["proxy"] == "http://127.0.0.1:9999"
    env.login.assert_called_once()


def test_each_call_logs_in_fresh_and_reads_membership_again(env):
    read()
    env.responses[-1] = page([member(status="deactivated")])
    refused("membership_unverified")
    assert env.login.call_count == 2
    assert len(env.sessions) == 2
    assert env.sessions[0] is not env.sessions[1]


@pytest.mark.parametrize("container", [list, lambda entries: {str(i): item for i, item in enumerate(entries)}])
def test_excludes_only_explicit_free_identity_from_all_supported_containers(env, container):
    env.responses[0] = {"accounts": container([workspace("personal", "free"), workspace()])}
    assert read()["workspace_id"] == WORKSPACE


def test_documented_flat_discovery_and_id_field_are_supported(env):
    env.responses[0] = {"accounts": [{"id": WORKSPACE, "plan_type": "team", "structure": "workspace"}]}
    assert read()["workspace_id"] == WORKSPACE


@pytest.mark.parametrize("plan", ["team", "business", "enterprise", "edu", "plus", "pro"])
@pytest.mark.parametrize("deactivated", [False, True])
def test_every_second_paid_identity_blocks_even_when_disabled(env, plan, deactivated):
    env.responses[0] = discovery(workspace(), workspace("other-space", plan, is_deactivated=deactivated))
    refused("multi_workspace")
    assert len(env.calls) == 1


def test_same_workspace_id_different_case_is_a_second_identity(env):
    env.responses[0] = discovery(workspace(), workspace("workspace-a"))
    refused("multi_workspace")


@pytest.mark.parametrize("plan", ["business", "enterprise", "edu"])
def test_documented_team_plans_are_accepted(env, plan):
    env.responses[0] = discovery(workspace(plan=plan))
    env.responses[1]["plan_type"] = plan
    assert read()["seats_entitled"] == 5


@pytest.fixture(params=["discovery", "subscription"])
def plan_response(env, request):
    if request.param == "discovery":
        item = env.responses[0]["accounts"][0]
        return SimpleNamespace(item=item, account=item["account"], code="identity_mismatch", reads=1)
    item = env.responses[1]
    return SimpleNamespace(item=item, account=item, code="membership_unverified", reads=2)


@pytest.mark.parametrize("product_name", ["chatgptteamplan", "fixture-product-name"])
def test_plan_type_is_authoritative_and_product_name_is_separate(env, plan_response, product_name):
    plan_response.item["entitlement"] = {"subscription_plan": product_name}
    assert read()["workspace_id"] == WORKSPACE


def test_exact_documented_product_proves_team_when_plan_type_is_absent(env, plan_response):
    del plan_response.account["plan_type"]
    plan_response.item["entitlement"] = {"subscription_plan": "chatgptteamplan"}
    assert read()["workspace_id"] == WORKSPACE


@pytest.mark.parametrize("product_name", ["team", "business", "Business", "free", "plus", "pro",
                                         "CHATGPTTEAMPLAN", "chatgptteamplan ", "fixture-product-name"])
def test_other_product_names_alone_do_not_infer_plan_type(env, plan_response, product_name):
    del plan_response.account["plan_type"]
    plan_response.item["entitlement"] = {"subscription_plan": product_name}
    refused(plan_response.code)
    assert len(env.calls) == plan_response.reads


@pytest.mark.parametrize("plan", [None, "", "TEAM", "chatgptteamplan", "fixture-plan-type"])
def test_invalid_present_plan_type_does_not_fall_back_to_product_name(env, plan_response, plan):
    plan_response.account["plan_type"] = plan
    plan_response.item["entitlement"] = {"subscription_plan": "chatgptteamplan"}
    refused(plan_response.code)


@pytest.mark.parametrize("product_name", [None, "", [], {}])
def test_malformed_product_name_still_fails_closed(env, plan_response, product_name):
    plan_response.item["entitlement"] = {"subscription_plan": product_name}
    refused(plan_response.code)


@pytest.mark.parametrize("plan", ["free", "plus", "pro"])
def test_product_name_does_not_override_authoritative_non_team_target(env, plan_response, plan):
    plan_response.account["plan_type"] = plan
    plan_response.item["entitlement"] = {"subscription_plan": "chatgptteamplan"}
    refused("identity_mismatch")


@pytest.mark.parametrize("plan", ["free", "plus", "pro", None])
def test_secondary_identity_is_counted_using_type_or_exact_documented_product(env, plan):
    other = workspace("other-space", "team" if plan is None else plan)
    other["entitlement"] = {"subscription_plan": "chatgptteamplan"}
    if plan is None:
        del other["account"]["plan_type"]
    env.responses[0] = discovery(workspace(), other)
    if plan == "free":
        assert read()["workspace_id"] == WORKSPACE
    else:
        refused("multi_workspace")
        assert len(env.calls) == 1


@pytest.mark.parametrize("missing_id", [WORKSPACE, "other-space", "free-space"])
def test_discovery_dictionary_key_alone_is_not_supported_identity_proof(env, missing_id):
    entries = {WORKSPACE: workspace(), "other-space": workspace("other-space"),
               "free-space": workspace("free-space", "free")}
    if missing_id == WORKSPACE:
        entries = {WORKSPACE: entries[WORKSPACE]}
    del entries[missing_id]["account"]["account_id"]
    env.responses[0] = {"accounts": entries}
    refused("identity_mismatch")
    assert len(env.calls) == 1


@pytest.mark.parametrize("payload", [
    None, [], {}, {"accounts": None}, {"accounts": []}, {"accounts": {}},
    {"accounts": "fixture-secret"}, discovery(None), discovery(workspace(), None),
    discovery(workspace(), {}), discovery(workspace(), {"account": []}),
    discovery(workspace(), {"account": {"account_id": "hidden"}}),
    discovery(workspace(), {"account": {"plan_type": "team"}}),
    discovery(workspace(), workspace("default", "free")),
    discovery(workspace(), workspace()),
    discovery(workspace(account_id=123)), discovery(workspace(account_id="")),
    discovery(workspace(account_id=" Workspace-A")), discovery(workspace(id="another")),
    discovery(workspace(plan_type="free")), discovery(workspace(plan_type="TEAM")),
    discovery(workspace(plan_type=" team")), discovery(workspace(plan_type="")),
    discovery(workspace(plan_type=None)), discovery(workspace(plan_type=[])),
    discovery(workspace(structure="personal")), discovery(workspace(structure=None)),
    discovery(workspace(is_deactivated="false")), discovery(workspace(deactivated=0)),
    {"accounts": [{"account": {"account_id": WORKSPACE, "structure": "workspace"}}]},
    {"accounts": [{"account": {"account_id": WORKSPACE, "plan_type": "team"}, "entitlement": []}]},
    discovery(workspace(), workspace("unknown", "unknown")),
    discovery(workspace(), workspace("free", "free", account_id=None)),
])
def test_malformed_or_incomplete_discovery_fails_closed_before_seat_read(env, payload):
    env.responses[0] = payload
    refused()
    assert len(env.calls) == 1


@pytest.mark.parametrize("entry", [workspace("other-space"), workspace("workspace-a"),
                                    workspace(plan="free"), workspace(plan="plus"), workspace(plan="pro")])
def test_wrong_or_non_team_target_is_rejected(env, entry):
    env.responses[0] = discovery(entry)
    refused()
    assert len(env.calls) == 1


def test_deactivated_target_cannot_prove_live_membership(env):
    env.responses[0] = discovery(workspace(is_deactivated=True))
    refused("membership_unverified")
    assert len(env.calls) == 1


@pytest.mark.parametrize("login_data", [
    None, [], {}, {"user": None, "accessToken": TOKEN},
    {"user": {}, "accessToken": TOKEN}, {"user": {"email": "other@example.test"}, "accessToken": TOKEN},
    {"user": {"email": EMAIL.upper()}, "accessToken": TOKEN},
    {"user": {"email": EMAIL}, "accessToken": ""}, {"user": {"email": EMAIL}, "accessToken": None},
    {"user": {"email": EMAIL}, "accessToken": []}, {"user": {"email": EMAIL}, "access_token": TOKEN},
    {"user": {"email": EMAIL}, "accessToken": "Bearer fixture"},
])
def test_fresh_login_requires_exact_explicit_session_identity(env, login_data):
    env.login_data = login_data
    refused()
    assert not env.calls


@pytest.mark.parametrize("fields", [
    {"email": ""}, {"email": None}, {"email": " member@example.test"}, {"email": "member"},
    {"workspace_id": ""}, {"workspace_id": None}, {"workspace_id": "default"},
    {"workspace_id": " Workspace-A"}, {"workspace_id": "Workspace-A\n"},
    {"password": ""}, {"password": None}, {"totp_secret": None}, {"proxy": None},
])
def test_invalid_inputs_do_not_login(env, fields):
    refused(**fields)
    env.factory.assert_not_called()
    env.login.assert_not_called()


@pytest.mark.parametrize("payload", [
    None, [], {}, {"plan_type": "team", "seats_in_use": 1},
    {"plan_type": "team", "seats_entitled": 5},
    {"seats_in_use": 1, "seats_entitled": 5},
    {"plan_type": "team", "seats_in_use": True, "seats_entitled": 5},
    {"plan_type": "team", "seats_in_use": "1", "seats_entitled": 5},
    {"plan_type": "team", "seats_in_use": 0, "seats_entitled": 5},
    {"plan_type": "team", "seats_in_use": -1, "seats_entitled": 5},
    {"plan_type": "team", "seats_in_use": 1, "seats_entitled": 0},
    {"plan_type": "team", "seats_in_use": 1, "seats_entitled": True},
    {"plan_type": "team", "seats_in_use": 1, "seats_entitled": 5.0},
    {"plan_type": "TEAM", "seats_in_use": 1, "seats_entitled": 5},
])
def test_missing_or_malformed_seats_never_supply_defaults(env, payload):
    env.responses[1] = payload
    refused("membership_unverified")
    assert len(env.calls) == 2


@pytest.mark.parametrize("changes", [{"account_id": "workspace-a"}, {"plan_type": "free"},
                                      {"plan_type": "plus"}, {"account_id": None}])
def test_subscription_for_wrong_space_or_non_team_is_rejected(env, changes):
    env.responses[1].update(changes)
    refused()
    assert len(env.calls) == 2


def test_over_capacity_counts_are_reported_without_buying_seats(env):
    env.responses[1].update(seats_in_use=6, seats_entitled=5)
    assert read()["seats_used"] == 6


def test_membership_enumerates_all_pages_even_when_target_is_on_first_page(env):
    env.responses[2:] = [page([member(i) for i in range(100)], 101), page([member(100)], 101)]
    assert read()["email"] == EMAIL
    assert [call[2]["params"] for call in env.calls[2:]] == [
        {"offset": 0, "limit": 100}, {"offset": 100, "limit": 100}]


def test_target_can_appear_on_last_page(env):
    env.responses[2:] = [page([member(i) for i in range(1, 101)], 101), page([member()], 101)]
    assert read()["email"] == EMAIL


@pytest.mark.parametrize("payload", [
    None, [], {}, {"items": [member()]}, {"total": 1}, page(total=True),
    page(total="1"), page(total=-1), page(total=5001), page(total=2),
    page([], total=1), page([None]), page([{}]), page([member(), member()]),
    page(offset=1), page(offset=False), page(limit=1), page(account_id="workspace-a"),
    page([member(email="other@example.test")]), page([member(email=EMAIL.upper())]),
    page([member(email=" " + EMAIL)]), page([member(email=None)]),
    page([member(email_address="other@example.test")]), page([member(user_id="other-id")]),
    page([member(account_id="other-space")]), page([member(plan_type="free")]),
    page([member(status=None)]), page([member(status="deactivated")]),
    page([member(status="pending")]), page([member(status="ACTIVE")]),
    page([member(deactivated_time="2026-12-01T00:00:00Z")]),
    page([member(account_user_id="")]), page([member(id=None)]),
    page([member(), member(1, id="user-0")]),
    page([member(), member(1, account_user_id="membership-0")]),
    page([member(), member(1, email=EMAIL)]),
])
def test_wrong_or_malformed_membership_fails_closed(env, payload):
    env.responses[-1] = payload
    refused("membership_unverified")


def test_status_absence_requires_explicit_deactivated_time(env):
    raw = member()
    del raw["status"]
    env.responses[-1] = page([raw])
    refused("membership_unverified")
    raw["deactivated_time"] = None
    assert read()["email"] == EMAIL


def test_documented_member_fields_require_consistent_values(env):
    env.responses[-1] = page([{"email_address": EMAIL, "user_id": "user-0", "status": "active"}])
    assert read()["email"] == EMAIL


@pytest.mark.parametrize("last", [
    page([], 101), page([member(100)], 102), page([member(100)], 101, offset=0),
    page([member(0)], 101), page([member(100, id="user-2")], 101),
    page([member(100, account_user_id="membership-2")], 101),
    page([member(100, email="member2@example.test")], 101),
])
def test_truncated_changing_or_repeated_last_page_never_proves_membership(env, last):
    env.responses[2:] = [page([member(i) for i in range(100)], 101), last]
    refused("membership_unverified")
    assert len(env.calls) == 4


@pytest.mark.parametrize("index,code", [(0, "identity_mismatch"),
                                        (1, "membership_unverified"), (2, "membership_unverified")])
@pytest.mark.parametrize("response", [(401, "fixture-secret"), (403, "fixture-secret"),
                                      (429, "fixture-secret"), (500, "fixture-secret"),
                                      (302, "fixture-secret"), "invalid-json",
                                      RuntimeError("fixture-secret-network")])
def test_http_json_and_network_errors_do_not_retry_refresh_or_fallback(env, index, code, response):
    env.responses[index] = response
    refused(code)
    assert len(env.calls) == index + 1
    env.login.assert_called_once()


@pytest.mark.parametrize("code", ["phone_required", "password_incorrect", "totp_invalid", "email_otp_required"])
def test_login_errors_keep_classification_without_sensitive_details(env, code):
    env.login.side_effect = protocol_login.ProtocolError("fixture-secret-auth", code=code)
    refused(code)
    env.login.assert_called_once()
    assert not env.calls


@pytest.mark.parametrize("when", ["before", "construct", "login", "discovery", "subscription", "members", "next_page"])
def test_cancel_closes_sessions_and_stops_at_every_boundary(env, when):
    event = Event()
    if when == "before":
        event.set()
    elif when == "construct":
        factory = env.factory.side_effect

        def cancel_factory(**kwargs):
            result = factory(**kwargs)
            event.set()
            return result

        env.factory.side_effect = cancel_factory
    elif when == "login":
        login = env.login.side_effect

        def cancel_login(**kwargs):
            event.set()
            return login(**kwargs)

        env.login.side_effect = cancel_login
    else:
        index = {"discovery": 0, "subscription": 1, "members": 2, "next_page": 2}[when]
        payload = env.responses[index]
        if when == "next_page":
            payload = page([member(i) for i in range(100)], 101)

        def cancel_read():
            event.set()
            return payload

        env.responses[index] = cancel_read
    refused("sub2_cancelled", cancel_event=event)
    assert len(env.calls) == {"before": 0, "construct": 0, "login": 0, "discovery": 1,
                              "subscription": 2, "members": 3, "next_page": 3}[when]


def test_cancel_during_failed_request_overrides_transport_error(env):
    event = Event()

    def fail_and_cancel():
        event.set()
        raise RuntimeError("fixture-secret-network")

    env.responses[0] = fail_and_cancel
    refused("sub2_cancelled", cancel_event=event)


def test_protocol_cancellation_is_converted_to_frozen_error_code(env):
    env.login.side_effect = protocol_login.ProtocolError("fixture-secret", code="cancelled")
    refused("sub2_cancelled")


def test_setup_failure_is_sanitized(env):
    env.factory.side_effect = RuntimeError("fixture-secret-setup")
    refused()
    env.login.assert_not_called()


@pytest.mark.parametrize("outcome", ["success", "login_failure", "discovery_failure", "membership_failure", "cancelled"])
def test_real_protocol_close_suppresses_transport_secrets_and_preserves_outcome(env, capsys, outcome):
    secrets = (PASSWORD, TOTP, TOKEN, "fixture-session-cookie")
    env.close_error = RuntimeError(" ".join(secrets))
    if outcome == "login_failure":
        env.login.side_effect = protocol_login.ProtocolError("fixture-login", code="password_incorrect")
    elif outcome == "discovery_failure":
        env.responses[0] = {}
    elif outcome == "membership_failure":
        env.responses[-1] = page([])
    elif outcome == "cancelled":
        env.login.side_effect = protocol_login.ProtocolError("fixture-login", code="cancelled")
    if outcome == "success":
        result = read()
        assert result == {"email": EMAIL, "workspace_id": WORKSPACE,
                          "seats_used": 1, "seats_entitled": 5}
        visible = repr(result)
    else:
        code = {"login_failure": "password_incorrect", "discovery_failure": "identity_mismatch",
                "membership_failure": "membership_unverified", "cancelled": "sub2_cancelled"}[outcome]
        visible = "".join(format_exception(refused(code)))
    assert env.sessions[0].close.__func__ is REAL_PROTOCOL_SESSION.close
    assert env.transports[0].closed == 1
    captured = capsys.readouterr()
    assert all(secret not in visible + captured.out + captured.err for secret in secrets)


def test_target_path_is_escaped_without_changing_identity(env):
    env.expected_workspace = "Workspace/A?x=1"
    env.responses[0] = discovery(workspace(env.expected_workspace))
    assert read(workspace_id=env.expected_workspace)["workspace_id"] == env.expected_workspace
