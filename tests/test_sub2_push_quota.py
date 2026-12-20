"""Push preparation uses the measured subscription without modifying credentials."""
import threading
from unittest.mock import Mock

import pytest

from src.sub2_quota import measure_oauth_for_push
from test_sub2_healer import oauth
from teamctl.vendor.oauth_protocol import ProtocolError


def test_exact_credential_measured_and_returned_type_used_without_changing_token():
    original = oauth(plan_type="chatgptteamplan")
    measure = Mock(return_value={"ok": True, "plan_type": "business"})
    result, quota = measure_oauth_for_push(original, quota_fn=measure, proxy="test-proxy", expected_plan="team")
    measure.assert_called_once_with(access_token=original.access_token, chatgpt_account_id="space-a", proxy="test-proxy")
    assert result.plan_type == "business" and original.plan_type == "chatgptteamplan"
    assert {**vars(original), "plan_type": "business"} == vars(result)
    assert quota == measure.return_value


@pytest.mark.parametrize("expected", ["paid", "team"])
def test_observed_business_prolite_quota_is_accepted_without_rewriting_type(expected):
    # Sanitized normalized response observed on the affected workspace.
    measured = {"ok": True, "plan_type": "self_serve_business_prolite", "allowed": True,
                "limit_reached": False,
                "primary": {"remaining_percent": 100, "used_percent": 0, "reset_at": 1798395513},
                "secondary": None, "checked_at": "2026-12-20T18:18:33.742845+00:00"}
    original = oauth(plan_type="chatgptteamplan")
    result, quota = measure_oauth_for_push(original, quota_fn=Mock(return_value=measured), expected_plan=expected)
    assert result.plan_type == "self_serve_business_prolite" and quota == measured
    assert {**vars(original), "plan_type": result.plan_type} == vars(result)


@pytest.mark.parametrize("plan", ["team", "business", "enterprise", "edu", "plus", "pro"])
def test_successful_paid_measurement_preserves_actual_type_and_zero_quota(plan):
    measured = {"ok": True, "plan_type": plan, "allowed": False, "primary": {"remaining_percent": 0}, "secondary": None}
    result, quota = measure_oauth_for_push(oauth(), quota_fn=Mock(return_value=measured))
    assert result.plan_type == plan and quota == measured


@pytest.mark.parametrize("response", [None, [], {}, {"ok": False, "plan_type": "business"},
    {"ok": 1, "plan_type": "business"}, {"ok": True, "plan_type": ""},
    {"ok": True, "plan_type": "chatgptteamplan"}, {"ok": True, "plan_type": "Business"},
    {"ok": True, "plan_type": "free"}, {"ok": True, "plan_type": []}])
def test_missing_or_unconfirmed_plan_blocks_push(response):
    with pytest.raises(ProtocolError, match="暂停推送"):
        measure_oauth_for_push(oauth(), quota_fn=Mock(return_value=response))


@pytest.mark.parametrize("expected,plan", [("team", "plus"), ("team", "pro"), ("plus", "business"),
                                         ("plus", "team"), ("plus", "self_serve_business_prolite")])
def test_pool_type_drift_is_not_accepted(expected, plan):
    with pytest.raises(ProtocolError) as err:
        measure_oauth_for_push(oauth(), quota_fn=lambda **kw: {"ok": True, "plan_type": plan}, expected_plan=expected)
    assert err.value.code == "quota_plan_mismatch"


@pytest.mark.parametrize("value", [True, "12", float("nan"), float("inf"), -1, 101])
def test_invalid_quota_data_fails_before_local_write(value):
    with pytest.raises(ProtocolError) as err:
        measure_oauth_for_push(oauth(), quota_fn=lambda **kw: {"ok": True, "plan_type": "team", "primary": {"remaining_percent": value}})
    assert err.value.code == "quota_invalid_json"


@pytest.mark.parametrize("when", ["before", "during"])
def test_cancel_before_or_during_measurement_blocks_push(when):
    stop = threading.Event()
    def query(**kw):
        stop.set()
        return {"ok": True, "plan_type": "business"}
    measure = Mock(side_effect=query)
    if when == "before":
        stop.set()
    with pytest.raises(ProtocolError) as err:
        measure_oauth_for_push(oauth(), quota_fn=measure, cancel_event=stop)
    assert err.value.code == "sub2_cancelled"
    assert measure.call_count == (when == "during")


def test_measurement_error_preserves_classification_and_redacts_credential():
    measure = Mock(side_effect=ProtocolError("revoked new-at new-rt new-id", code="token_revoked", status=401, retryable=False))
    with pytest.raises(ProtocolError) as err:
        measure_oauth_for_push(oauth(), quota_fn=measure)
    assert err.value.code == "token_revoked" and err.value.status == 401 and not err.value.retryable
    assert all(token not in str(err.value) for token in ("new-at", "new-rt", "new-id"))


@pytest.mark.parametrize("code", ["quota_network_error", "token_revoked"])
def test_cancel_during_failed_query_takes_precedence(code):
    stop = threading.Event()
    def query(**kw):
        stop.set()
        raise ProtocolError("failed", code=code, status=401)
    with pytest.raises(ProtocolError) as err:
        measure_oauth_for_push(oauth(), quota_fn=query, cancel_event=stop)
    assert err.value.code == "sub2_cancelled"
