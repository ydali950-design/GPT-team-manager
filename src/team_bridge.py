"""Protected Mother Team management, invite + accept + promote-to-owner, and Codex quota (wham/usage)."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator, Mapping
from urllib.parse import quote

from curl_cffi import requests as cffi_requests

from teamctl import authflow, config as team_config, jwtinfo
from teamctl.api import EP, TeamAPI, norm_member
from teamctl.client import ApiError, Client, route_from_template
from teamctl.proxy_router import ProxyHealthRouter
from teamctl.vendor.oauth_protocol import CODEX_CLIENT_ID, ProtocolError, refresh_oauth_token
from teamctl.vendor.totp import normalize_totp_secret

from .config import Settings
from .db import AccountDB, utc_now

USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
ACCOUNT_CHECK_URL = "https://chatgpt.com/backend-api/accounts/check/v4-2023-04-27"
CHATGPT_BASE = "https://chatgpt.com/backend-api"

_CFFI_LOCAL = threading.local()
_ORIG_CFFI_SESSION_TYPE = cffi_requests.Session
_WORKSPACE_LOCK_GUARD = threading.Lock()
_WORKSPACE_LOCKS: dict[tuple[str, str], Any] = {}


def _workspace_operation_lock(settings: Settings, profile: Mapping[str, Any]):
    key = (str(settings.project_root.resolve()), str(profile.get("account_id") or profile.get("name") or ""))
    with _WORKSPACE_LOCK_GUARD:
        return _WORKSPACE_LOCKS.setdefault(key, threading.RLock())


def _pending_invites(invites: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [inv for inv in invites if inv.get("status", "pending") == "pending"]


def _read_workspace_snapshot(client: Client, router: ProxyHealthRouter | None):
    """Read independent resources concurrently, each with its own HTTP session."""
    def read_resource(method: str):
        reader = Client(profile=dict(client.profile), router=router)
        reader.timeout = min(client.timeout, 12.0)
        reader.retries = min(client.retries, 1)
        # Refresh at most once on the owning client, not in three concurrent sessions.
        reader.heal = False
        try:
            result = getattr(TeamAPI(reader), method)()
            if method == "seat_report" and result.get("_sub_error") and result.get("entitled") is None and result.get("maximum_seats") is None:
                raise ProtocolError("席位信息读取失败，已保留上次容量", code="workspace_seats_unavailable", status=result["_sub_error"], retryable=True)
            return result
        finally:
            reader.session.close()

    def read_all():
        with ThreadPoolExecutor(max_workers=3) as pool:
            tasks = [pool.submit(read_resource, method) for method in ("seat_report", "members", "invites")]
            return tuple(task.result() for task in tasks)

    try:
        return read_all()
    except ApiError as exc:
        if exc.status == 401 and client.heal and not getattr(client, "_healed", False) and client._try_heal():
            return read_all()
        raise


def _save_workspace_snapshot(db: AccountDB, snap: dict[str, Any]) -> None:
    # Membership and invitations belong to the workspace, while auth health belongs to an entry.
    shared = {key: snap[key] for key in (
        "members", "invites", "seats_used", "seats_entitled", "pending_invites", "plan_type", "synced_at"
    )}
    for old in db.list_mother_snapshots():
        if old["account_id"] == snap["account_id"] and old["profile"] != snap["profile"]:
            db.upsert_mother_snapshot({**old, **shared})
    db.upsert_mother_snapshot(snap)


def _get_pooled_cffi_session():
    sess = getattr(_CFFI_LOCAL, "sess", None)
    if sess is None:
        sess = cffi_requests.Session(impersonate="chrome136")
        _CFFI_LOCAL.sess = sess
    return sess


@contextmanager
def _cffi_session() -> Iterator[Any]:
    custom_sess = cffi_requests.Session is not _ORIG_CFFI_SESSION_TYPE
    sess = cffi_requests.Session(impersonate="chrome136") if custom_sess else _get_pooled_cffi_session()
    try:
        yield sess
    finally:
        if custom_sess:
            try:
                sess.close()
            except Exception:
                pass


def _apply_settings_proxy_pool(prof: dict[str, Any], settings: Settings | None) -> dict[str, Any]:
    out = dict(prof)
    if settings is None:
        return out
    env_pool = settings.env_proxy_pool()
    if env_pool:
        out["proxy_pool"] = list(env_pool)
        cur_proxy = str(out.get("proxy") or "").strip()
        if cur_proxy and cur_proxy not in env_pool:
            out["proxy"] = ""
    elif not out.get("proxy_pool"):
        out["proxy_pool"] = settings.proxy_pool()
    return out


def _require_mother_profile(profile_name: str, settings: Settings | None = None) -> dict[str, Any]:
    data = team_config.load_all()
    accounts = data.get("accounts") if isinstance(data.get("accounts"), dict) else {}
    if profile_name not in accounts:
        raise ProtocolError(f"母号 {profile_name} 不存在", code="mother_not_found", retryable=False)
    return _apply_settings_proxy_pool(dict(team_config.load_profile(profile_name)), settings)


def _mother_identities(
    settings: Settings | None = None,
    db: AccountDB | None = None,
) -> tuple[set[str], set[str]]:
    """Return protected (emails, user_ids) that must never be kicked from any Workspace."""
    data = team_config.load_all()
    accounts = data.get("accounts") if isinstance(data.get("accounts"), dict) else {}
    names = settings.mother_profiles() if settings else list(accounts.keys())
    emails: set[str] = set()
    user_ids: set[str] = set()
    for name in names:
        prof = accounts.get(name)
        if not isinstance(prof, dict):
            continue
        if not bool(prof.get("protected", True)):
            continue
        em = str(prof.get("email") or "").strip().casefold()
        if em:
            emails.add(em)
        tok = jwtinfo.decode(str(prof.get("authorization") or ""))
        tok_em = str(tok.get("email") or "").strip().casefold()
        if tok_em:
            emails.add(tok_em)
        tok_uid = str(tok.get("user_id") or "").strip()
        if tok_uid:
            user_ids.add(tok_uid)
    if db is not None:
        emails.update(db.list_protected_emails())
        for snap in db.list_mother_snapshots():
            if not bool(snap.get("protected", True)):
                continue
            em = str(snap.get("email") or "").strip().casefold()
            if em:
                emails.add(em)
    return emails, user_ids


def _is_jwt_expired(token: str, *, leeway_seconds: int = 60) -> bool:
    info = jwtinfo.decode(token)
    exp_in = info.get("expires_in")
    if isinstance(exp_in, int):
        return exp_in <= max(0, leeway_seconds)
    return False


def list_configured_mothers(settings: Settings) -> list[dict[str, Any]]:
    data = team_config.load_all()
    accounts = data.get("accounts") if isinstance(data.get("accounts"), dict) else {}
    active = str(data.get("active") or "")
    out: list[dict[str, Any]] = []
    for profile in settings.mother_profiles():
        prof = accounts.get(profile)
        if not isinstance(prof, dict):
            continue
        tok = jwtinfo.decode(str(prof.get("authorization") or ""))
        exp_in = tok.get("expires_in")
        out.append(
            {
                "profile": profile,
                "active": profile == active,
                "email": str(prof.get("email") or tok.get("email") or ""),
                "account_id": str(prof.get("account_id") or ""),
                "protected": bool(prof.get("protected", True)),
                "enabled": bool(prof.get("enabled", True)),
                "token_expired": isinstance(exp_in, int) and exp_in <= 0,
                "has_token": bool(str(prof.get("authorization") or "").strip()),
                "has_session_token": bool(prof.get("session_token")),
                "has_credentials": bool(prof.get("password") and prof.get("totp")),
                "expires_in": exp_in,
            }
        )
    return out


def _mapping_membership_unverified() -> ProtocolError:
    return ProtocolError("无法验证工作空间实时成员", code="workspace_membership_unverified", retryable=False)


def _mapping_member(raw: Any, workspace_id: str) -> dict[str, Any]:
    """Validate the raw member before norm_member can supply permissive defaults."""
    if not isinstance(raw, dict):
        raise _mapping_membership_unverified()
    emails = []
    for key in ("email", "email_address"):
        if key not in raw:
            continue
        email = raw[key]
        if (not isinstance(email, str) or email.count("@") != 1
                or not all(email.split("@"))
                or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in email)):
            raise _mapping_membership_unverified()
        emails.append(email.lower())
    if not emails or len(set(emails)) != 1:
        raise _mapping_membership_unverified()
    for key in ("id", "user_id", "account_user_id"):
        value = raw.get(key)
        if value is not None and (not isinstance(value, str) or value != value.strip()):
            raise _mapping_membership_unverified()
    if "account_id" in raw and raw["account_id"] != workspace_id:
        raise _mapping_membership_unverified()
    if "plan_type" in raw and raw["plan_type"] not in ("team", "business", "enterprise", "edu"):
        raise _mapping_membership_unverified()
    if "structure" in raw and raw["structure"] != "workspace":
        raise _mapping_membership_unverified()
    status = raw.get("status")
    if "status" in raw:
        if not isinstance(status, str) or not status or status != status.strip():
            raise _mapping_membership_unverified()
    elif "deactivated_time" not in raw:
        raise _mapping_membership_unverified()
    # Follow norm_member for explicit deactivated_time; absence proves nothing.
    deactivated = raw.get("deactivated_time")
    if deactivated is not None:
        if (not isinstance(deactivated, str) or not deactivated.strip()
                or status == "active"):
            raise _mapping_membership_unverified()
    return norm_member(raw)


_MAPPING_OWNER_ROLES = frozenset(("account-owner", "account-admin", "owner"))


def _mapping_local_owner_profiles(
    settings: Settings,
    db: AccountDB,
    workspace_id: str,
) -> list[dict[str, Any]]:
    """Build in-memory read-only profiles from exact local Owner seats."""
    try:
        seats = db.list_seat_credentials(
            workspace_id=workspace_id,
            status="active",
            limit=50,
            include_secrets=True,
        )
    except Exception:
        return []
    if not isinstance(seats, list):
        return []

    def role_rank(row: Mapping[str, Any]) -> int:
        return 0 if str(row.get("team_role") or "").strip() == "account-owner" else 1

    profiles: list[dict[str, Any]] = []
    seen_emails: set[str] = set()
    for seat in sorted(seats, key=role_rank):
        if not isinstance(seat, dict):
            continue
        if (seat.get("workspace_id") != workspace_id
                or seat.get("seat_status") != "active"
                or str(seat.get("team_role") or "").strip() not in _MAPPING_OWNER_ROLES):
            continue
        email = str(seat.get("email") or "").strip().casefold()
        if not email or email in seen_emails:
            continue
        token = str(seat.get("access_token") or "").strip()
        if not token:
            try:
                account = db.get_account_by_email(email, include_secrets=True, include_logs=False)
            except Exception:
                account = None
            if isinstance(account, dict) and str(account.get("team_account_id") or "").strip() == workspace_id:
                account_role = str(account.get("team_role") or "").strip()
                if account_role in _MAPPING_OWNER_ROLES:
                    token = str(account.get("web_access_token") or account.get("access_token") or "").strip()
        if not token:
            continue
        authorization = token if token.lower().startswith("bearer ") else f"Bearer {token}"
        profiles.append(
            _apply_settings_proxy_pool(
                {
                    "account_id": workspace_id,
                    "email": email,
                    "authorization": authorization,
                    "enabled": True,
                    "plan_type": str(seat.get("plan_type") or "team").strip().lower() or "team",
                    "structure": "workspace",
                },
                settings,
            )
        )
        seen_emails.add(email)
    return profiles


def read_workspace_members_for_mapping(
    settings: Settings,
    db: AccountDB,
    workspace_id: str,
    *,
    router: ProxyHealthRouter | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Read complete live membership for one exact workspace, without repairing state.

    Only configured, enabled entries with existing authorization/cookies are used first.
    If no configured entry succeeds, exact active local Owner seats for this workspace
    provide in-memory read-only OAuth profiles. Snapshots never verify membership.
    At most three entries and 50 pages of 100 members are read, with a 12-second
    request timeout and no retries, session refresh, or login.
    """
    def check_cancel() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise ProtocolError("工作空间成员读取已取消", code="sub2_cancelled", retryable=False)

    try:
        check_cancel()
        if (not isinstance(workspace_id, str) or not workspace_id
                or workspace_id != workspace_id.strip() or workspace_id == "default"):
            raise _mapping_membership_unverified()
        data = team_config.load_all()
        accounts = data.get("accounts") if isinstance(data, dict) else {}
        if not isinstance(accounts, dict):
            accounts = {}
        profile_specs: list[tuple[str, dict[str, Any]]] = []
        seen_profiles: set[str] = set()
        for name in settings.mother_profiles():
            check_cancel()
            if name in seen_profiles:
                continue
            seen_profiles.add(name)
            entry = accounts.get(name)
            if (not isinstance(entry, dict) or entry.get("account_id") != workspace_id
                    or entry.get("enabled", True) is not True):
                continue
            if "plan_type" in entry and entry["plan_type"] not in ("team", "business", "enterprise", "edu"):
                continue
            if "structure" in entry and entry["structure"] != "workspace":
                continue
            if not any(isinstance(entry.get(key), str) and entry[key].strip()
                       for key in ("authorization", "cookie")):
                continue
            profile_specs.append((name, _apply_settings_proxy_pool({**team_config.DEFAULT_PROFILE, **entry, "name": name}, settings)))

        for index, profile in enumerate(_mapping_local_owner_profiles(settings, db, workspace_id), start=1):
            profile_specs.append((f"local-owner-{index}", profile))

        attempted = 0
        for name, profile in profile_specs:
            check_cancel()
            if attempted >= 3:
                break
            attempted += 1
            profile = {**profile, "name": name}
            # Client.request starts attempt at -1: retries=0 makes exactly one attempt.
            profile.update(auto_heal=False, timeout=12.0, retries=0, qps_delay=0)
            check_cancel()
            client = Client(profile=profile, router=router)
            try:
                client.heal = False
                members: list[dict[str, Any]] = []
                seen_emails: set[str] = set()
                seen_ids: set[str] = set()
                seen_account_user_ids: set[str] = set()
                total = None
                for offset in range(0, 5000, 100):
                    check_cancel()
                    if client.account_id != workspace_id:
                        raise _mapping_membership_unverified()
                    page = client.get(
                        EP["members"].format(account_id=quote(workspace_id, safe="")),
                        params={"offset": offset, "limit": 100},
                        route=route_from_template(EP["members"]),
                        extra_headers={"chatgpt-account-id": workspace_id},
                    )
                    check_cancel()
                    if client.account_id != workspace_id or not isinstance(page, dict):
                        raise _mapping_membership_unverified()
                    page_total = page.get("total")
                    items = page.get("items")
                    if (type(page_total) is not int or not 0 <= page_total <= 5000
                            or not isinstance(items, list)
                            or (total is not None and page_total != total)):
                        raise _mapping_membership_unverified()
                    total = page_total
                    if len(items) != min(100, total - offset):
                        raise _mapping_membership_unverified()
                    for key, expected in (("offset", offset), ("limit", 100)):
                        if key in page and (type(page[key]) is not int or page[key] != expected):
                            raise _mapping_membership_unverified()
                    if "account_id" in page and page["account_id"] != workspace_id:
                        raise _mapping_membership_unverified()
                    for raw in items:
                        member = _mapping_member(raw, workspace_id)
                        for key, seen in (("email", seen_emails), ("id", seen_ids),
                                          ("account_user_id", seen_account_user_ids)):
                            value = member[key]
                            if value:
                                if value in seen:
                                    raise _mapping_membership_unverified()
                                seen.add(value)
                        members.append(member)
                    if len(members) == total:
                        break
                else:
                    raise _mapping_membership_unverified()
            except ApiError:
                # Discard this entry's partial read; fail over only within the exact workspace.
                check_cancel()
                if client.account_id != workspace_id:
                    raise _mapping_membership_unverified()
                continue
            finally:
                client.session.close()
            check_cancel()
            return {"workspace_id": workspace_id, "members": members}
    except ProtocolError as exc:
        check_cancel()
        if exc.code == "sub2_cancelled":
            raise ProtocolError("工作空间成员读取已取消", code="sub2_cancelled", retryable=False) from None
        raise _mapping_membership_unverified() from None
    except Exception:
        check_cancel()
        raise _mapping_membership_unverified() from None
    check_cancel()
    raise _mapping_membership_unverified()


