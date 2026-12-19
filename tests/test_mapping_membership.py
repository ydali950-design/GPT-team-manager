"""Exact live workspace membership, using the real Client with offline sessions."""
from copy import deepcopy
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, quote, urlsplit

import pytest

from src import team_bridge as bridge
from teamctl.client import Client
from teamctl.vendor.oauth_protocol import ProtocolError


WORKSPACE = "Workspace-A"


def member(index=0, **changes):
    return {"id": f"user-{index}", "account_user_id": f"membership-{index}",
            "email": f"Member{index}@Example.test", "status": "active",
            "role": "standard-user", **changes}


def page(items=None, total=None, **changes):
    items = [member()] if items is None else items
    return {"items": items, "total": len(items) if total is None else total, **changes}


def profile(workspace_id=WORKSPACE, **changes):
    return {"account_id": workspace_id, "authorization": "Bearer fixture-access",
            "session_token": "fixture-session", "refresh_token": "fixture-refresh",
            "password": "fixture-password", "totp": "fixture-totp", "enabled": True,
            "timeout": 99999, "retries": 99999, "qps_delay": 99999,
            "auto_heal": True, **changes}


@pytest.fixture
def env(monkeypatch):
    config = {"active": "other", "accounts": {"primary": profile()}}
    sessions, clients, calls, db_access = [], [], [], []
    forbidden = []
    scripts = {"primary": [page()]}
    settings = SimpleNamespace(
        mother_profiles=Mock(side_effect=lambda: list(config["accounts"])),
        env_proxy_pool=Mock(return_value=[]), proxy_pool=Mock(return_value=[]),
    )

    class UnusedDB:
        def list_seat_credentials(self, **kwargs):
            return []

        def __getattr__(self, name):
            db_access.append(name)
            raise AssertionError("Database/cache access is forbidden")

    class OfflineSession:
        def __init__(self, client):
            self.client = client
            self.responses = list(scripts[client.profile["name"]])
            self.closed = 0
            sessions.append(self)

        def request(self, method, url, **kwargs):
            calls.append((self.client.profile["name"], method, url, kwargs))
            assert method == "GET"
            parsed = urlsplit(url)
            assert parsed.netloc == "chatgpt.com"
            assert parsed.path == bridge.EP["members"].format(
                account_id=quote(self.client.profile["account_id"], safe=""))
            assert kwargs["headers"]["chatgpt-account-id"] == self.client.profile["account_id"]
            assert kwargs["headers"]["x-openai-target-route"] == "/backend-api/accounts/:account_id/users"
            assert 0 < kwargs["timeout"] <= 12
            assert self.client.heal is False
            assert self.client.retries == 0
            assert self.client.delay == 0
            assert self.responses, "Unexpected retry or page"
            response = self.responses.pop(0)
            if callable(response):
                response = response(self.client, url)
            if isinstance(response, Exception):
                raise response
            status, body = response if isinstance(response, tuple) else (200, response)
            return SimpleNamespace(status_code=status, text=repr(body), headers={},
                                   json=lambda: deepcopy(body))

        def close(self):
            self.closed += 1

    def make_session(client):
        assert client.heal is False  # Disabled before Client constructs the transport.
        clients.append(client)
        return OfflineSession(client), False

    def forbid(obj, name):
        stub = Mock(side_effect=AssertionError(f"Forbidden operation: {name}"))
        monkeypatch.setattr(obj, name, stub)
        forbidden.append(stub)

    monkeypatch.setattr(bridge.team_config, "load_all", Mock(side_effect=lambda: deepcopy(config)))
    monkeypatch.setattr(bridge.team_config, "ensure_dirs", Mock())
    monkeypatch.setattr(Client, "_make_session", make_session)
    monkeypatch.setattr(Client, "_log", Mock())
    for obj, names in (
        (bridge.team_config, ("save_all", "save_profile")),
        (Client, ("_try_heal", "post", "patch", "delete")),
        (bridge.TeamAPI, ("refresh_session", "seat_report", "account_info", "members", "invites")),
        (bridge.authflow, ("refresh", "refresh_with_cookie")),
        (bridge, ("refresh_oauth_token", "refresh_or_login_mother", "web_login_and_discover",
                  "sync_mother_snapshot", "_save_workspace_snapshot", "register_workspace_pool_owners",
                  "auto_group_discovered_workspaces")),
    ):
        for name in names:
            forbid(obj, name)
    # Even if transport construction regresses, tests can never contact upstream.
    import requests
    forbid(requests.Session, "request")
    forbid(bridge.cffi_requests.Session, "request")
    result = SimpleNamespace(config=config, scripts=scripts, settings=settings, db=UnusedDB(),
                             sessions=sessions, clients=clients, calls=calls)
    yield result
    assert not db_access
    for stub in forbidden:
        stub.assert_not_called()
    assert all(session.closed == 1 for session in sessions)


