"""Offline refresh tests preserve only the exact, unambiguous revocation signal."""
import json
import socket
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs

import pytest

from teamctl.vendor import oauth_protocol as oauth


@pytest.fixture
def transport(monkeypatch):
    guards = []
    for obj, name in (
        (oauth.cffi_requests.Session, "request"),
        (socket.socket, "connect"),
        (socket.socket, "connect_ex"),
        (socket, "create_connection"),
    ):
        guard = Mock(side_effect=AssertionError("Real network access is forbidden"))
        monkeypatch.setattr(obj, name, guard)
        guards.append(guard)
    http = SimpleNamespace(
        cookies=SimpleNamespace(set=Mock()), request=Mock(), close=Mock(),
    )
    factory = Mock(return_value=http)
    monkeypatch.setattr(oauth.cffi_requests, "Session", factory)
    yield http
    factory.assert_called_once_with(impersonate=oauth.IMPERSONATE)
    http.close.assert_called_once_with()
    for guard in guards:
        guard.assert_not_called()


def refresh_error(transport, status, body):
    response = SimpleNamespace(
        status_code=status, text=body,
        json=Mock(side_effect=AssertionError("Error response must not become tokens")),
    )
    transport.request.return_value = response
    with pytest.raises(oauth.ProtocolError) as caught:
        oauth.refresh_oauth_token(refresh_token="fixture-refresh")
    transport.request.assert_called_once()
    response.json.assert_not_called()
    return caught.value


@pytest.mark.parametrize("status", [400, 401, 403])
def test_exact_upstream_revocation_is_preserved(transport, status):
    error = refresh_error(transport, status, json.dumps({"error": {"code": "token_revoked"}}))
    assert (error.code, error.status, error.retryable) == ("token_revoked", status, False)
    assert str(error) == "refresh_token 已失效 (token_revoked)，请重新执行 OAuth 登录"
    args, kwargs = transport.request.call_args
    assert args == ("POST", oauth.CODEX_TOKEN_URL)
    assert parse_qs(kwargs["data"]) == {
        "grant_type": ["refresh_token"], "client_id": [oauth.CODEX_CLIENT_ID],
        "refresh_token": ["fixture-refresh"], "scope": [oauth.CODEX_SCOPE],
    }


@pytest.mark.parametrize("status", [400, 401, 403])
@pytest.mark.parametrize("code", ["invalid_grant", "refresh_token_expired", "invalid_token"])
def test_other_invalid_refresh_errors_keep_the_existing_fallback(transport, status, code):
    error = refresh_error(transport, status, json.dumps({"error": {
        "code": code, "message": "token_revoked",
    }}))
    assert (error.code, error.status, error.retryable) == ("refresh_token_invalid", status, False)
    assert str(error) == f"refresh_token 已失效 ({code})，请重新执行 OAuth 登录"


@pytest.mark.parametrize("body,code,retryable", [
    ("", "http_401", True),
    ("Unauthorized", "http_401", True),
    ("token_revoked", "http_401", True),
    ('{"error":"invalid_grant"}', "http_401", True),
    ('{"error":{"code":"token_expired"}}', "http_401", True),
    ('{"error":{"message":"token_revoked"}}', "http_401", True),
    ('{"message":"token_revoked"}', "http_401", True),
    ('{"error":{"Code":"token_revoked"}}', "http_401", True),
    ('{"Error":{"code":"token_revoked"}}', "http_401", True),
    ('{"error":{"code":"TOKEN_REVOKED"}}', "http_401", True),
    ('{"error":{"code":" token_revoked "}}', "http_401", True),
    ('{"error":{"code":"prefix_token_revoked"}}', "http_401", True),
    ('{"error":{"code":["token_revoked"]}}', "http_401", True),
    ('{"error":{"code":null}}', "http_401", True),
    ('{"error":{"code":401}}', "http_401", True),
    ('{"error":[{"code":"token_revoked"}]}', "http_401", True),
    ('[{"error":{"code":"token_revoked"}}]', "http_401", True),
    ('{"error":{"code":"token_revoked"}', "http_401", True),
    ('{"error":{"code":"token_revoked"}} trailing', "http_401", True),
    ('{"code":"token_revoked"}', "refresh_token_invalid", False),
    ('{"error_code":"token_revoked"}', "refresh_token_invalid", False),
    ('{"code":"invalid_grant"}', "refresh_token_invalid", False),
    ('{"error_code":"refresh_token_expired"}', "refresh_token_invalid", False),
])
def test_other_shapes_and_messages_keep_the_existing_classification(transport, body, code, retryable):
    error = refresh_error(transport, 401, body)
    assert (error.code, error.status, error.retryable) == (code, 401, retryable)


