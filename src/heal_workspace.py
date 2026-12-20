"""Fresh, read-only workspace proof for explicit token-revocation recovery.

Wire schemas come from team_bridge.parse_account_check_workspaces, TeamAPI's
seat_report/members and the strict mapping member reader. Do not use their
permissive parsers or Client's persistent credential repair for this proof.
"""
from __future__ import annotations

from urllib.parse import quote

from teamctl.vendor import protocol_login
from teamctl.vendor.oauth_protocol import ProtocolError


_ORIGIN = "https://chatgpt.com"
_DISCOVERY = "/backend-api/accounts/check/v4-2023-04-27"
_SUBSCRIPTION = "/backend-api/subscriptions"
_TEAM_PLANS = frozenset(("team", "business", "enterprise", "edu"))
_PLANS = _TEAM_PLANS | {"free", "plus", "pro"}
_MESSAGES = {
    "identity_mismatch": "无法确认完整且唯一的目标付费工作空间身份",
    "multi_workspace": "账号关联多个付费工作空间，停止自愈",
    "membership_unverified": "无法验证目标工作空间实时成员及席位",
    "sub2_cancelled": "工作空间核验已取消",
}


def _fail(code: str) -> ProtocolError:
    return ProtocolError(_MESSAGES[code], code=code, retryable=False)


def _check_cancel(cancel_event) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise _fail("sub2_cancelled") from None


def _text(value) -> bool:
    return (isinstance(value, str) and bool(value)
            and not any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value))


def _email(value) -> bool:
    return _text(value) and value.count("@") == 1 and all(value.split("@"))


def _exact_fields(data: dict, keys: tuple[str, ...], code: str, *, required=True):
    """Only documented field names; conflicting aliases never supply a fallback."""
    values = [data[key] for key in keys if key in data]
    if not values:
        if required:
            raise _fail(code)
        return None
    if any(not _text(value) for value in values) or len(set(values)) != 1:
        raise _fail(code)
    return values[0]


def _plan(account: dict, item: dict, code: str) -> str:
    # TeamAPI.seat_report distinguishes plan_type from the product name in
    # entitlement.subscription_plan. They are not aliases or equal taxonomies.
    product_name = None
    if "entitlement" in item:
        entitlement = item["entitlement"]
        if not isinstance(entitlement, dict):
            raise _fail(code)
        if "subscription_plan" in entitlement:
            product_name = entitlement["subscription_plan"]
            if (not isinstance(product_name, str) or not product_name.strip()
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in product_name)):
                raise _fail(code)
    if "plan_type" in account:
        plan = account["plan_type"]
        if not isinstance(plan, str) or plan not in _PLANS:
            raise _fail(code)
        return plan
    # TRACE.md records this exact subscription; the task confirms it as Team
    # evidence. No other product name, display label or spelling is inferred.
    if product_name == "chatgptteamplan":
        return "team"
    raise _fail(code)


def _check_discovery(payload: dict, workspace_id: str) -> None:
    code = "identity_mismatch"
    accounts = payload.get("accounts")
    if not isinstance(accounts, (dict, list)) or not accounts:
        raise _fail(code)
    entries = accounts.values() if isinstance(accounts, dict) else accounts
    paid = {}
    seen = set()
    for item in entries:
        if not isinstance(item, dict):
            raise _fail(code)
        account = item.get("account", item)
        if not isinstance(account, dict):
            raise _fail(code)
        # The documented parser reads IDs inside each value, not dictionary
        # keys. Key-only identities remain unsupported, incomplete proof.
        account_id = _exact_fields(account, ("account_id", "id"), code)
        if account_id == "default" or account_id in seen:
            raise _fail(code)
        seen.add(account_id)
        plan = _plan(account, item, code)
        if "structure" in account:
            structure = account["structure"]
            if (structure not in ("personal", "workspace")
                    or (plan in _TEAM_PLANS and structure != "workspace")):
                raise _fail(code)
        deactivated = False
        for key in ("is_deactivated", "deactivated"):
            if key in account:
                if type(account[key]) is not bool:
                    raise _fail(code)
                deactivated = deactivated or account[key]
        # Count every paid identity, including personal Plus/Pro and disabled
        # workspaces. Only an explicitly free plan may be excluded.
        if plan != "free":
            paid[account_id] = (plan, deactivated)
    if len(paid) > 1:
        raise _fail("multi_workspace")
    if workspace_id not in paid or paid[workspace_id][0] not in _TEAM_PLANS:
        raise _fail(code)
    if paid[workspace_id][1]:
        raise _fail("membership_unverified")


def _read_json(ps, path: str, token: str, workspace_id: str, code: str,
               cancel_event, *, params=None, route=None) -> dict:
    _check_cancel(cancel_event)
    headers = {
        "authorization": f"Bearer {token}", "accept": "application/json",
        "referer": _ORIGIN + "/", "x-openai-target-path": path,
        "x-openai-target-route": route or path,
    }
    if workspace_id:
        headers["chatgpt-account-id"] = workspace_id
    response = ps.get(_ORIGIN + path, headers=headers, params=params,
                      timeout=12.0, allow_redirects=False)
    _check_cancel(cancel_event)
    if response.status_code != 200:
        raise _fail(code)
    payload = response.json()
    _check_cancel(cancel_event)
    if not isinstance(payload, dict):
        raise _fail(code)
    return payload