def read(env, workspace_id=WORKSPACE, **kwargs):
    before = deepcopy(env.config)
    try:
        return bridge.read_workspace_members_for_mapping(env.settings, env.db, workspace_id, **kwargs)
    finally:
        assert env.config == before


def unverified(env, workspace_id=WORKSPACE):
    with pytest.raises(ProtocolError) as caught:
        read(env, workspace_id)
    assert caught.value.code == "workspace_membership_unverified"
    assert str(caught.value) == "无法验证工作空间实时成员"
    assert caught.value.retryable is False
    assert caught.value.__suppress_context__ or caught.value.__context__ is None


def test_selects_only_exact_enabled_configured_entry_and_overrides_stale_header(env):
    env.config["accounts"] = {
        "other": profile("workspace-other"), "case": profile("workspace-a"),
        "space": profile(" Workspace-A"), "disabled": profile(enabled=False),
        "invalid_enabled": profile(enabled="true"), "unconfigured": profile(),
        "free": profile(plan_type="free"), "personal": profile(structure="personal"),
        "session_only": profile(authorization=""),
        "primary": profile(headers={"ChatGPT-Account-ID": "workspace-other"}),
    }
    env.settings.mother_profiles.side_effect = lambda: [
        name for name in env.config["accounts"] if name != "unconfigured"]
    router = Mock()
    result = read(env, router=router)
    assert result["workspace_id"] == WORKSPACE
    assert result["members"][0]["email"] == "member0@example.test"
    assert result["members"][0]["status"] == "active"
    assert [client.profile["name"] for client in env.clients] == ["primary"]
    assert env.clients[0].router is router


def test_default_enabled_and_existing_cookie_are_accepted_without_refresh(env):
    env.config["accounts"]["primary"] = profile(authorization="", cookie="fixture-cookie")
    del env.config["accounts"]["primary"]["enabled"]
    assert read(env)["members"][0]["status"] == "active"


def test_each_call_reads_fresh_membership(env):
    first = read(env)
    env.scripts["primary"] = [page([member(status="deactivated")])]
    second = read(env)
    assert first["members"][0]["status"] == "active"
    assert second["members"][0]["status"] == "deactivated"
    assert len(env.calls) == 2


@pytest.mark.parametrize("response", [page(), (401, "expired"), (500, "server error"),
                                     RuntimeError("transport failure")])
def test_real_client_retries_zero_performs_exactly_one_transport_get(env, response):
    env.scripts["primary"] = [response]
    if isinstance(response, dict):
        assert len(read(env)["members"]) == 1
    else:
        unverified(env)
    assert type(env.clients[0]) is Client
    assert env.clients[0].retries == 0
    assert len(env.calls) == 1
    assert env.calls[0][1] == "GET"
    assert env.sessions[0].responses == []


@pytest.mark.parametrize("workspace_id", [None, 1, "", " ", " Workspace-A", "Workspace-A ", "workspace-a", "default"])
def test_invalid_or_nonexact_workspace_never_reads(env, workspace_id):
    unverified(env, workspace_id)
    assert not env.clients