def _safe_profile_slug(email: str, existing: set[str]) -> str:
    local = (email.split("@", 1)[0] if "@" in email else email).strip().lower()
    cleaned = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in local)[:24].strip("_") or "mother"
    cand = cleaned
    idx = 2
    while cand in existing:
        cand = f"{cleaned[:18]}_{idx}"
        idx += 1
    existing.add(cand)
    return cand


def import_mothers_text(
    text: str,
    settings: Settings,
    *,
    protected: bool = False,
    enabled: bool = True,
) -> dict[str, Any]:
    """Import Mother accounts in `email----password----totp`, `profile----email----password----totp`, or `profile----email----account_id----token`."""
    data = team_config.load_all()
    accounts = data.get("accounts")
    if not isinstance(accounts, dict):
        accounts = {}
        data["accounts"] = accounts
    existing_names = set(accounts.keys())
    email_to_profile = {
        str(v.get("email") or "").strip().casefold(): k
        for k, v in accounts.items()
        if isinstance(v, dict) and str(v.get("email") or "").strip()
    }

    added = 0
    updated = 0
    skipped = 0
    errors: list[str] = []
    imported_profiles: list[str] = []

    for idx, raw_line in enumerate(str(text or "").splitlines(), start=1):
        s = raw_line.strip()
        if not s or s.startswith("#"):
            continue
        sep = "----" if "----" in s else ("|" if "|" in s else "")
        if not sep:
            skipped += 1
            errors.append(f"第 {idx} 行缺少分隔符 (---- 或 |)")
            continue
        parts = [p.strip() for p in s.split(sep)]

        profile = ""
        email = ""
        password = ""
        totp = ""
        account_id = ""
        authorization = ""

        # Case A: email----password----totp (3 parts, parts[0] has @)
        if len(parts) == 3 and "@" in parts[0]:
            email = parts[0].casefold()
            password = parts[1]
            try:
                totp = normalize_totp_secret(parts[2])
            except Exception:
                totp = parts[2]
            profile = email_to_profile.get(email) or _safe_profile_slug(email, existing_names)
        # Case B: profile----email----password----totp (4 parts, parts[1] has @, not Bearer/eyJ)
        elif len(parts) == 4 and "@" in parts[1] and not parts[3].lower().startswith(("bearer ", "eyj")):
            profile = parts[0] or _safe_profile_slug(parts[1], existing_names)
            email = parts[1].casefold()
            password = parts[2]
            try:
                totp = normalize_totp_secret(parts[3])
            except Exception:
                totp = parts[3]
        # Case C: profile----email----account_id----Bearer xxx (4 parts token import)
        elif len(parts) >= 4 and "@" in parts[1] and parts[3].lower().startswith(("bearer ", "eyj")):
            profile = parts[0] or _safe_profile_slug(parts[1], existing_names)
            email = parts[1].casefold()
            account_id = parts[2]
            auth_raw = parts[3]
            authorization = auth_raw if auth_raw.lower().startswith("bearer ") else f"Bearer {auth_raw}"
        else:
            skipped += 1
            errors.append(f"第 {idx} 行格式无法识别")
            continue

        if not email or "@" not in email:
            skipped += 1
            errors.append(f"第 {idx} 行邮箱无效")
            continue

        is_new = profile not in accounts
        prof = dict(accounts.get(profile) or {})
        prof["email"] = email
        if password:
            prof["password"] = password
        if totp:
            prof["totp"] = totp
        if account_id:
            prof["account_id"] = account_id
        if authorization:
            prof["authorization"] = authorization
        if is_new:
            prof["protected"] = bool(protected)
        prof["enabled"] = bool(enabled)
        prof = _apply_settings_proxy_pool(prof, settings)

        accounts[profile] = prof
        email_to_profile[email] = profile
        existing_names.add(profile)
        imported_profiles.append(profile)
        if is_new:
            added += 1
        else:
            updated += 1

    if added or updated:
        team_config.save_all(data)
        # If MOTHER_PROFILES env is explicitly set, keep it synced with new profiles
        raw_env = settings.get("MOTHER_PROFILES", "").strip()
        if raw_env:
            cur_list = [p.strip() for p in raw_env.replace("，", ",").split(",") if p.strip()]
            for p in imported_profiles:
                if p not in cur_list:
                    cur_list.append(p)
            settings.update_env({"MOTHER_PROFILES": ",".join(cur_list)})

    return {
        "added": added,
        "updated": updated,
        "skipped": skipped,
        "profiles": imported_profiles,
        "errors": errors[:20],
    }


