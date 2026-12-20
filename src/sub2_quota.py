"""Measure the exact credential before sending its subscription type to Sub2API."""
from __future__ import annotations

from dataclasses import replace
import math

from teamctl.vendor.oauth_protocol import ProtocolError

from .sub2_bridge import safe_sub2_error


# Includes the exact Business type observed in a successful workspace quota response.
_TEAM_PLANS = frozenset({"team", "business", "enterprise", "edu", "self_serve_business_prolite"})
_PAID_PLANS = _TEAM_PLANS | {"plus", "pro"}


def measure_oauth_for_push(oauth, *, quota_fn, proxy="", expected_plan="paid", cancel_event=None):
    """Return a copy with the measured plan; never refresh, log in or change identity."""
    allowed = {"paid": _PAID_PLANS, "team": _TEAM_PLANS, "plus": {"plus"}}[expected_plan]

    def check_stop():
        if cancel_event is not None and cancel_event.is_set():
            raise ProtocolError("推送前测额度已停止", code="sub2_cancelled", retryable=False)

    check_stop()
    if any(not isinstance(value, str) or not value.strip()
           for value in (oauth.email, oauth.account_id, oauth.access_token, oauth.refresh_token)):
        raise ProtocolError("凭证身份或 Token 不完整，无法测额度并推送", code="missing_oauth", retryable=False)
    try:
        quota = quota_fn(access_token=oauth.access_token, chatgpt_account_id=oauth.account_id, proxy=proxy)
    except Exception as exc:
        check_stop()
        message = safe_sub2_error(exc, secrets=[oauth.access_token, oauth.refresh_token, oauth.id_token])
        raise ProtocolError("推送前测额度失败：" + message, code=getattr(exc, "code", "quota_network_error"),
                            status=getattr(exc, "status", None), retryable=getattr(exc, "retryable", True)) from None
    check_stop()
    if (not isinstance(quota, dict) or quota.get("ok") is not True
            or not isinstance(quota.get("plan_type"), str) or quota["plan_type"] not in allowed):
        raise ProtocolError("测额度未确认目标付费类型，已暂停推送", code="quota_plan_mismatch", retryable=False)
    for key in ("primary", "secondary"):
        window = quota.get(key)
        if window is None:
            continue
        if not isinstance(window, dict):
            raise ProtocolError("额度窗口格式无效，已暂停推送", code="quota_invalid_json", retryable=False)
        percent = window.get("remaining_percent")
        if percent is not None and (type(percent) not in (int, float) or not math.isfinite(percent) or not 0 <= percent <= 100):
            raise ProtocolError("额度百分比无效，已暂停推送", code="quota_invalid_json", retryable=False)
    return replace(oauth, plan_type=quota["plan_type"]), quota