@pytest.mark.parametrize("accounts", [{}, {"primary": profile("elsewhere")},
                                      {"primary": profile(enabled=False)},
                                      {"primary": profile(authorization="")}, [], None])
def test_no_valid_entry_fails_without_space_owner_credential(env, accounts):
    env.config["accounts"] = accounts
    unverified(env)
    assert not env.clients


def test_exact_active_owner_seat_oauth_is_used_when_profile_is_missing(env):
    env.config["accounts"] = {}
    env.settings.mother_profiles.side_effect = lambda: []
    env.db = SimpleNamespace(list_seat_credentials=Mock(return_value=[
        {"id": "seat-owner", "email": "owner@example.test", "workspace_id": WORKSPACE,
         "seat_status": "active", "team_role": "account-owner", "access_token": "owner-token",
         "plan_type": "team"},
    ]))
    env.scripts["local-owner-1"] = [page([member(email="owner@example.test")])]

    result = read(env)

    assert result["workspace_id"] == WORKSPACE
    assert result["members"][0]["email"] == "owner@example.test"
    assert env.clients[0].profile["account_id"] == WORKSPACE
    assert env.clients[0].profile["authorization"] == "Bearer owner-token"
    env.db.list_seat_credentials.assert_called_once_with(
        workspace_id=WORKSPACE, status="active", limit=50, include_secrets=True
    )


def test_owner_seat_is_preferred_over_other_local_roles(env):
    env.config["accounts"] = {}
    env.settings.mother_profiles.side_effect = lambda: []
    env.db = SimpleNamespace(list_seat_credentials=Mock(return_value=[
        {"id": "seat-member", "email": "member@example.test", "workspace_id": WORKSPACE,
         "seat_status": "active", "team_role": "standard-user", "access_token": "member-token",
         "plan_type": "team"},
        {"id": "seat-owner", "email": "owner@example.test", "workspace_id": WORKSPACE,
         "seat_status": "active", "team_role": "account-owner", "access_token": "owner-token",
         "plan_type": "team"},
    ]))
    env.scripts["local-owner-1"] = [page([member(email="owner@example.test")])]

    read(env)

    assert env.clients[0].profile["authorization"] == "Bearer owner-token"


@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_http_failure_only_fails_over_to_same_workspace(env, status):
    env.config["accounts"]["wrong"] = profile("elsewhere")
    env.config["accounts"]["backup"] = profile()
    env.scripts["primary"] = [(status, {"secret": "fixture-secret-body"})]
    env.scripts["backup"] = [page([member(2)])]
    result = read(env)
    assert [row["email"] for row in result["members"]] == ["member2@example.test"]
    assert [client.profile["name"] for client in env.clients] == ["primary", "backup"]


def test_failover_is_bounded_and_duplicate_profile_names_do_not_retry(env):
    env.config["accounts"] = {f"entry-{i}": profile() for i in range(5)}
    env.settings.mother_profiles.side_effect = lambda: [
        "entry-0", "entry-0", "entry-1", "entry-2", "entry-3", "entry-4"]
    env.scripts.update({name: [(401, {"secret": "fixture-secret"})] for name in env.config["accounts"]})
    unverified(env)
    assert [client.profile["name"] for client in env.clients] == ["entry-0", "entry-1", "entry-2"]


@pytest.mark.parametrize("failure", [(401, {"token": "fixture-secret"}),
                                     RuntimeError("fixture-secret-network-error")])
def test_failures_are_static_and_never_use_snapshots(env, failure):
    env.scripts["primary"] = [failure]
    unverified(env)
    assert len(env.calls) == 1