def parse_account_check_workspaces(payload: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Extract Team/Business/Enterprise workspaces from /backend-api/accounts/check/v4-2023-04-27 response."""
    if not isinstance(payload, Mapping):
        return []
    accounts = payload.get("accounts")
    items: list[Mapping[str, Any]] = []
    if isinstance(accounts, Mapping):
        items = [v for v in accounts.values() if isinstance(v, Mapping)]
    elif isinstance(accounts, list):
        items = [v for v in accounts if isinstance(v, Mapping)]

    seen: set[str] = set()
    team_ws: list[dict[str, Any]] = []
    for item in items:
        acc = item.get("account") if isinstance(item.get("account"), Mapping) else item
        ent = item.get("entitlement") if isinstance(item.get("entitlement"), Mapping) else {}
        plan = str(ent.get("subscription_plan") or acc.get("plan_type") or "").strip().lower()
        structure = str(acc.get("structure") or "").strip().lower()
        aid = str(acc.get("account_id") or acc.get("id") or "").strip()
        if not aid or aid == "default" or aid in seen:
            continue
        is_team = plan != "free" and (plan in {"team", "business", "enterprise", "edu"} or structure == "workspace")
        if not is_team:
            continue
        seen.add(aid)
        team_ws.append(
            {
                "account_id": aid,
                "plan_type": plan or "team",
                "name": str(acc.get("name") or "").strip(),
                "role": str(acc.get("account_user_role") or acc.get("role") or "").strip(),
                "is_deactivated": bool(acc.get("is_deactivated") or acc.get("deactivated")),
            }
        )
    return team_ws


def discover_account_workspaces(access_token: str, *, proxy: str = "", timeout: float = 20.0) -> list[dict[str, Any]]:
    """Query chatgpt.com/backend-api/accounts/check/v4-2023-04-27 and return all Team/Business workspaces."""
    tok = str(access_token or "").strip()
    if not tok:
        return []
    if tok.lower().startswith("bearer "):
        tok = tok[7:].strip()
    headers = {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/json",
        "Referer": "https://chatgpt.com/",
    }
    with _cffi_session() as sess:
        kwargs: dict[str, Any] = {"headers": headers, "timeout": timeout}
        if proxy:
            kwargs["proxies"] = {"http": proxy, "https": proxy}
        resp = sess.get(ACCOUNT_CHECK_URL, **kwargs)
        status = int(resp.status_code or 0)
        if status != 200:
            raise ProtocolError(
                f"账号空间探测失败: HTTP {status}", code="workspace_discovery_http", status=status,
                retryable=status in {403, 408, 429, 500, 502, 503, 504},
            )
        try:
            payload = resp.json()
        except Exception as exc:
            raise ProtocolError("账号空间探测返回无效 JSON", code="workspace_discovery_response") from exc
        if not isinstance(payload, Mapping) or not isinstance(payload.get("accounts"), (Mapping, list)):
            raise ProtocolError("账号空间探测返回缺少 accounts 数据", code="workspace_discovery_response")
        return parse_account_check_workspaces(payload)


def _discover_team_workspace_id(access_token: str, *, proxy: str = "", timeout: float = 20.0) -> str:
    """Return the first Team/Business workspace UUID found on the account."""
    ws_list = discover_account_workspaces(access_token, proxy=proxy, timeout=timeout)
    return str(ws_list[0]["account_id"]) if ws_list else ""


def auto_group_discovered_workspaces(
    account: Mapping[str, Any],
    discovered: list[Mapping[str, Any]],
    settings: Settings,
    db: AccountDB,
    *,
    register_mother: bool = True,
    access_token: str = "",
    session_token: str = "",
) -> list[str]:
    """Persist discovered Team Workspaces for an account, group by Workspace ID, and register Owners."""
    with team_config._CONFIG_LOCK:
        return _auto_group_discovered_workspaces(
            account, discovered, settings, db, register_mother=register_mother,
            access_token=access_token, session_token=session_token,
        )


def _auto_group_discovered_workspaces(
    account: Mapping[str, Any],
    discovered: list[Mapping[str, Any]],
    settings: Settings,
    db: AccountDB,
    *,
    register_mother: bool,
    access_token: str,
    session_token: str,
) -> list[str]:
    import json as _json

    aid_row = str(account.get("id") or "").strip()
    email = str(account.get("email") or "").strip().casefold()
    password = str(account.get("password") or "")
    totp = str(account.get("totp_secret") or account.get("totp") or "")
    tok = str(access_token or account.get("web_access_token") or account.get("access_token") or "").strip()
    if tok.lower().startswith("bearer "):
        tok = tok[7:].strip()
    sess_tok = str(session_token or "").strip()
    if not email or not discovered:
        return []

    wids: list[str] = []
    data = team_config.load_all() if register_mother else {}
    cfg_accounts = data.get("accounts") if isinstance(data.get("accounts"), dict) else {}
    cfg_changed = False
    new_profiles: list[str] = []
    ws_meta = db.list_workspaces_meta()

    for ws in discovered:
        wid = str(ws.get("account_id") or "").strip()
        if not wid or db.is_locally_deleted(email, wid):
            continue
        wids.append(wid)
        role = str(ws.get("role") or "account-owner").strip() or "account-owner"
        plan = str(ws.get("plan_type") or "team").strip().lower() or "team"
        if plan == "free":
            continue
        ws_name = str(ws.get("name") or "").strip()
        if ws_name and wid not in ws_meta:
            try:
                db.upsert_workspace_meta(wid, alias=ws_name)
                ws_meta[wid] = {"account_id": wid, "alias": ws_name}
            except Exception:
                pass

        # Mirror membership into matrix seat_credentials
        db.upsert_seat_credential(
            email,
            wid,
            account_id=aid_row,
            team_role=role,
            plan_type=plan,
            seat_status="abnormal" if ws.get("is_deactivated") else "active",
        )

        # Register Team owner/admin account as an operator profile in that Workspace
        if register_mother and role in {"account-owner", "account-admin", "owner", ""} and not ws.get("is_deactivated"):
            matched_prof = ""
            for p_name, p_cfg in cfg_accounts.items():
                if not isinstance(p_cfg, dict):
                    continue
                if str(p_cfg.get("email") or "").strip().casefold() == email and (
                    not p_cfg.get("account_id") or str(p_cfg.get("account_id")).strip() == wid
                ):
                    matched_prof = p_name
                    break
            if not matched_prof:
                matched_prof = _safe_profile_slug(email, set(cfg_accounts.keys()))
                is_new = True
            else:
                is_new = False
            prof = dict(cfg_accounts.get(matched_prof) or {})
            prof["email"] = email
            prof["account_id"] = wid
            if password:
                prof["password"] = password
            if totp:
                prof["totp"] = totp
            if tok and (is_new or not str(prof.get("authorization") or "").strip()):
                prof["authorization"] = f"Bearer {tok}"
                prof["token_source"] = "web_login"
                prof["enabled"] = True
            if sess_tok:
                prof["session_token"] = sess_tok
            if is_new:
                prof["protected"] = False
            prof.setdefault("enabled", True)
            prof = _apply_settings_proxy_pool(prof, settings)
            cfg_accounts[matched_prof] = prof
            cfg_changed = True
            new_profiles.append(matched_prof)

    if cfg_changed:
        data["accounts"] = cfg_accounts
        team_config.save_all(data)
        raw_env = settings.get("MOTHER_PROFILES", "").strip()
        if raw_env:
            cur_list = [p.strip() for p in raw_env.replace("，", ",").split(",") if p.strip()]
            for p in new_profiles:
                if p not in cur_list:
                    cur_list.append(p)
            settings.update_env({"MOTHER_PROFILES": ",".join(cur_list)})

    if aid_row and wids:
        updates: dict[str, Any] = {"discovered_workspaces": _json.dumps(wids)}
        if not str(account.get("team_account_id") or "").strip():
            updates["team_account_id"] = wids[0]
            updates["joined_ok"] = 1
            first_role = str(discovered[0].get("role") or "account-owner")
            updates["team_role"] = first_role
            if first_role == "account-owner":
                updates["owner_ok"] = 1
        db.update_fields(aid_row, **updates)
    return wids


def register_workspace_pool_owners(snap: Mapping[str, Any], settings: Settings, db: AccountDB) -> list[str]:
    """Register local accounts confirmed as Owners by a successful workspace read."""
    wid = str(snap.get("account_id") or "").strip()
    if not wid:
        return []
    added: list[str] = []
    with team_config._CONFIG_LOCK:
        data = team_config.load_all()
        accounts = data["accounts"]
        for member in snap.get("members") or []:
            if member.get("role") != "account-owner" or member.get("status") == "deactivated":
                continue
            email = str(member.get("email") or "").strip().casefold()
            if not email or db.is_locally_deleted(email, wid):
                continue
            if any(
                str(p.get("email") or "").strip().casefold() == email
                and str(p.get("account_id") or "").strip() == wid
                for p in accounts.values() if isinstance(p, dict)
            ):
                continue
            account = db.get_account_by_email(email, include_secrets=True, include_logs=False)
            if not account:
                continue
            name = _safe_profile_slug(email, set(accounts))
            token = str(account.get("web_access_token") or account.get("access_token") or "").strip()
            if token.lower().startswith("bearer "):
                token = token[7:].strip()
            profile = {
                "email": email, "account_id": wid,
                "password": str(account.get("password") or ""),
                "totp": str(account.get("totp_secret") or ""),
                "protected": bool(account.get("is_protected")), "enabled": True,
            }
            if token:
                profile["authorization"] = "Bearer " + token
                profile["token_source"] = "web_login" if account.get("web_access_token") else "oauth"
            accounts[name] = _apply_settings_proxy_pool(profile, settings)
            added.append(name)
        if added:
            team_config.save_all(data)
            raw = settings.get("MOTHER_PROFILES", "").strip()
            if raw:
                names = [p.strip() for p in raw.replace("，", ",").split(",") if p.strip()]
                settings.update_env({"MOTHER_PROFILES": ",".join(dict.fromkeys(names + added))})
            db.notify_change()
    return added


def reconcile_pool_owner_entries(settings: Settings, db: AccountDB) -> list[str]:
    """Link confirmed local Owner seats without fetching upstream or restoring deleted seats."""
    db.reconcile_kicked_memberships()
    seats = db.list_seat_credentials(limit=5000)
    known = {(s["email"].casefold(), s["workspace_id"]) for s in seats}
    grouped: dict[str, list[dict[str, str]]] = {}
    for seat in seats:
        if seat.get("seat_status") == "active" and seat.get("team_role") == "account-owner" and seat.get("plan_type") != "free":
            grouped.setdefault(seat["workspace_id"], []).append({"email": seat["email"], "role": "account-owner"})
    # Older unified accounts may predate the per-workspace seat table.
    for account in db.list_accounts(limit=2000):
        wid = str(account.get("team_account_id") or "")
        if (wid and account.get("joined_ok") and account.get("owner_ok")
                and account.get("team_role") == "account-owner"
                and (account["email"].casefold(), wid) not in known):
            grouped.setdefault(wid, []).append({"email": account["email"], "role": "account-owner"})
    added: list[str] = []
    for wid, members in grouped.items():
        added.extend(register_workspace_pool_owners({"account_id": wid, "members": members}, settings, db))
    return added


def web_login_and_discover(
    *,
    email: str,
    password: str,
    totp_secret: str,
    proxy: str = "",
    timeout: float = 40.0,
    stage_cb: Callable[[str], None] | None = None,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Log in cleanly via Web auth chain (without changing 2FA) and inspect all Team workspaces."""
    emit = log or (lambda _m: None)
    norm_totp = normalize_totp_secret(totp_secret or "") if totp_secret else ""
    if stage_cb:
        stage_cb("Web登录查席位")
    emit(f"开始 Web 协议登录并探测工作空间（不换 2FA）: {email}")
    try:
        tok = authflow.web_login(
            {"email": email, "password": password, "totp": norm_totp},
            proxy=proxy,
            timeout=timeout,
            log=emit,
            attempts=1,
        )
    except authflow.AuthError as exc:
        retryable = bool(getattr(exc, "retryable", False)) or exc.code in {
            "web_login_failed",
            "web_session_missing",
            "challenge_blocked",
            "network_error",
        }
        raise ProtocolError(str(exc), code=exc.code or "web_login_failed", retryable=retryable) from exc

    access_token = str(tok.get("access_token") or "").strip()
    session_token = str(tok.get("session_token") or "").strip()
    if not access_token:
        raise ProtocolError("Web 登录成功但缺少 access_token", code="web_session_missing", retryable=True)

    if stage_cb:
        stage_cb("查询空间席位")
    discovered = discover_account_workspaces(access_token, proxy=proxy, timeout=min(timeout, 25.0))
    return {
        "email": email,
        "access_token": access_token,
        "session_token": session_token,
        "discovered_workspaces": discovered,
    }


def refresh_or_login_mother(
    profile_name: str,
    settings: Settings,
    db: AccountDB,
    *,
    router: ProxyHealthRouter | None = None,
    force_login: bool = False,
) -> dict[str, Any]:
    """Refresh Mother token via session_token, or fall back to protocol web_login (+ workspace discovery)."""
    prof = _require_mother_profile(profile_name, settings)
    pool = prof.get("proxy_pool") or settings.proxy_pool()
    proxy = (router.pick(pool) if (router and pool) else (pool[0] if pool else ""))

    tok: dict[str, Any] | None = None
    if not force_login and prof.get("session_token"):
        try:
            tok = authflow.refresh(prof, proxy=proxy)
            if tok and tok.get("access_token"):
                stored = team_config.load_profile(profile_name)
                stored["authorization"] = "Bearer " + str(tok["access_token"]).strip()
                if tok.get("session_token"):
                    stored["session_token"] = str(tok["session_token"])
                team_config.save_profile(stored, profile_name)
                try:
                    return sync_mother_snapshot(
                        profile_name, settings, db, router=router, _relogin_on_401=False
                    )
                except ApiError as api_exc:
                    if getattr(api_exc, "status", None) == 401 and prof.get("password") and prof.get("totp"):
                        tok = None
                    else:
                        raise
        except ApiError:
            raise
        except Exception:
            tok = None

    if tok is None:
        email = str(prof.get("email") or "").strip()
        password = str(prof.get("password") or "").strip()
        totp = str(prof.get("totp") or "").strip()
        if not email or not password or not totp:
            raise ProtocolError(
                f"母号 {profile_name} Cookie 续期失败且缺少账密2FA",
                code="mother_refresh_failed",
                retryable=False,
            )
        bad_proxies: set[str] = set()
        max_hops = max(2, min(len(pool), 8)) if pool else 1
        last_login_exc: Exception | None = None
        for _ in range(max_hops):
            hop_proxy = (
                (router.pick(pool, exclude=bad_proxies) or pool[0])
                if (router and pool)
                else (pool[0] if pool else "")
            )
            try:
                tok = authflow.web_login(
                    {"email": email, "password": password, "totp": totp},
                    workspace_id=str(prof.get("account_id") or ""),
                    proxy=hop_proxy,
                    attempts=1,
                )
                if hop_proxy and router:
                    router.record_success(hop_proxy)
                last_login_exc = None
                break
            except Exception as exc:
                last_login_exc = exc
                if hop_proxy:
                    if router:
                        router.record_failure(hop_proxy, str(exc))
                    bad_proxies.add(hop_proxy)
                code = str(getattr(exc, "code", "") or "").lower()
                if code in {"password_missing", "invalid_user_password", "totp_invalid", "email_otp_required", "phone_required"}:
                    break
        if last_login_exc is not None:
            raise last_login_exc

    access_token = str((tok or {}).get("access_token") or "").strip()
    if not access_token:
        raise ProtocolError(f"母号 {profile_name} 续期未返回 access_token", code="mother_no_token")

    stored = team_config.load_profile(profile_name)
    stored["authorization"] = "Bearer " + access_token
    if tok and tok.get("session_token"):
        stored["session_token"] = str(tok["session_token"])
    if not str(stored.get("account_id") or "").strip():
        wid = _discover_team_workspace_id(access_token, proxy=proxy)
        if wid:
            stored["account_id"] = wid
    team_config.save_profile(stored, profile_name)
    return sync_mother_snapshot(profile_name, settings, db, router=router, _relogin_on_401=False)


def update_mothers_flags(
    profiles: list[str],
    *,
    enabled: bool | None = None,
    protected: bool | None = None,
) -> dict[str, Any]:
    data = team_config.load_all()
    accounts = data.get("accounts") if isinstance(data.get("accounts"), dict) else {}
    changed = 0
    for p in profiles:
        prof = accounts.get(p)
        if not isinstance(prof, dict):
            continue
        if enabled is not None:
            prof["enabled"] = bool(enabled)
        if protected is not None:
            prof["protected"] = bool(protected)
        changed += 1
    if changed:
        team_config.save_all(data)
    return {"ok": True, "updated": changed}


def delete_mothers(profiles: list[str], settings: Settings, db: AccountDB, *, delete_account: bool = False) -> dict[str, Any]:
    with team_config._CONFIG_LOCK:
        return _delete_mothers(profiles, settings, db, delete_account=delete_account)


def _mother_emails(accounts: dict[str, Any], db: AccountDB) -> dict[str, str]:
    snapshots = {s["profile"]: s for s in db.list_mother_snapshots()}
    return {
        name: str(prof.get("email") or jwtinfo.decode(str(prof.get("authorization") or "")).get("email")
                  or snapshots.get(name, {}).get("email") or "").strip().casefold()
        for name, prof in accounts.items() if isinstance(prof, dict)
    }


def delete_pool_accounts(account_ids: list[str], settings: Settings, db: AccountDB) -> dict[str, Any]:
    # Keep eligibility and both local pools stable while removing the same identity.
    with team_config._CONFIG_LOCK, db._write_lock:
        data = team_config.load_all()
        accounts = data.get("accounts") if isinstance(data.get("accounts"), dict) else {}
        emails = _mother_emails(accounts, db)
        rows = db.list_accounts_by_ids(account_ids)
        removable: list[dict[str, Any]] = []
        skipped_running = skipped_protected = 0
        for row in rows:
            email = str(row.get("email") or "").strip().casefold()
            related = [name for name, value in emails.items() if email and value == email]
            if row.get("is_protected") or any(bool(accounts[name].get("protected", True)) for name in related):
                skipped_protected += 1
            elif row.get("status") == "running":
                skipped_running += 1
            else:
                removable.append(row)
        deleted = db.delete_accounts([row["id"] for row in removable], skip_running=True)
        deleted_rows = [row for row in removable if db.get_account(row["id"]) is None]
        deleted_emails = {str(row["email"]).strip().casefold() for row in deleted_rows}
        profiles = [name for name, email in emails.items() if email in deleted_emails]
        result = _delete_mothers(profiles, settings, db, delete_account=False)
        # Remove any stale snapshot whose configuration entry was already absent.
        for snapshot in db.list_mother_snapshots():
            if snapshot["profile"] not in accounts and str(snapshot.get("email") or "").strip().casefold() in deleted_emails:
                db.delete_mother_snapshot(snapshot["profile"])
        if deleted:
            db.notify_change()
        return {
            "ok": True, "deleted": deleted, "deleted_ids": [row["id"] for row in deleted_rows],
            "deleted_profiles": result["deleted"], "skipped_running": skipped_running,
            "skipped_protected": skipped_protected,
        }


def _delete_mothers(profiles: list[str], settings: Settings, db: AccountDB, *, delete_account: bool) -> dict[str, Any]:
    data = team_config.load_all()
    accounts = data.get("accounts") if isinstance(data.get("accounts"), dict) else {}
    deleted: list[str] = []
    skipped_protected: list[str] = []
    skipped_running: list[str] = []
    deleted_wids: set[str] = set()
    emails = _mother_emails(accounts, db)
    for p in profiles:
        prof = accounts.get(p)
        if not isinstance(prof, dict):
            continue
        email = emails[p]
        related = ([name for name in accounts if email and emails.get(name) == email] or [p]) if delete_account else [p]
        account = db.get_account_by_email(email, include_logs=False) if email and delete_account else None
        if any(bool(accounts[name].get("protected", True)) for name in related) or (account and account.get("is_protected")):
            skipped_protected.append(p)
            continue
        if account and (account.get("status") == "running" or not db.delete_accounts([account["id"]], skip_running=True)):
            skipped_running.append(p)
            continue
        for name in related:
            wid = str(accounts[name].get("account_id") or "").strip()
            if wid:
                deleted_wids.add(wid)
            accounts.pop(name)
            deleted.append(name)
    if deleted:
        if data.get("active") in deleted:
            data["active"] = next(iter(accounts.keys()), "")
        team_config.save_all(data)
        raw_env = settings.get("MOTHER_PROFILES", "").strip()
        if raw_env:
            kept = [x.strip() for x in raw_env.replace("，", ",").split(",") if x.strip() and x.strip() not in deleted]
            settings.update_env({"MOTHER_PROFILES": ",".join(kept)})
        for p in deleted:
            db.delete_mother_snapshot(p)
        remaining_wids = {
            str(pv.get("account_id") or "").strip()
            for pv in accounts.values()
            if isinstance(pv, dict) and str(pv.get("account_id") or "").strip()
        }
        for wid in deleted_wids - remaining_wids:
            try:
                db.delete_workspace_meta(wid)
            except Exception:
                pass
    return {
        "ok": True, "deleted": deleted, "skipped_protected": skipped_protected,
        "errors": [f"{p}: 账号正在运行，已跳过删除" for p in skipped_running],
    }


def sync_mother_snapshot(
    profile_name: str,
    settings: Settings,
    db: AccountDB,
    *,
    router: ProxyHealthRouter | None = None,
    _relogin_on_401: bool = True,
) -> dict[str, Any]:
    prof = _require_mother_profile(profile_name, settings)
    with _workspace_operation_lock(settings, prof):
        return _sync_mother_snapshot(profile_name, settings, db, router=router, _relogin_on_401=_relogin_on_401)


def _sync_mother_snapshot(
    profile_name: str,
    settings: Settings,
    db: AccountDB,
    *,
    router: ProxyHealthRouter | None = None,
    _relogin_on_401: bool = True,
    _removed_member: tuple[str, str] | None = None,
) -> dict[str, Any]:
    prof = _require_mother_profile(profile_name, settings)
    if not str(prof.get("authorization") or "").strip() and not str(prof.get("session_token") or "").strip():
        raise ProtocolError(f"母号 {profile_name} 缺少凭证 (authorization / session_token)", code="mother_no_token")

    orig_auth = str(prof.get("authorization") or "")
    orig_sess = str(prof.get("session_token") or "")
    client = Client(profile=prof, router=router)
    try:
        acc_id = str(client.account_id or prof.get("account_id") or "")
        seats, members, invites = _read_workspace_snapshot(client, router)
        if _removed_member and any(_matches_member(m, *_removed_member) for m in members):
            # Do not save an eventually-consistent read or re-register the removed Owner.
            raise ProtocolError("上游成员列表仍包含被移除成员，请稍后同步", code="member_removal_pending")
        invites = _pending_invites(invites)
        tok = jwtinfo.decode(str(client.profile.get("authorization") or ""))

        # Persist auto-healed authorization / session_token back to config.json if updated during API calls
        new_auth = str(client.profile.get("authorization") or "")
        new_sess = str(client.profile.get("session_token") or "")
        if (new_auth and new_auth != orig_auth) or (new_sess and new_sess != orig_sess):
            try:
                stored = team_config.load_profile(profile_name)
                if new_auth:
                    stored["authorization"] = new_auth
                if new_sess:
                    stored["session_token"] = new_sess
                team_config.save_profile(stored, set_active=False)
            except Exception:
                pass
        email = str(client.profile.get("email") or tok.get("email") or "")
        if not email:
            for m in members:
                if str(m.get("user_id") or m.get("id") or "") == str(tok.get("user_id") or ""):
                    email = str(m.get("email") or "")
                    break
        my_role = ""
        for m in members:
            if email and str(m.get("email") or "").strip().casefold() == email.casefold():
                my_role = str(m.get("role") or "")
                break

        used_val = seats.get("seats_in_use")
        if used_val is None:
            used_val = seats.get("in_use")
        if used_val is None:
            used_val = seats.get("seats_used")
        if used_val is None:
            used_val = len(members)

        ent_val = seats.get("seats_entitled")
        if ent_val is None:
            ent_val = seats.get("entitled")
        if not ent_val:
            ent_val = seats.get("maximum_seats")
        if not ent_val and seats.get("available"):
            ent_val = int(used_val or 0) + int(seats.get("available") or 0)

        snap = {
            "profile": profile_name,
            "email": email,
            "account_id": acc_id,
            "protected": bool(prof.get("protected", True)),
            "enabled": bool(prof.get("enabled", True)),
            "role": my_role or "account-owner",
            "plan_type": str(
                seats.get("plan_type") or seats.get("plan") or seats.get("plan_name") or tok.get("plan") or "team"
            ),
            "seats_used": int(used_val or 0),
            "seats_entitled": int(ent_val or 0),
            "pending_invites": len(invites),
            "token_status": "expired" if (isinstance(tok.get("expires_in"), int) and tok["expires_in"] <= 0) else "valid",
            "members": members,
            "invites": invites,
            "last_error": "",
            "synced_at": utc_now(),
        }
        _save_workspace_snapshot(db, snap)
        register_workspace_pool_owners(snap, settings, db)
        return snap
    except Exception as exc:
        if isinstance(exc, ProtocolError) and exc.code == "member_removal_pending":
            raise
        if (
            _relogin_on_401
            and isinstance(exc, ApiError)
            and getattr(exc, "status", None) == 401
            and str(prof.get("email") or "").strip()
            and str(prof.get("password") or "").strip()
            and str(prof.get("totp") or "").strip()
        ):
            return refresh_or_login_mother(
                profile_name, settings, db, router=router, force_login=True
            )
        previous = next((s for s in db.list_mother_snapshots() if s["profile"] == profile_name), {})
        err_snap = {
            "profile": profile_name,
            "email": str(prof.get("email") or ""),
            "account_id": str(prof.get("account_id") or ""),
            "protected": bool(prof.get("protected", True)),
            "enabled": bool(prof.get("enabled", True)),
            "role": "",
            "plan_type": "team",
            "seats_used": previous.get("seats_used", 0),
            "seats_entitled": previous.get("seats_entitled", 0),
            "pending_invites": previous.get("pending_invites", 0),
            "token_status": "error",
            "members": previous.get("members", []),
            "invites": previous.get("invites", []),
            "last_error": str(exc)[:300],
            "synced_at": previous.get("synced_at") or utc_now(),
        }
        db.upsert_mother_snapshot(err_snap)
        raise
    finally:
        try:
            client.session.close()
        except Exception:
            pass


def _mother_health_rank(m: Mapping[str, Any], snap: Mapping[str, Any] | None = None) -> tuple[int]:
    """Lower rank means healthier Mother candidate for Workspace operations (stable order on ties)."""
    s = snap or {}
    tok_err = (s.get("token_status") in ("error", "expired")) or bool(m.get("token_expired"))
    has_tok = bool(m.get("has_token", bool(str(m.get("authorization") or "").strip())))
    if not has_tok:
        tier = 3
    elif tok_err:
        tier = 2
    elif not s.get("synced_at"):
        tier = 1
    else:
        tier = 0
    return (tier,)


def build_workspaces_summary(
    mothers: list[Mapping[str, Any]],
    meta_map: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Group Mother entries by Team Workspace (`account_id`) and compute deduplicated seat stats."""
    meta = meta_map or {}
    groups: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for raw in mothers:
        m = dict(raw)
        wid = str(m.get("account_id") or "").strip()
        gkey = wid if wid else f"unassigned:{m.get('profile') or ''}"
        if gkey not in groups:
            groups[gkey] = []
            order.append(gkey)
        groups[gkey].append(m)

    workspaces: list[dict[str, Any]] = []
    total_entitled = 0
    total_used = 0
    total_pending = 0
    total_free = 0
    total_non_owner = 0
    err_mothers = 0
    prot_mothers = 0
    en_mothers = 0

    for gkey in order:
        items = groups[gkey]
        wid = str(items[0].get("account_id") or "").strip()
        is_unassigned = not wid
        ranked = sorted(items, key=lambda x: (0 if x.get("enabled", True) else 1, *_mother_health_rank(x, x)))
        # Freshest synced healthy snapshot inside the workspace supplies authoritative seat/member counts
        with_sync = [x for x in ranked if x.get("synced_at") and x.get("token_status") not in ("error", "expired")]
        if not with_sync:
            with_sync = [x for x in ranked if x.get("synced_at")]
        rep = max(with_sync, key=lambda x: str(x.get("synced_at") or "")) if with_sync else ranked[0]

        used = int(rep.get("seats_used") or 0)
        ent = int(rep.get("seats_entitled") or 0)
        pend = int(rep.get("pending_invites") or 0)
        free = max(0, ent - used - pend) if ent > 0 else 0
        members = list(rep.get("members") or [])
        non_owners = sum(1 for mem in members if str(mem.get("role") or "") != "account-owner")

        has_enabled_healthy = any(
            x.get("enabled", True) and x.get("token_status") != "error" and not x.get("token_expired")
            for x in items
        )
        enabled_cnt = sum(1 for x in items if x.get("enabled", True))
        prot_cnt = sum(1 for x in items if x.get("protected", True))
        online_cnt = sum(
            1
            for x in items
            if x.get("enabled", True)
            and x.get("synced_at")
            and x.get("token_status") != "error"
            and not x.get("token_expired")
        )
        err_cnt = sum(1 for x in items if x.get("token_status") == "error" or x.get("token_expired"))

        prot_mothers += prot_cnt
        en_mothers += enabled_cnt
        err_mothers += err_cnt

        if not is_unassigned:
            total_entitled += ent
            total_used += used
            total_pending += pend
            if has_enabled_healthy:
                total_free += free
            total_non_owner += non_owners

        ws_meta = meta.get(wid, {}) if wid else {}
        workspaces.append(
            {
                "group_key": gkey,
                "account_id": wid,
                "short_id": wid[:8] if wid else "待发现",
                "is_unassigned": is_unassigned,
                "alias": str(ws_meta.get("alias") or ""),
                "note": str(ws_meta.get("note") or ""),
                "plan_type": str(rep.get("plan_type") or "team"),
                "seats_used": used,
                "seats_entitled": ent,
                "pending_invites": pend,
                "seats_free": free,
                "members": members,
                "member_count": len(members),
                "non_owner_count": non_owners,
                "synced_at": str(rep.get("synced_at") or ""),
                "primary_profile": str(ranked[0].get("profile") or ""),
                "profiles": [str(x.get("profile") or "") for x in items],
                "mothers": items,
                "mother_count": len(items),
                "enabled_count": enabled_cnt,
                "protected_count": prot_cnt,
                "online_count": online_cnt,
                "error_count": err_cnt,
            }
        )

    ws_stats = {
        "workspace_count": sum(1 for w in workspaces if not w["is_unassigned"]),
        "unassigned_count": sum(1 for w in workspaces if w["is_unassigned"]),
        "mother_count": len(mothers),
        "protected_mothers": prot_mothers,
        "enabled_mothers": en_mothers,
        "seats_entitled": total_entitled,
        "seats_used": total_used,
        "pending_invites": total_pending,
        "seats_free": total_free,
        "non_owner_members": total_non_owner,
        "error_mothers": err_mothers,
    }
    return workspaces, ws_stats


def pick_mother_candidates(settings: Settings, db: AccountDB, preferred: str = "auto") -> list[str]:
    """Return ordered Mother profile names: workspace-deduped seat routing + same-workspace failover."""
    data = team_config.load_all()
    accounts = data.get("accounts") if isinstance(data.get("accounts"), dict) else {}
    mothers = settings.mother_profiles()
    if not mothers:
        raise ProtocolError("未配置任何母号 (config/config.json)", code="no_mothers", retryable=False)

    snaps = {s["profile"]: s for s in db.list_mother_snapshots()}

    def _info(prof_name: str) -> dict[str, Any]:
        cfg_p = accounts.get(prof_name) if isinstance(accounts.get(prof_name), dict) else {}
        s = snaps.get(prof_name) or {}
        tok = jwtinfo.decode(str(cfg_p.get("authorization") or ""))
        exp_in = tok.get("expires_in")
        return {
            "profile": prof_name,
            "account_id": str(cfg_p.get("account_id") or s.get("account_id") or "").strip(),
            "enabled": bool(cfg_p.get("enabled", s.get("enabled", True))),
            "has_token": bool(str(cfg_p.get("authorization") or "").strip()),
            "token_expired": isinstance(exp_in, int) and exp_in <= 0,
            "token_status": str(s.get("token_status") or ""),
            "seats_used": int(s.get("seats_used") or 0),
            "seats_entitled": int(s.get("seats_entitled") or 0),
            "pending_invites": int(s.get("pending_invites") or 0),
            "synced_at": str(s.get("synced_at") or ""),
        }

    infos = {p: _info(p) for p in mothers}
    pref = str(preferred or "auto").strip()

    # Target an explicit Workspace (`ws:<account_id>` or matching Workspace UUID)
    ws_target = pref[3:].strip() if pref.startswith("ws:") else ""
    if not ws_target and pref and pref != "auto" and pref not in mothers:
        if any(i["account_id"] == pref for i in infos.values()):
            ws_target = pref

    if ws_target:
        ws_items = [i for i in infos.values() if i["account_id"] == ws_target]
        if not ws_items:
            raise ProtocolError(f"未找到 Workspace {ws_target} 下的母号", code="mother_not_found", retryable=False)
        enabled_ws = [i for i in ws_items if i["enabled"]]
        if not enabled_ws:
            raise ProtocolError(f"Workspace {ws_target} 下没有启用的母号", code="no_enabled_mothers", retryable=False)
        enabled_ws.sort(key=lambda i: _mother_health_rank(i, i))
        return [i["profile"] for i in enabled_ws]

    # Target a specific Mother profile, plus same-workspace enabled backups for failover
    if pref and pref != "auto":
        if pref not in mothers:
            raise ProtocolError(f"指定的母号 {pref} 不存在", code="mother_not_found", retryable=False)
        wid = infos[pref]["account_id"]
        same_ws = [
            i
            for i in infos.values()
            if i["profile"] != pref and wid and i["account_id"] == wid and i["enabled"]
        ]
        same_ws.sort(key=lambda i: _mother_health_rank(i, i))
        return [pref] + [i["profile"] for i in same_ws]

    # Auto mode: group by Workspace first so shared-workspace Mothers don't double-count seats
    ws_groups: dict[str, list[dict[str, Any]]] = {}
    for p in mothers:
        item = infos[p]
        if not item["enabled"]:
            continue
        gkey = item["account_id"] or f"unassigned:{p}"
        ws_groups.setdefault(gkey, []).append(item)

    if not ws_groups:
        raise ProtocolError("没有启用的母号可用", code="no_enabled_mothers", retryable=False)

    scored_ws: list[tuple[int, list[dict[str, Any]]]] = []
    all_synced_full = True
    for items in ws_groups.values():
        synced = [x for x in items if x["synced_at"]]
        rep = max(synced, key=lambda x: x["synced_at"]) if synced else items[0]
        used = int(rep["seats_used"]) + int(rep["pending_invites"])
        ent = int(rep["seats_entitled"])
        if ent <= 0 or used < ent:
            all_synced_full = False
        free = (ent - used) if ent > 0 else 10
        score = free * 100 - used
        ordered = sorted(items, key=lambda x: _mother_health_rank(x, x))
        scored_ws.append((score, ordered))

    if all_synced_full:
        raise ProtocolError("所有工作空间席位已满，请释放席位或添加新工作空间", code="no_free_seats", retryable=False)

    scored_ws.sort(key=lambda pair: (-pair[0], _mother_health_rank(pair[1][0], pair[1][0])))
    candidates: list[str] = []
    for _, ordered in scored_ws:
        for it in ordered:
            candidates.append(it["profile"])
    return candidates


def pick_mother_profile(settings: Settings, db: AccountDB, preferred: str = "auto") -> str:
    return pick_mother_candidates(settings, db, preferred=preferred)[0]


def accept_team_invite_as_child(
    *,
    workspace_id: str,
    access_token: str,
    proxy: str = "",
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Child account accepts a pending Team invite via POST /backend-api/accounts/{workspace_id}/invites/accept."""
    wid = str(workspace_id or "").strip()
    tok = str(access_token or "").strip()
    if not wid or not tok:
        raise ProtocolError("接受 Team 邀请缺少 workspace_id 或 child access_token", code="accept_missing_param")

    url = f"{CHATGPT_BASE}/accounts/{wid}/invites/accept"
    headers = {
        "accept": "application/json",
        "authorization": f"Bearer {tok}",
        "content-type": "application/json",
        "origin": "https://chatgpt.com",
        "referer": "https://chatgpt.com/",
    }
    with _cffi_session() as sess:
        try:
            kwargs: dict[str, Any] = {"headers": headers, "data": b"", "timeout": timeout}
            if proxy:
                kwargs["proxies"] = {"http": proxy, "https": proxy}
            resp = sess.post(url, **kwargs)
            status = int(resp.status_code or 0)
            text = str(resp.text or "")
            if 200 <= status < 300:
                try:
                    return resp.json() if text else {"ok": True}
                except Exception:
                    return {"ok": True, "raw": text[:200]}
            if status == 409 or "already" in text.lower():
                return {"ok": True, "already": True}
            retryable = status in {403, 408, 425, 429, 500, 502, 503, 504}
            raise ProtocolError(
                f"子号接受邀请失败 HTTP {status}: {text[:240]}",
                code=f"accept_http_{status}",
                status=status,
                retryable=retryable,
            )
        except ProtocolError:
            raise
        except Exception as exc:
            raise ProtocolError(f"子号接受邀请网络异常: {exc}", code="accept_network_error", retryable=True) from exc


def ensure_child_joined_as_owner(
    *,
    child: Mapping[str, Any],
    mother_profile: str,
    settings: Settings,
    router: ProxyHealthRouter | None = None,
    proxy: str = "",
    stage_cb: Callable[[str], None] | None = None,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Mother invites child -> Child accepts invite -> Mother promotes child to account-owner."""
    emit = log or (lambda _m: None)

    def _stage(s: str) -> None:
        if stage_cb:
            stage_cb(s)

    email = str(child.get("email") or "").strip().casefold()
    if not email:
        raise ProtocolError("缺少子号邮箱", code="missing_email", retryable=False)

    prof = _require_mother_profile(mother_profile, settings)
    client = Client(profile=prof, router=router)
    api = TeamAPI(client)
    workspace_id = str(client.account_id or prof.get("account_id") or "").strip()
    if not workspace_id:
        raise ProtocolError(f"母号 {mother_profile} 缺少 account_id (workspace_id)", code="mother_no_workspace")

    new_oauth = None
    try:
        _stage("检查席位")
        member = api.find_member(email)
        if member and str(member.get("role") or "") == "account-owner":
            emit(f"子号 {email} 已在母号 {mother_profile} 且已是 account-owner")
            return {
                "team_profile": mother_profile,
                "team_account_id": workspace_id,
                "team_user_id": str(member.get("user_id") or member.get("id") or ""),
                "team_role": "account-owner",
                "new_oauth": None,
            }

        if not member:
            inv = api.find_invite(email)
            # Ensure fresh child bearer access_token (prefer web_access_token so invite accept skips SMS)
            _stage("准备子号Token")
            child_access = str(child.get("web_access_token") or child.get("access_token") or "").strip()
            child_refresh = str(child.get("refresh_token") or "").strip()

            def _obtain_fresh_child_access() -> str:
                nonlocal new_oauth
                if child_refresh:
                    try:
                        ref = refresh_oauth_token(refresh_token=child_refresh, fallback_email=email, proxy=proxy, log=emit)
                        new_oauth = ref
                        return ref.access_token
                    except Exception as exc:
                        emit(f"refresh_token 续期失败，回退 Web 登录: {exc}")
                pwd = str(child.get("password") or "")
                totp = str(child.get("totp_secret") or "")
                if not pwd or not totp:
                    raise ProtocolError("子号缺少有效 access_token 且无账密2FA，无法接受邀请", code="child_no_token")
                tok = authflow.web_login(
                    {"email": email, "password": pwd, "totp": totp},
                    proxy=proxy,
                    log=emit,
                    attempts=1,
                )
                return str(tok.get("access_token") or "")

            if not child_access or _is_jwt_expired(child_access):
                child_access = _obtain_fresh_child_access()
            if not child_access:
                raise ProtocolError("子号登录未返回有效 access_token，尚未发送邀请", code="child_no_token")

            # Do not reserve a seat until the child is able to accept the invitation.
            if not inv:
                _stage("母号发邀请")
                emit(f"母号 {mother_profile} ({workspace_id[:8]}…) 发送邀请给 {email}")
                api.invite([email], role="standard-user")
            else:
                emit(f"母号 {mother_profile} 已有待接受邀请: {email}")

            _stage("子号接邀请")
            emit(f"子号正在接受母号 {mother_profile} 的 Team 邀请...")
            try:
                try:
                    accept_team_invite_as_child(workspace_id=workspace_id, access_token=child_access, proxy=proxy)
                except ProtocolError as exc:
                    if exc.status != 401:
                        raise
                    emit("子号 access_token 已过期 (401)，自动续期后重试接邀请...")
                    child_access = _obtain_fresh_child_access()
                    accept_team_invite_as_child(workspace_id=workspace_id, access_token=child_access, proxy=proxy)
            except Exception as exc:
                cleanup = "待接邀请撤回失败，请使用清理待接邀请重试"
                try:
                    try:
                        api.revoke_invite(email=email)
                    except ApiError as revoke_exc:
                        if revoke_exc.status != 404:
                            raise
                    cleanup = "已确认撤回待接邀请" if api.wait_invite_gone(email) else "撤回已提交，上游仍待确认"
                except Exception as cleanup_exc:
                    emit(f"{cleanup}: {cleanup_exc}")
                emit(f"子号接受邀请失败，{cleanup}: {email}")
                if "workspace_paid_seat_capacity_exhausted" in str(exc):
                    raise ProtocolError(
                        f"空间 [{workspace_id[:8]}] 付费席位已满；{cleanup}",
                        code="workspace_seat_full",
                        status=getattr(exc, "status", None),
                        retryable=False,
                    ) from exc
                raise

            for attempt in range(6):
                member = api.find_member(email)
                if member:
                    break
                time.sleep(min(1.5, 0.25 + attempt * 0.25))
            if not member:
                raise ProtocolError(
                    f"子号接受邀请后仍未出现在母号 {mother_profile} 成员列表",
                    code="member_not_appeared",
                    retryable=True,
                )

        uid = str(member.get("user_id") or member.get("id") or "").strip()
        if not uid:
            raise ProtocolError("成员缺少 user_id，无法升级 owner", code="missing_user_id", retryable=False)

        if str(member.get("role") or "") != "account-owner":
            _stage("升级为 Owner")
            emit(f"将成员 {email} (user_id={uid}) 升级为 account-owner...")
            api.set_role(uid, "account-owner")
            verify = api.find_member(email)
            role_now = str((verify or {}).get("role") or "")
            if role_now != "account-owner":
                raise ProtocolError(
                    f"升权回读校验失败，当前 role={role_now or 'unknown'}",
                    code="promote_verify_failed",
                    retryable=True,
                )
        emit(f"已完成入 Team + 全员 Owner: {email} -> {mother_profile} ({workspace_id[:8]}…)")
        return {
            "team_profile": mother_profile,
            "team_account_id": workspace_id,
            "team_user_id": uid,
            "team_role": "account-owner",
            "new_oauth": new_oauth,
        }
    except ApiError as exc:
        retryable = exc.status in {0, 403, 408, 425, 429, 500, 502, 503, 504}
        raise ProtocolError(
            f"Team 操作失败 HTTP {exc.status}: {str(exc)[:220]}",
            code=f"team_http_{exc.status}",
            status=exc.status,
            retryable=retryable,
        ) from exc
    finally:
        try:
            client.session.close()
        except Exception:
            pass


def _quota_window(window: Any) -> dict[str, Any] | None:
    if not isinstance(window, Mapping):
        return None
    try:
        used = int(window.get("used_percent"))
    except (TypeError, ValueError):
        return None
    if used < 0 or used > 100:
        return None
    try:
        reset_at = int(window.get("reset_at"))
    except (TypeError, ValueError):
        reset_at = None
    if reset_at is None:
        try:
            after = int(window.get("reset_after_seconds"))
            if after >= 0:
                reset_at = int(datetime.now(timezone.utc).timestamp()) + after
        except (TypeError, ValueError):
            reset_at = None
    return {
        "remaining_percent": 100 - used,
        "used_percent": used,
        "reset_at": reset_at,
    }


def query_codex_quota(
    *,
    access_token: str,
    chatgpt_account_id: str = "",
    proxy: str = "",
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Query Codex rate limits (5h primary / 7d secondary) via https://chatgpt.com/backend-api/wham/usage."""
    tok = str(access_token or "").strip()
    if not tok:
        raise ProtocolError("缺少 access_token，无法检测 Codex 额度", code="quota_no_token", retryable=False)

    headers = {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Referer": "https://chatgpt.com/",
        "OpenAI-Beta": "codex-1",
        "originator": "Codex Desktop",
    }
    acc = str(chatgpt_account_id or "").strip()
    if acc:
        headers["ChatGPT-Account-Id"] = acc

    with _cffi_session() as sess:
        try:
            kwargs: dict[str, Any] = {"headers": headers, "timeout": timeout}
            if proxy:
                kwargs["proxies"] = {"http": proxy, "https": proxy}
            resp = sess.get(USAGE_URL, **kwargs)
            status = int(resp.status_code or 0)
            if status != 200:
                from .sub2_bridge import explicit_token_revoked, safe_sub2_error
                revoked = status == 401 and explicit_token_revoked(resp.text or "")
                message = safe_sub2_error(resp.text or "", secrets=[tok])[:180]
                raise ProtocolError(
                    f"Codex 额度接口返回 HTTP {status}: {message}",
                    code="token_revoked" if revoked else f"quota_http_{status}",
                    status=status,
                    retryable=status in {403, 408, 425, 429, 500, 502, 503, 504},
                )
            payload = resp.json()
            if not isinstance(payload, Mapping):
                raise ProtocolError("Codex 额度接口返回格式无效", code="quota_invalid_json", retryable=True)
            rl = payload.get("rate_limit") if isinstance(payload.get("rate_limit"), Mapping) else {}
            return {
                "ok": True,
                "plan_type": str(payload.get("plan_type") or "").strip().lower(),
                "allowed": rl.get("allowed"),
                "limit_reached": rl.get("limit_reached"),
                "primary": _quota_window(rl.get("primary_window")),
                "secondary": _quota_window(rl.get("secondary_window")),
                "checked_at": utc_now(),
            }
        except ProtocolError:
            raise
        except Exception as exc:
            from .sub2_bridge import safe_sub2_error
            raise ProtocolError(f"查询 Codex 额度异常: {safe_sub2_error(exc, secrets=[tok])}",
                                code="quota_network_error", retryable=True) from None


def mother_promote_all(profile_name: str, settings: Settings, *, router: ProxyHealthRouter | None = None) -> dict[str, Any]:
    prof = _require_mother_profile(profile_name, settings)
    client = Client(profile=prof, router=router)
    api = TeamAPI(client)
    try:
        members = api.members()
        promoted = 0
        for m in members:
            uid = str(m.get("user_id") or m.get("id") or "").strip()
            if str(m.get("role") or "") != "account-owner" and uid:
                api.set_role(uid, "account-owner")
                promoted += 1
        return {"ok": True, "promoted": promoted, "total": len(members)}
    finally:
        try:
            client.session.close()
        except Exception:
            pass


def _matches_member(member: Mapping[str, Any], email: str, user_id: str) -> bool:
    return bool(
        (email and str(member.get("email") or "").strip().casefold() == email)
        or (user_id and str(member.get("user_id") or member.get("id") or "").strip() == user_id)
    )


def _remove_kicked_member_entries(settings: Settings, db: AccountDB, wid: str, email: str, user_id: str) -> None:
    """Retire an acknowledged removal in one workspace; keep the account and its other seats."""
    with team_config._CONFIG_LOCK:
        accounts = (team_config.load_all() or {}).get("accounts") or {}
        profiles = [name for name, prof in accounts.items()
                    if isinstance(prof, dict) and str(prof.get("account_id") or "").strip() == wid
                    and _matches_member(prof, email, user_id)]
        result = delete_mothers(profiles, settings, db)
        if result["skipped_protected"]:
            raise ProtocolError("成员已踢出，但入口已受保护，无法删除入口", code="protected_mother")
    if email:
        db.upsert_seat_credential(email, wid, seat_status="kicked")
    for snap in db.list_mother_snapshots():
        if snap["account_id"] != wid:
            continue
        members = [m for m in snap["members"] if not _matches_member(m, email, user_id)]
        removed = len(snap["members"]) - len(members)
        if removed:
            db.upsert_mother_snapshot({**snap, "members": members,
                                      "seats_used": max(len(members), int(snap["seats_used"]) - removed)})


def _refresh_after_member_kick(settings: Settings, db: AccountDB, wid: str, email: str, user_id: str,
                               router: ProxyHealthRouter | None) -> None:
    errors: list[str] = []
    try:
        profiles = pick_mother_candidates(settings, db, preferred=f"ws:{wid}")
    except Exception as exc:
        profiles = []
        errors.append(str(exc))
    deadline = time.monotonic() + 12.0
    while profiles:
        pending: list[str] = []
        for name in profiles:
            try:
                _sync_mother_snapshot(name, settings, db, router=router, _relogin_on_401=False,
                                      _removed_member=(email, user_id))
                return
            except ProtocolError as exc:
                if exc.code == "member_removal_pending":
                    pending.append(name)
                else:
                    errors.append(f"{name}: {exc}")
            except Exception as exc:
                errors.append(f"{name}: {exc}")
        if not pending:
            break
        if time.monotonic() >= deadline:
            errors.append("上游成员列表仍包含被移除成员，请稍后同步")
            break
        time.sleep(0.5)
        profiles = pending
    raise ProtocolError("成员已踢出，入口已删除，但使用剩余入口刷新失败: " + "；".join(errors),
                        code="member_refresh_failed", retryable=False)


def mother_kick_member(
    profile_name: str,
    target_user_or_email: str,
    settings: Settings,
    *,
    router: ProxyHealthRouter | None = None,
    db: AccountDB | None = None,
) -> dict[str, Any]:
    """Remove a member, retire its workspace entry and refresh through a remaining member."""
    prof = _require_mother_profile(profile_name, settings)
    with _workspace_operation_lock(settings, prof):
        return _mother_kick_member(profile_name, target_user_or_email, settings, router=router, db=db)


def _mother_kick_member(
    profile_name: str,
    target_user_or_email: str,
    settings: Settings,
    *,
    router: ProxyHealthRouter | None = None,
    db: AccountDB | None = None,
) -> dict[str, Any]:
    prof = _require_mother_profile(profile_name, settings)
    protected_emails, protected_uids = _mother_identities(settings, db=db)
    client = Client(profile=prof, router=router)
    api = TeamAPI(client)
    try:
        members = api.members()
        needle = str(target_user_or_email or "").strip()
        target = None
        for m in members:
            m_uid = str(m.get("user_id") or m.get("id") or "").strip()
            if (m_uid and m_uid == needle) or str(m.get("email") or "").strip().casefold() == needle.casefold():
                target = m
                break
        if not target:
            raise ProtocolError(f"未在母号 {profile_name} 找到成员: {needle}", code="member_not_found")
        t_email = str(target.get("email") or "").strip().casefold()
        t_uid = str(target.get("user_id") or target.get("id") or "").strip()
        if not t_uid:
            raise ProtocolError("成员缺少 user_id，无法踢出", code="missing_user_id", retryable=False)
        if (t_email and t_email in protected_emails) or (t_uid and t_uid in protected_uids):
            raise ProtocolError(f"禁止移除受保护母号账号: {t_email or t_uid}", code="protected_mother", retryable=False)
        wid = str(client.account_id or prof.get("account_id") or "").strip()
        if wid and t_email:
            cfg_accts = (team_config.load_all() or {}).get("accounts") or {}
            enabled_ws_emails = {
                str(pv.get("email") or "").strip().casefold()
                for pv in cfg_accts.values()
                if isinstance(pv, dict)
                and bool(pv.get("enabled", True))
                and str(pv.get("account_id") or "").strip() == wid
                and str(pv.get("email") or "").strip()
            }
            if t_email in enabled_ws_emails and len(enabled_ws_emails - {t_email}) == 0:
                raise ProtocolError(
                    f"禁止移除空间 [{wid[:8]}] 最后一个可用 Owner 入口 ({t_email})，请先拉入其他健康号接管",
                    code="last_owner_protected",
                    retryable=False,
                )
        result = api.remove_member(t_uid)
        if not isinstance(result, dict) or result.get("success") is not True:
            raise ProtocolError("上游未确认踢出成功，已保留成员及入口", code="member_removal_rejected")
        if db is not None:
            _remove_kicked_member_entries(settings, db, wid, t_email, t_uid)
            _refresh_after_member_kick(settings, db, wid, t_email, t_uid, router)
        return {"ok": True, "removed_email": t_email, "removed_user_id": t_uid, "workspace_id": wid}
    finally:
        try:
            client.session.close()
        except Exception:
            pass


def mother_invite_member(
    profile_name: str,
    target_email: str,
    settings: Settings,
    db: AccountDB,
    *,
    router: ProxyHealthRouter | None = None,
    auto_accept: bool = True,
) -> dict[str, Any]:
    """Invite an email into Mother's workspace; if in pool & auto_accept, auto-accept and promote to account-owner."""
    em = str(target_email or "").strip().casefold()
    if not em or "@" not in em:
        raise ProtocolError("请输入有效的目标邮箱", code="invalid_email", retryable=False)

    prof = _require_mother_profile(profile_name, settings)
    acc = db.get_account_by_email(em, include_secrets=True, include_logs=False)
    can_auto_accept = bool(
        auto_accept
        and acc
        and (acc.get("web_access_token") or acc.get("access_token") or (acc.get("password") and acc.get("totp_secret")))
    )
    if can_auto_accept and acc is not None:
        pool = prof.get("proxy_pool") or settings.proxy_pool()
        px = (router.pick(pool) if (router and pool) else (pool[0] if pool else ""))
        res = ensure_child_joined_as_owner(
            child=acc,
            mother_profile=profile_name,
            settings=settings,
            router=router,
            proxy=px,
        )
        wid = str(res.get("team_account_id") or prof.get("account_id") or "").strip()
        uid = str(res.get("team_user_id") or "").strip()
        role = str(res.get("team_role") or "account-owner").strip()
        if wid:
            db.upsert_seat_credential(
                em,
                wid,
                account_id=str(acc["id"]),
                invited_by=profile_name,
                team_user_id=uid,
                team_role=role,
                plan_type="team",
                seat_status="active",
                last_error="",
            )
            upd: dict[str, Any] = {"joined_ok": 1, "owner_ok": 1 if role == "account-owner" else int(acc.get("owner_ok") or 0)}
            if not str(acc.get("team_account_id") or "").strip():
                upd["team_account_id"] = wid
                upd["team_profile"] = profile_name
                upd["team_role"] = role
                upd["team_status"] = "owner" if role == "account-owner" else "member"
            db.update_fields(str(acc["id"]), **upd)
            register_workspace_pool_owners({"account_id": wid, "members": [{"email": em, "role": role}]}, settings, db)
        return {"ok": True, "mode": "joined_owner", "email": em, "workspace_id": wid, "team_role": role}

    client = Client(profile=prof, router=router)
    api = TeamAPI(client)
    try:
        member = api.find_member(em)
        if member:
            return {"ok": True, "mode": "already_member", "email": em, "workspace_id": str(client.account_id or prof.get("account_id") or "")}
        inv = api.find_invite(em)
        if not inv:
            api.invite([em], role="standard-user")
        return {
            "ok": True,
            "mode": "invited" if not inv else "already_invited",
            "email": em,
            "workspace_id": str(client.account_id or prof.get("account_id") or ""),
        }
    except ApiError as exc:
        raise ProtocolError(f"发送邀请失败 HTTP {exc.status}: {str(exc)[:220]}", code=f"invite_http_{exc.status}", status=exc.status) from exc
    finally:
        try:
            client.session.close()
        except Exception:
            pass


def mother_clear_pending_invites(
    profile_name: str,
    settings: Settings,
    *,
    router: ProxyHealthRouter | None = None,
    db: AccountDB | None = None,
    emails: list[str] | None = None,
) -> dict[str, Any]:
    """Revoke pending Team invites on Mother's workspace to reclaim blocked seats."""
    prof = _require_mother_profile(profile_name, settings)
    with _workspace_operation_lock(settings, prof):
        return _clear_pending_invites(profile_name, settings, router=router, db=db, emails=emails)


def _clear_pending_invites(
    profile_name: str,
    settings: Settings,
    *,
    router: ProxyHealthRouter | None = None,
    db: AccountDB | None = None,
    emails: list[str] | None = None,
) -> dict[str, Any]:
    prof = _require_mother_profile(profile_name, settings)
    client = Client(profile=prof, router=router)
    client.timeout = min(client.timeout, 12.0)
    client.retries = min(client.retries, 1)
    api = TeamAPI(client)
    wid = str(client.account_id or prof.get("account_id") or "").strip()
    filter_set = {str(e).strip().casefold() for e in (emails or []) if str(e).strip()}
    submitted: list[tuple[str, str]] = []
    revoked: list[str] = []
    errors: list[str] = []
    try:
        invites = _pending_invites(api.invites())
        for inv in invites:
            em = str(inv.get("email") or "").strip().casefold()
            inv_id = str(inv.get("id") or "").strip()
            if not em and not inv_id:
                continue
            if filter_set and em not in filter_set:
                continue
            try:
                result = api.revoke_invite(email=em, invite_id=inv_id)
                if isinstance(result, dict) and result.get("success") is False:
                    errors.append(f"{em or inv_id}: 上游未接受撤销请求")
                    continue
                submitted.append((em, inv_id))
            except ApiError as exc:
                if exc.status == 404:
                    # Another operation may have removed it. Verify instead of calling the unsupported ID route.
                    submitted.append((em, inv_id))
                else:
                    errors.append(f"{em or inv_id}: {exc}")
            except Exception as exc:
                errors.append(f"{em or inv_id}: {exc}")

        remaining = invites
        if submitted:
            deadline = time.monotonic() + 12.0
            waiting = list(submitted)
            while True:
                try:
                    remaining = _pending_invites(api.invites())
                except Exception as exc:
                    errors.append(f"撤销结果查询失败，已保留最后确认状态: {exc}")
                    break
                def still_pending(item):
                    em, inv_id = item
                    return any((em and inv.get("email") == em) or (inv_id and inv.get("id") == inv_id) for inv in remaining)
                waiting = [item for item in submitted if still_pending(item)]
                if not waiting or time.monotonic() >= deadline:
                    break
                time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
            revoked = [em or inv_id for em, inv_id in submitted if (em, inv_id) not in waiting]
            errors.extend(f"{em or inv_id}: 上游仍显示待接受邀请，撤销尚未确认，请稍后同步" for em, inv_id in waiting)

        if db is not None:
            # Update every entry for this workspace, including when it was already empty upstream.
            snapshots = [s for s in db.list_mother_snapshots() if s["account_id"] == wid]
            if not snapshots:
                sync_mother_snapshot(profile_name, settings, db, router=router, _relogin_on_401=False)
            for snap in snapshots:
                db.upsert_mother_snapshot({**snap, "invites": remaining, "pending_invites": len(remaining)})
        return {
            "ok": len(errors) == 0,
            "profile": profile_name,
            "workspace_id": wid,
            "revoked": len(revoked),
            "revoked_emails": revoked,
            "total": len(invites),
            "pending_invites": len(remaining),
            "errors": errors[:20],
        }
    except ApiError as exc:
        raise ProtocolError(
            f"清理待接邀请失败 HTTP {exc.status}: {str(exc)[:220]}",
            code=f"clear_invites_http_{exc.status}",
            status=exc.status,
        ) from exc
    finally:
        try:
            client.session.close()
        except Exception:
            pass