def _member(raw, workspace_id: str) -> tuple[str, str | None, str | None, bool]:
    code = "membership_unverified"
    if not isinstance(raw, dict):
        raise _fail(code)
    email = _exact_fields(raw, ("email", "email_address"), code)
    if not _email(email):
        raise _fail(code)
    user_id = _exact_fields(raw, ("id", "user_id"), code, required=False)
    membership_id = _exact_fields(raw, ("account_user_id",), code, required=False)
    if user_id is None and membership_id is None:
        raise _fail(code)
    if "account_id" in raw and raw["account_id"] != workspace_id:
        raise _fail(code)
    if "plan_type" in raw and raw["plan_type"] not in _TEAM_PLANS:
        raise _fail(code)
    if "structure" in raw and raw["structure"] != "workspace":
        raise _fail(code)
    status = raw.get("status")
    if "status" in raw:
        if status not in ("active", "deactivated"):
            raise _fail(code)
    elif "deactivated_time" not in raw:
        raise _fail(code)
    deactivated = raw.get("deactivated_time")
    if deactivated is not None and (not _text(deactivated) or status == "active"):
        raise _fail(code)
    active = status == "active" or ("status" not in raw and deactivated is None)
    return email, user_id, membership_id, active


def _check_membership(ps, token: str, email: str, workspace_id: str, cancel_event) -> None:
    code = "membership_unverified"
    total = None
    seen = (set(), set(), set())
    target_active = False
    path = f"/backend-api/accounts/{quote(workspace_id, safe='')}/users"
    for offset in range(0, 5000, 100):
        page = _read_json(ps, path, token, workspace_id, code, cancel_event,
                          params={"offset": offset, "limit": 100},
                          route="/backend-api/accounts/:account_id/users")
        page_total, items = page.get("total"), page.get("items")
        if (type(page_total) is not int or not 0 <= page_total <= 5000
                or not isinstance(items, list)
                or (total is not None and page_total != total)):
            raise _fail(code)
        total = page_total
        if len(items) != min(100, total - offset):
            raise _fail(code)
        for key, value in (("offset", offset), ("limit", 100)):
            if key in page and (type(page[key]) is not int or page[key] != value):
                raise _fail(code)
        if "account_id" in page and page["account_id"] != workspace_id:
            raise _fail(code)
        for raw in items:
            _check_cancel(cancel_event)
            member_email, user_id, membership_id, active = _member(raw, workspace_id)
            for value, values in zip((member_email, user_id, membership_id), seen):
                if value is not None:
                    if value in values:
                        raise _fail(code)
                    values.add(value)
            if member_email == email:
                target_active = active
        if offset + len(items) == total:
            if not target_active:
                raise _fail(code)
            return
    raise _fail(code)


def read_team_heal_workspace(*, email: str, password: str, totp_secret: str,
                             workspace_id: str, proxy: str = '', cancel_event=None) -> dict:
    """Return only email/workspace/seat proof; never persist or change membership.

    Login uses only the supplied account in a fresh protocol session. All requests
    after login are GETs; no Client, cached credentials, alternate account or repair
    path is involved. Unknown or incomplete evidence is not a successful proof.
    """
    _check_cancel(cancel_event)
    if (not _email(email) or not _text(workspace_id) or workspace_id == "default"
            or not isinstance(password, str) or not password
            or not isinstance(totp_secret, str) or not isinstance(proxy, str)):
        raise _fail("identity_mismatch")
    ps = None
    code = "identity_mismatch"
    logging_in = True
    try:
        ps = protocol_login.ProtocolSession(proxy=proxy, timeout=30.0,
                                            cancel_event=cancel_event, log=lambda _: None)
        _check_cancel(cancel_event)
        result = protocol_login.login_with_password(
            email=email, password=password, totp_secret=totp_secret, proxy=proxy,
            timeout=30.0, session=ps, cancel_event=cancel_event, log=lambda _: None,
        )
        logging_in = False
        _check_cancel(cancel_event)
        session = result.session
        if (not isinstance(session, dict) or not isinstance(session.get("user"), dict)
                or session["user"].get("email") != email or not _text(session.get("accessToken"))):
            raise _fail(code)
        token = session["accessToken"]
        discovery = _read_json(ps, _DISCOVERY, token, "", code, cancel_event)
        _check_discovery(discovery, workspace_id)
        code = "membership_unverified"
        subscription = _read_json(ps, _SUBSCRIPTION, token, workspace_id, code,
                                  cancel_event, params={"account_id": workspace_id})
        if "account_id" in subscription and subscription["account_id"] != workspace_id:
            raise _fail("identity_mismatch")
        if _plan(subscription, subscription, code) not in _TEAM_PLANS:
            raise _fail("identity_mismatch")
        used, entitled = subscription.get("seats_in_use"), subscription.get("seats_entitled")
        if type(used) is not int or used < 1 or type(entitled) is not int or entitled < 1:
            raise _fail(code)
        _check_membership(ps, token, email, workspace_id, cancel_event)
        _check_cancel(cancel_event)
        return {"email": email, "workspace_id": workspace_id,
                "seats_used": used, "seats_entitled": entitled}
    except ProtocolError:
        _check_cancel(cancel_event)
        raise
    except protocol_login.ProtocolError as exc:
        _check_cancel(cancel_event)
        if exc.code == "cancelled":
            raise _fail("sub2_cancelled") from None
        if logging_in:
            raise ProtocolError("工作空间重新登录失败", code=exc.code,
                                status=exc.status, retryable=exc.retryable) from None
        raise _fail(code) from None
    except Exception:
        _check_cancel(cancel_event)
        raise _fail(code) from None
    finally:
        if ps is not None:
            ps.close()