def test_complete_pagination_is_required(env):
    rows = [member(i) for i in range(101)]
    env.scripts["primary"] = [page(rows[:100], 101, offset=0, limit=100),
                              page(rows[100:], 101, offset=100, limit=100)]
    assert len(read(env)["members"]) == 101
    assert [parse_qs(urlsplit(call[2]).query) for call in env.calls] == [
        {"offset": ["0"], "limit": ["100"]}, {"offset": ["100"], "limit": ["100"]}]


def test_explicit_empty_membership_is_a_complete_read(env):
    env.scripts["primary"] = [page([])]
    assert read(env) == {"workspace_id": WORKSPACE, "members": []}


def test_observed_members_shape_without_status_normalizes_active(env):
    # Main task confirmed items/limit/offset/total and explicit null deactivated_time
    # on all five live members without status. Identities here remain fabricated.
    rows = [member(i, deactivated_time=None) for i in range(5)]
    for row in rows:
        del row["status"]
    env.scripts["primary"] = [page(rows, 5, limit=100, offset=0)]
    result = read(env)
    assert [row["email"] for row in result["members"]] == [f"member{i}@example.test" for i in range(5)]
    assert all(row["status"] == "active" for row in result["members"])
    assert len(env.calls) == 1


@pytest.mark.parametrize("payload", [
    None, [], {}, {"users": [member()], "total": 1}, {"items": [member()]},
    {"items": {}, "total": 0}, page(total=True), page(total="1"), page(total=1.0),
    page(total=-1), page(total=5001), page(total=0), page(total=2), page([], 1),
    page([member(i) for i in range(101)]), page(offset=1), page(offset=False),
    page(limit=1), page(limit="100"), page(account_id="elsewhere"),
])
def test_missing_malformed_or_partial_page_fails_closed(env, payload):
    env.scripts["primary"] = [payload]
    unverified(env)
    assert len(env.calls) == 1


@pytest.mark.parametrize("last_page", [
    page([], 101), page([member(100)], 102), {"items": [member(100)]},
    page([member(0)], 101), page([member(100, email="MEMBER0@EXAMPLE.TEST")], 101),
    page([member(100, account_user_id="membership-0")], 101),
    page([member(100)], 101, offset=0),
])
def test_incomplete_changing_or_repeated_second_page_fails_closed(env, last_page):
    env.scripts["primary"] = [page([member(i) for i in range(100)], 101), last_page]
    unverified(env)
    assert len(env.calls) == 2


def test_partial_results_are_discarded_on_auth_failover(env):
    env.config["accounts"]["backup"] = profile()
    env.scripts["primary"] = [page([member(i) for i in range(100)], 101), (401, "expired")]
    env.scripts["backup"] = [page([member(300)])]
    assert [m["email"] for m in read(env)["members"]] == ["member300@example.test"]


def test_malformed_members_do_not_failover_to_hide_invalid_data(env):
    env.config["accounts"]["backup"] = profile()
    env.scripts["primary"] = [page([{}])]
    env.scripts["backup"] = [page()]
    unverified(env)
    assert len(env.clients) == 1


@pytest.mark.parametrize("raw", [
    None, [], "bad", {}, {"email": "a@example.test"}, {"status": "active"},
    member(email=None), member(email=123), member(email=""), member(email="missing-at"),
    member(email="@example.test"), member(email="a@"), member(email="a@@example.test"),
    member(email=" a@example.test"), member(email="a@exam ple.test"),
    member(email="a\x00@example.test"), member(email="a\x7f@example.test"),
    member(email_address="other@example.test"), member(status=None), member(status=False),
    member(status=[]), member(status=""), member(status="active "), member(id=123),
    member(user_id=[]), member(account_user_id={}), member(id=" user-id"),
    member(deactivated_time="2026-12-01T00:00:00Z"), member(deactivated_time=False),
    member(deactivated_time=""), member(account_id="workspace-a"),
    member(plan_type="free"), member(structure="personal"),
])
def test_malformed_member_never_becomes_active(env, raw):
    env.scripts["primary"] = [page([raw])]
    unverified(env)