@pytest.mark.parametrize("body", [
    '{"error":{"code":"invalid_grant","code":"token_revoked"}}',
    '{"error":{"code":"token_revoked","code":"invalid_grant"}}',
    '{"error":{"code":"token_revoked","code":"token_revoked"}}',
    '{"error":{"code":"invalid_grant"},"error":{"code":"token_revoked"}}',
    '{"error":{"code":"token_revoked"},"error":{"code":"invalid_grant"}}',
    '{"error":{"code":"token_revoked"},"error":{"code":"token_revoked"}}',
    '{"error":{"code":"invalid_grant","co\\u0064e":"token_revoked"}}',
    '{"error":{"code":"token_revoked","message":"first","message":"second"}}',
    '{"error":{"code":"token_revoked"},"status":400,"status":401}',
])
def test_duplicate_json_keys_cannot_emit_the_new_revocation_signal(transport, body):
    error = refresh_error(transport, 401, body)
    assert (error.code, error.status, error.retryable) == ("refresh_token_invalid", 401, False)


@pytest.mark.parametrize("status,body,code,retryable", [
    (429, '{"error":{"code":"rate_limit_exceeded"}}', "rate_limited", False),
    (429, '{"error":{"code":"token_revoked"}}', "rate_limited", False),
    (401, '{"error":{"code":"rate_limit_exceeded"}}', "rate_limited", False),
    (503, '{"error":{"code":"token_revoked"}}', "http_503", True),
    (500, "Internal server error", "http_500", True),
])
def test_rate_limits_and_server_errors_keep_their_existing_semantics(transport, status, body, code, retryable):
    error = refresh_error(transport, status, body)
    assert (error.code, error.status, error.retryable) == (code, status, retryable)


@pytest.mark.parametrize("failure", [
    TimeoutError("request timed out"),
    ConnectionError("connection reset: token_revoked"),
    RuntimeError("TLS connection failed: token_revoked"),
])
def test_network_failures_do_not_emit_revocation(transport, failure):
    transport.request.side_effect = failure
    with pytest.raises(oauth.ProtocolError) as caught:
        oauth.refresh_oauth_token(refresh_token="fixture-refresh")
    assert (caught.value.code, caught.value.status, caught.value.retryable) == ("proxy_error", None, True)
    assert caught.value.__cause__ is failure
    transport.request.assert_called_once()


@pytest.mark.parametrize("rotated_token", [None, "fixture-rotated-refresh"])
def test_successful_refresh_still_returns_tokens(transport, rotated_token):
    payload = {"access_token": "fixture-access", "expires_in": 3600}
    if rotated_token is not None:
        payload["refresh_token"] = rotated_token
    transport.request.return_value = SimpleNamespace(status_code=200, json=lambda: payload)
    result = oauth.refresh_oauth_token(refresh_token="fixture-refresh", fallback_email="member@example.test")
    assert result.access_token == "fixture-access"
    assert result.refresh_token == (rotated_token or "fixture-refresh")
    assert result.email == "member@example.test"
    transport.request.assert_called_once()