@pytest.mark.parametrize("status", ["active", "deactivated", "pending", "inactive", "Active"])
def test_explicit_member_status_is_preserved_exactly(env, status):
    env.scripts["primary"] = [page([member(status=status)])]
    assert read(env)["members"][0]["status"] == status


@pytest.mark.parametrize("deactivated_time, expected", [(None, "active"),
    ("2026-12-01T00:00:00Z", "deactivated")])
def test_existing_normalizer_deactivation_semantics_require_explicit_field(env, deactivated_time, expected):
    raw = member(deactivated_time=deactivated_time)
    del raw["status"]
    env.scripts["primary"] = [page([raw])]
    assert read(env)["members"][0]["status"] == expected


def test_documented_email_and_id_aliases_are_normalized(env):
    raw = {"email_address": "Member@Example.test", "user_id": "user-alias", "status": "active"}
    env.scripts["primary"] = [page([raw])]
    result = read(env)["members"][0]
    assert result["email"] == "member@example.test"
    assert result["id"] == "user-alias"


def test_duplicate_members_in_one_page_fail_closed(env):
    env.scripts["primary"] = [page([member(), member(1, id="user-0")])]
    unverified(env)


@pytest.mark.parametrize("when", ["before", "during_success", "during_failure", "between_pages"])
def test_cancellation_closes_sessions_and_prevents_further_reads(env, when):
    event = Event()
    env.config["accounts"]["backup"] = profile()
    env.scripts["backup"] = [page()]
    if when == "before":
        event.set()
    else:
        def cancel(client, url):
            event.set()
            if when == "during_failure":
                return 401, "fixture-secret"
            if when == "between_pages":
                return page([member(i) for i in range(100)], 101)
            return page()
        env.scripts["primary"] = [cancel]
    with pytest.raises(ProtocolError) as caught:
        read(env, cancel_event=event)
    assert caught.value.code == "sub2_cancelled"
    assert caught.value.retryable is False
    assert len(env.calls) == (0 if when == "before" else 1)


@pytest.mark.parametrize("when", ["construction", "response"])
def test_client_workspace_drift_fails_closed(env, monkeypatch, when):
    if when == "construction":
        def drift(profile, router):
            client = Client(profile=profile, router=router)
            client.account_id = "workspace-a"
            return client
        monkeypatch.setattr(bridge, "Client", drift)
    else:
        def drift(client, url):
            client.account_id = "workspace-a"
            return page()
        env.scripts["primary"] = [drift]
    unverified(env)
    assert len(env.calls) == (0 if when == "construction" else 1)


def test_configuration_and_client_setup_errors_are_sanitized(env, monkeypatch):
    monkeypatch.setattr(bridge, "Client", Mock(side_effect=RuntimeError("fixture-secret-setup")))
    unverified(env)
    monkeypatch.setattr(bridge.team_config, "load_all", Mock(side_effect=RuntimeError("fixture-secret-config")))
    unverified(env)


@pytest.mark.parametrize("code", ["workspace_membership_unverified", "upstream_failure", "sub2_cancelled"])
def test_protocol_error_messages_from_dependencies_are_sanitized(env, monkeypatch, code):
    monkeypatch.setattr(bridge, "Client", Mock(side_effect=ProtocolError("fixture-secret", code=code)))
    if code == "sub2_cancelled":
        with pytest.raises(ProtocolError) as caught:
            read(env)
        assert caught.value.code == "sub2_cancelled"
        assert str(caught.value) == "工作空间成员读取已取消"
    else:
        unverified(env)


def test_workspace_drift_on_http_failure_prevents_failover(env):
    env.config["accounts"]["backup"] = profile()
    env.scripts["backup"] = [page()]

    def drift(client, url):
        client.account_id = "elsewhere"
        return 401, "fixture-secret"

    env.scripts["primary"] = [drift]
    unverified(env)
    assert len(env.clients) == 1
