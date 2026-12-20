"""Sub2API upload, OAuth credential overwrite, test & Codex/Sub2API export format builders."""
from __future__ import annotations

import json
import math
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Sequence
from urllib.parse import parse_qs, urlparse

from curl_cffi import requests as cffi_requests

from teamctl.vendor.oauth_protocol import CODEX_CLIENT_ID, CodexOAuthResult, ProtocolError, extract_callback_params


@dataclass
class Sub2ApiConfig:
    api_base: str = ""
    api_key: str = ""
    auth_header: str = "x-api-key"
    auth_prefix: str = ""
    auth_url_path: str = "/api/v1/admin/openai/generate-auth-url"
    callback_path: str = "/api/v1/admin/openai/create-from-oauth"
    payload_mode: str = "create_from_oauth"
    concurrency: int = 3
    priority: int = 50
    proxy_key: str = ""
    group_ids: tuple[int, ...] = ()
    timeout: float = 20.0
    retries: int = 4
    retry_delay: float = 3.0


def parse_group_ids(raw: Any) -> list[int]:
    if raw is None:
        return []
    tokens = list(raw) if isinstance(raw, (list, tuple)) else str(raw).replace("，", ",").split(",")
    out: list[int] = []
    for tok in tokens:
        s = str(tok or "").strip()
        if not s:
            continue
        try:
            gid = int(s)
        except ValueError:
            continue
        if gid > 0 and gid not in out:
            out.append(gid)
    return out


def _first_non_empty(*vals: Any) -> str:
    for v in vals:
        s = str(v or "").strip()
        if s:
            return s
    return ""


def _extract_state_from_auth_url(auth_url: str) -> str:
    try:
        qs = parse_qs(urlparse(str(auth_url or "")).query)
        return str((qs.get("state") or [""])[0] or "").strip()
    except Exception:
        return ""


def _extract_redirect_uri_from_auth_url(auth_url: str) -> str:
    try:
        qs = parse_qs(urlparse(str(auth_url or "")).query)
        return str((qs.get("redirect_uri") or [""])[0] or "").strip()
    except Exception:
        return ""


def build_apply_oauth_payload(res: CodexOAuthResult) -> dict[str, Any]:
    creds: dict[str, Any] = {
        "access_token": res.access_token,
        "client_id": CODEX_CLIENT_ID,
    }
    if res.expires_at:
        creds["expires_at"] = res.expires_at
    if res.refresh_token:
        creds["refresh_token"] = res.refresh_token
    if res.id_token:
        creds["id_token"] = res.id_token
    if res.email:
        creds["email"] = res.email
    if res.account_id:
        creds["chatgpt_account_id"] = res.account_id
    if res.plan_type:
        creds["plan_type"] = res.plan_type
    return {"type": "oauth", "credentials": creds}


def safe_sub2_error(error: Any, *, secrets: Sequence[str] = ()) -> str:
    text = str(error)
    for secret in sorted({str(s) for s in secrets if s}, key=len, reverse=True):
        text = text.replace(secret, "[已隐藏]").replace(json.dumps(secret)[1:-1], "[已隐藏]")
    return text[:500]


def explicit_token_revoked(error: Any) -> bool:
    """Recognize the exact upstream error code, never infer revocation from a 401."""
    if isinstance(error, str):
        text = error.strip()
        if text == "token_revoked":
            return True
        if text.startswith("API returned 401: "):
            text = text[len("API returned 401: "):].strip()
        def unique_fields(pairs):
            obj = {}
            for key, value in pairs:
                if key in obj:
                    raise ValueError("Duplicate error field")
                obj[key] = value
            return obj
        try:
            error = json.loads(text, object_pairs_hook=unique_fields)
        except (TypeError, ValueError):
            return False
    if not isinstance(error, dict):
        return False
    detail = error.get("error") if isinstance(error.get("error"), dict) else error
    return detail.get("code") == "token_revoked"


def _sub2_future_timestamp(value: Any, now: float) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.timestamp() > now
    except (ValueError, OverflowError, OSError):
        return False


def classify_sub2_account(raw: dict[str, Any], *, now: datetime | float | None = None,
                          extra_secrets: Sequence[str] = ()) -> dict[str, Any]:
    """Classify documented account fields without treating ambiguous errors as auth failures."""
    creds = raw.get("credentials") if isinstance(raw.get("credentials"), dict) else {}
    secrets = [*extra_secrets, *(creds.get(key) for key in ("access_token", "refresh_token", "id_token"))]
    error = " | ".join(
        str(raw.get(key) or "").strip() for key in ("error_message", "temp_unschedulable_reason")
        if raw.get(key)
    )
    low = error.lower()
    if isinstance(now, datetime):
        now = (now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)).timestamp()
    current = time.time() if now is None else float(now)
    if any(marker in low for marker in (
        "account_deactivated", "account_deleted", "account_banned", "account_suspended", "banned",
    )):
        health = "deactivated"
    elif (re.search(r"\b429\b", low) or any(marker in low for marker in (
        "rate limit", "rate_limit", "usage limit", "usage_limit", "too many requests", "overload",
    )) or any(_sub2_future_timestamp(raw.get(key), current) for key in ("rate_limit_reset_at", "overload_until"))):
        health = "rate_limited"
    elif re.search(r"\b401\b", low) or any(marker in low for marker in (
        "unauthorized", "unauthenticated", "invalid_grant", "token_expired", "token expired",
        "invalid_token", "token_revoked", "token revoked", "token has been revoked", "authentication failed",
    )):
        health = "needs_relogin"
    elif error or raw.get("status", "active") != "active":
        health = "error"
    else:
        health = "healthy"
    result = {
        "remote_id": str(raw.get("id") or "").strip(),
        "email": str(creds.get("email") or "").strip(),
        "workspace_id": str(creds.get("chatgpt_account_id") or creds.get("account_id") or "").strip(),
        "health": health,
        "error": safe_sub2_error(error, secrets=secrets),
        "schedulable": bool(raw.get("schedulable", True)),
    }
    if health == "needs_relogin" and any(explicit_token_revoked(raw.get(key)) for key in
                                        ("error_message", "temp_unschedulable_reason")):
        result["auth_error_code"] = "token_revoked"
    return result


class Sub2ApiClient:
    """Client for Sub2API OpenAI OAuth creation, in-place credential overwrite, groups, & testing."""

    _rate_lock = threading.Lock()
    _creation_lock = threading.Lock()
    _next_request: dict[str, float] = {}
    _request_interval = 1.0

    def __init__(self, cfg: Sub2ApiConfig, *, http_client: Any = None):
        self.cfg = cfg
        self._http = http_client
        self._local = threading.local()
        self.cancel_event: threading.Event | None = None
        self.on_rate_limit: Callable[[float, int], None] | None = None

    def _wait_request_slot(self, base: str) -> bool:
        # All clients in this process share the same server request budget.
        waited = 0.0
        while True:
            if self.cancel_event is not None and self.cancel_event.is_set():
                raise ProtocolError("Sub2API 推送已停止", code="sub2_cancelled", retryable=False)
            with self._rate_lock:
                now = time.monotonic()
                delay = self._next_request.get(base, 0) - now
                if delay <= 0:
                    self._next_request[base] = now + self._request_interval
                    return waited > self._request_interval
            if self.cancel_event is not None:
                waited += min(delay, 1.0)
                self.cancel_event.wait(min(delay, 1.0))
            else:
                waited += delay
                time.sleep(delay)

    @staticmethod
    def _retry_after(resp: Any, attempt: int) -> float:
        value = str((getattr(resp, "headers", None) or {}).get("Retry-After", "")).strip()
        try:
            delay = float(value)
        except ValueError:
            try:
                delay = parsedate_to_datetime(value).timestamp() - time.time()
            except (TypeError, ValueError, OverflowError):
                # No server hint: wait a full minute, then increase the cooldown.
                delay = 60.0 * (2 ** min(attempt, 2))
        return max(1.0, delay) if math.isfinite(delay) else 60.0

    def _pooled_session(self):
        sess = getattr(self._local, "sess", None)
        if sess is None:
            sess = cffi_requests.Session()
            self._local.sess = sess
        return sess

    def _base(self) -> str:
        raw = str(self.cfg.api_base or "").strip().rstrip("/")
        if not raw:
            raise ProtocolError("尚未配置 Sub2API 服务地址 (SUB2API_API_BASE)", code="sub2_unconfigured", retryable=False)
        parsed = urlparse(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ProtocolError(f"Sub2API 服务地址格式无效: {raw}", code="sub2_invalid_url", retryable=False)
        return raw

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "gpt-team-manager/2.0",
        }
        key = str(self.cfg.api_key or "").strip()
        auth_header = str(self.cfg.auth_header or "x-api-key").strip() or "x-api-key"
        prefix = str(self.cfg.auth_prefix or "").strip()
        if key:
            headers[auth_header] = f"{prefix} {key}".strip() if prefix else key
        return headers

    def _request_raw(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        accept: str = "application/json",
        timeout_override: float | None = None,
        extra_secrets: Sequence[str] = (),
        before_request: Callable[[], bool] | None = None,
    ) -> tuple[int, str, dict[str, Any]]:
        base = self._base()
        norm_path = "/" + str(path or "").lstrip("/")
        url = f"{base}{norm_path}"
        headers = self._headers()
        if accept:
            headers["Accept"] = accept
        sess = self._http or self._pooled_session()
        secrets = [self.cfg.api_key, *extra_secrets]
        def collect(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if key in {"access_token", "refresh_token", "id_token", "code", "session_id", "state"} and isinstance(item, str):
                        secrets.append(item)
                    else:
                        collect(item)
            elif isinstance(value, list):
                for item in value:
                    collect(item)
        collect(body)
        attempts = max(1, int(self.cfg.retries or 4))
        for attempt in range(attempts):
            self._wait_request_slot(base)
            if before_request is not None and not before_request():
                raise ProtocolError("账号状态或配置已变化，已跳过补推", code="sub2_push_cancelled", retryable=False)
            try:
                resp = sess.request(
                    method.upper(), url, headers=headers,
                    data=None if body is None else json.dumps(body, ensure_ascii=False),
                    timeout=float(self.cfg.timeout or 20.0) if timeout_override is None else float(timeout_override),
                )
            except Exception as exc:
                # A timed-out create may have succeeded. Do not replay it here.
                raise ProtocolError(
                    f"Sub2API 请求异常 {method.upper()} {norm_path}: {type(exc).__name__}: {safe_sub2_error(exc, secrets=secrets)}",
                    code="sub2_network_error", retryable=True,
                ) from exc
            if int(getattr(resp, "status_code", 0) or 0) != 429:
                break
            delay = self._retry_after(resp, attempt)
            with self._rate_lock:
                self._next_request[base] = max(self._next_request.get(base, 0), time.monotonic() + delay)
            if attempt + 1 < attempts and self.on_rate_limit:
                self.on_rate_limit(delay, attempt + 1)

        status = int(getattr(resp, "status_code", 0) or 0)
        raw_text = str(getattr(resp, "text", "") or "")
        try:
            payload = resp.json()
        except Exception:
            payload = {}
        if status < 200 or status >= 300:
            msg = ""
            if isinstance(payload, dict):
                msg = _first_non_empty(
                    payload.get("error"),
                    payload.get("message"),
                    payload.get("detail"),
                    payload.get("reason"),
                )
            text_snip = safe_sub2_error(msg or raw_text, secrets=secrets)
            retryable = status in {408, 409, 425, 429, 500, 502, 503, 504}
            error_code = f"sub2_http_{status}"
            if status == 404 and isinstance(payload, dict):
                if payload.get("reason") == "ACCOUNT_NOT_FOUND":
                    error_code = "sub2_account_not_found"
                elif (payload.get("code") == 404 and payload.get("message") == "Account not found"
                      and not payload.get("reason")):
                    # ApplyOAuthCredentials maps every lookup failure to this response.
                    # Confirm deletion through the detail endpoint before recreating.
                    error_code = "sub2_account_lookup_failed"
            raise ProtocolError(
                f"Sub2API {method.upper()} {norm_path} 失败 HTTP {status}: {text_snip}",
                code=error_code,
                status=status,
                retryable=retryable,
            )
        return status, raw_text, payload if isinstance(payload, dict) else {}

    def _request_json(self, method: str, path: str, body: dict[str, Any] | None = None, *,
                      before_request: Callable[[], bool] | None = None) -> dict[str, Any]:
        _, _, payload = self._request_raw(method, path, body, before_request=before_request)
        return payload

    def probe_pool_access(self) -> dict[str, Any]:
        payload = self._request_json("GET", "/api/v1/admin/accounts?platform=openai&type=oauth&page=1&page_size=5")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        total = int(data.get("total") or 0) if isinstance(data, dict) else 0
        return {"ok": True, "pool_total": total}

    def list_groups(self) -> list[dict[str, Any]]:
        payload = self._request_json("GET", "/api/v1/admin/groups?page=1&page_size=100")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        raw_items = data.get("items") if isinstance(data, dict) else None
        if raw_items is None and isinstance(data, list):
            raw_items = data
        return [dict(item) for item in (raw_items or []) if isinstance(item, dict)]

    def list_accounts(self, *, page_size: int = 200) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1
        expected_pages, expected_total = None, None
        while True:
            payload = self._request_json("GET", f"/api/v1/admin/accounts?page={page}&page_size={int(page_size)}")
            data = payload.get("data", payload)
            raw_items = data.get("items") if isinstance(data, dict) else None
            if (not isinstance(raw_items, list) or any(not isinstance(x, dict) for x in raw_items)
                    or ("code" in payload and (type(payload["code"]) is not int or payload["code"] != 0))
                    or type(data.get("pages")) is not int or data["pages"] < page
                    or type(data.get("page")) is not int or data["page"] != page
                    or type(data.get("page_size")) is not int or data["page_size"] != page_size
                    or ("total" in data and (type(data["total"]) is not int or data["total"] < 0))):
                raise ProtocolError("Sub2API 账号列表响应无效，未执行创建", code="sub2_invalid_accounts", retryable=False)
            pages, total = data["pages"], data.get("total")
            if page == 1:
                expected_pages, expected_total = pages, total
            if (pages != expected_pages or total != expected_total
                    or (total is not None and pages != max(1, (total + page_size - 1) // page_size))):
                raise ProtocolError("Sub2API 分页总数已变化，请重新同步", code="sub2_invalid_accounts", retryable=False)
            items.extend(raw_items)
            if page >= pages:
                if total is not None and len(items) != total:
                    raise ProtocolError("Sub2API 分页数据不完整，请重新同步", code="sub2_invalid_accounts", retryable=False)
                return items
            page += 1

    def find_existing_account_id(self, *, email: str = "", account_id: str = "") -> str:
        em = str(email or "").strip().casefold()
        wid = str(account_id or "").strip().casefold()
        if not em or not wid:
            return ""
        for it in self.list_accounts(page_size=200):
            if str(it.get("platform") or "").strip().lower() != "openai":
                continue
            if it.get("type") != "oauth":
                continue
            creds = it.get("credentials") if isinstance(it.get("credentials"), dict) else {}
            it_wid = str(creds.get("chatgpt_account_id") or creds.get("account_id") or "").strip().casefold()
            it_em = str(creds.get("email") or "").strip().casefold()
            if it_wid == wid and it_em == em:
                return str(it.get("id") or "").strip()
        return ""

    def get_account(self, remote_id: str | int) -> dict[str, Any]:
        aid = str(remote_id or "").strip()
        if not aid:
            raise ProtocolError("缺少 Sub2API 账号 ID", code="sub2_account_id_missing", retryable=False)
        payload = self._request_json("GET", f"/api/v1/admin/accounts/{aid}")
        data = payload.get("data", payload)
        if (not isinstance(data, dict) or type(data.get("id")) not in (str, int)
                or str(data["id"]) != aid or not isinstance(data.get("credentials"), dict)
                or data.get("platform") != "openai" or data.get("type") != "oauth"
                or ("code" in payload and (type(payload["code"]) is not int or payload["code"] != 0))):
            raise ProtocolError("Sub2API 账号详情响应无效", code="sub2_invalid_account", retryable=False)
        return data

    def push_oauth_result(
        self, oauth_res: CodexOAuthResult, *, existing_account_id: str = "", name: str = "", extra_notes: str = "",
    ) -> dict[str, Any]:
        """Recover an explicitly missing remote account; keep all other failures visible."""
        aid = str(existing_account_id or "").strip()
        if aid:
            try:
                self.apply_oauth_credentials(aid, oauth_res)
                return {"id": aid, "updated": True, "message": f"已原地更新 Sub2API #{aid} OAuth 凭证"}
            except ProtocolError as exc:
                if exc.code == "sub2_account_lookup_failed":
                    try:
                        self._request_json("GET", f"/api/v1/admin/accounts/{aid}")
                    except ProtocolError as detail_error:
                        if detail_error.code != "sub2_account_not_found":
                            raise
                    else:
                        # The account exists; the update failed for another reason.
                        raise exc
                elif exc.code != "sub2_account_not_found":
                    raise
        if not str(oauth_res.email or "").strip() or not str(oauth_res.account_id or "").strip():
            raise ProtocolError("缺少邮箱或空间 ID，无法确认远端账号，未执行创建",
                                code="sub2_identity_missing", retryable=False)
        # Account, matrix and automatic jobs use separate clients in the same process.
        # Keep lookup and creation together so simultaneous pushes cannot both create.
        with self._creation_lock:
            linked_id = self.find_existing_account_id(email=oauth_res.email, account_id=oauth_res.account_id)
            if linked_id:
                self.apply_oauth_credentials(linked_id, oauth_res)
                result = {"id": linked_id, "updated": True,
                          "message": f"已关联并更新 Sub2API #{linked_id}"}
                if aid:
                    result["replaced_id"] = aid
                    result["message"] = f"旧 Sub2API #{aid} 已不存在，已重新关联 #{linked_id}"
                return result
            result = self.create_account_from_oauth_result(oauth_res, name=name, extra_notes=extra_notes)
            if aid:
                result["replaced_id"] = aid
                result["message"] = f"旧 Sub2API #{aid} 已不存在，已重新入池 #{result['id']}"
            return result

    def update_account_groups(self, sub2_account_id: str | int, group_ids: Sequence[int]) -> dict[str, Any]:
        aid = str(sub2_account_id or "").strip()
        gids = [int(g) for g in group_ids if int(g) > 0]
        if not aid or not gids:
            return {}
        return self._request_json("PUT", f"/api/v1/admin/accounts/{aid}", {"group_ids": gids})

    def push_missing_oauth_result(self, oauth_res: CodexOAuthResult, *, name: str = "",
                                 before_create: Callable[[], bool]) -> dict[str, Any]:
        """Explicit manual creation only; an existing email must never be overwritten."""
        email = str(oauth_res.email or "").strip().casefold()
        if not email or not oauth_res.account_id or not oauth_res.access_token or not oauth_res.refresh_token:
            raise ProtocolError("缺少邮箱、空间或完整 OAuth 凭证", code="sub2_identity_missing", retryable=False)
        with self._creation_lock:
            for row in self.list_accounts():
                if row.get("platform") != "openai" or row.get("type") != "oauth":
                    continue
                creds = row.get("credentials")
                remote_email = creds.get("email") if isinstance(creds, dict) else None
                if not isinstance(remote_email, str) or not remote_email.strip():
                    raise ProtocolError("远端账号缺少邮箱，无法确认缺失，未执行创建",
                                        code="sub2_identity_missing", retryable=False)
                if remote_email.strip().casefold() == email:
                    raise ProtocolError("远端已存在此邮箱，已跳过补推", code="sub2_account_exists", retryable=False)
            if not before_create():
                raise ProtocolError("账号状态或配置已变化，已跳过补推", code="sub2_push_cancelled", retryable=False)
            return self.create_account_from_oauth_result(oauth_res, name=name, update_existing_on_conflict=False,
                                                        before_create=before_create)

    def apply_oauth_credentials(
        self, sub2_account_id: str | int, oauth_res: CodexOAuthResult, *, sync_groups: bool = True,
    ) -> dict[str, Any]:
        aid = str(sub2_account_id or "").strip()
        if not aid:
            raise ProtocolError("缺少 Sub2API 账号 ID", code="sub2_account_id_missing", retryable=False)
        res = self._request_json(
            "POST",
            f"/api/v1/admin/accounts/{aid}/apply-oauth-credentials",
            build_apply_oauth_payload(oauth_res),
        )
        if sync_groups and self.cfg.group_ids:
            try:
                self.update_account_groups(aid, self.cfg.group_ids)
            except Exception:
                pass
        return res

    def set_schedulable(
        self, sub2_account_id: str | int, schedulable: bool = True, *,
        before_request: Callable[[], bool] | None = None,
        before_send: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        aid = str(sub2_account_id) if type(sub2_account_id) in (str, int) else ""
        if not re.fullmatch(r"[1-9][0-9]*", aid):
            raise ProtocolError("Sub2API 账号 ID 必须为无前导零的正整数",
                                code="sub2_invalid_account_id", retryable=False)
        if type(schedulable) is not bool:
            raise ProtocolError("Sub2API 调度状态必须为布尔值", code="sub2_invalid_schedulable", retryable=False)
        def guarded():
            if before_request is not None:
                for _ in range(max(1, int(self.cfg.retries or 4))):
                    if not before_request():
                        return False
                    # Remote reads consume request slots. A prolonged final wait
                    # invalidates those reads and requires another full guard.
                    extended = self._wait_request_slot(self._base())
                    if before_send is not None and not before_send():
                        return False
                    if not extended:
                        return True
                raise ProtocolError("调度请求持续等待限流，需重新核验远端身份，未启用调度",
                                    code="sub2_schedule_unverified", retryable=True)
            return before_send is None or before_send()
        payload = self._request_json(
            "POST", f"/api/v1/admin/accounts/{aid}/schedulable", {"schedulable": schedulable},
            before_request=guarded,
        )
        data = payload.get("data", payload)
        if (type(payload.get("code")) is not int or payload["code"] != 0
                or not isinstance(data, dict) or type(data.get("id")) not in (str, int)
                or str(data["id"]) != aid or data.get("schedulable") is not schedulable):
            raise ProtocolError("Sub2API 调度响应未确认原账号及目标状态",
                                code="sub2_invalid_schedulable", retryable=False)
        return payload

    def test_account(self, remote_id: str | int, *, extra_secrets: Sequence[str] = ()) -> dict[str, Any]:
        aid = str(remote_id or "").strip()
        if not aid:
            raise ProtocolError("缺少 Sub2API 账号 ID", code="sub2_account_id_missing", retryable=False)
        _, raw_text, _ = self._request_raw(
            "POST", f"/api/v1/admin/accounts/{aid}/test", {"model_id": "gpt-6-sol"},
            accept="text/event-stream, application/json",
            timeout_override=max(60.0, float(self.cfg.timeout or 20.0)),
            extra_secrets=extra_secrets,
        )
        completed = False
        malformed = False
        failures: list[str] = []
        revoked = False
        data_lines: list[str] = []

        def event_object(pairs):
            event = {}
            for key, value in pairs:
                if key in event:
                    raise ValueError("Duplicate event field")
                event[key] = value
            return event

        def invalid_constant(value):
            raise ValueError("Invalid JSON constant")

        for line in raw_text.splitlines():
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
            elif not line and data_lines:
                chunk = "\n".join(data_lines)
                data_lines = []
                try:
                    event = json.loads(chunk, object_pairs_hook=event_object, parse_constant=invalid_constant)
                except (TypeError, ValueError):
                    malformed = True
                    continue
                if not isinstance(event, dict) or not isinstance(event.get("type"), str) or not event["type"]:
                    malformed = True
                    continue
                if event.get("type") == "error" or (
                    event.get("type") == "test_complete" and event.get("success") is False
                ):
                    failures.append(str(event.get("error") or event.get("message") or "Sub2API 验活失败"))
                    revoked = revoked or explicit_token_revoked(event.get("error")) or explicit_token_revoked(event.get("message"))
                elif event.get("type") == "test_complete":
                    if event.get("success") is True:
                        completed = True
                    else:
                        malformed = True
        if failures:
            failure = " | ".join(failures)
            message = safe_sub2_error(failure, secrets=[self.cfg.api_key, *extra_secrets])
            health = classify_sub2_account({"status": "error", "error_message": failure})["health"]
            result = {"ok": False, "health": health, "message": message}
            if revoked and health == "needs_relogin":
                result["auth_error_code"] = "token_revoked"
            return result
        if completed and not malformed and not data_lines:
            return {"ok": True, "health": "healthy", "message": "Sub2API 验活通过"}
        return {"ok": None, "health": "pending_verification", "message": "Sub2API 未返回明确的验活完成结果"}

    def create_account_from_oauth_result(
        self,
        oauth_res: CodexOAuthResult,
        *,
        name: str = "",
        extra_notes: str = "",
        update_existing_on_conflict: bool = True,
        before_create: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Try direct admin account creation first (if supported) or fall back cleanly."""
        creds: dict[str, Any] = {
            "client_id": CODEX_CLIENT_ID,
            "access_token": oauth_res.access_token,
            "refresh_token": oauth_res.refresh_token,
        }
        if oauth_res.id_token:
            creds["id_token"] = oauth_res.id_token
        if oauth_res.account_id:
            creds["chatgpt_account_id"] = oauth_res.account_id
            creds["account_id"] = oauth_res.account_id
        if oauth_res.expires_at:
            creds["expires_at"] = oauth_res.expires_at
        if oauth_res.plan_type:
            creds["plan_type"] = oauth_res.plan_type
        if oauth_res.email:
            creds["email"] = oauth_res.email

        body: dict[str, Any] = {
            "name": name or oauth_res.email or "codex-team",
            "platform": "openai",
            "type": "oauth",
            "credentials": creds,
            "concurrency": max(1, int(self.cfg.concurrency or 3)),
            "priority": max(0, int(self.cfg.priority if self.cfg.priority is not None else 50)),
        }
        if extra_notes:
            body["notes"] = extra_notes
        if self.cfg.group_ids:
            body["group_ids"] = [int(g) for g in self.cfg.group_ids if int(g) > 0]
        if str(self.cfg.proxy_key or "").strip():
            body["proxy_key"] = str(self.cfg.proxy_key).strip()
        try:
            payload = self._request_json("POST", "/api/v1/admin/accounts", body, before_request=before_create)
            if "code" in payload and (type(payload["code"]) is not int or payload["code"] != 0):
                raise ProtocolError("Sub2API 创建响应未确认成功，请同步核对", code="sub2_invalid_account", retryable=False)
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            sub2_id = _first_non_empty(data.get("id"), data.get("account_id"), payload.get("id"))
            if not sub2_id:
                raise ProtocolError("Sub2API 创建响应缺少账号 ID", code="sub2_account_id_missing", retryable=False)
            return {"id": sub2_id, "message": f"已入池 Sub2API #{sub2_id}", "raw": payload}
        except ProtocolError as exc:
            if exc.status == 409:
                if not update_existing_on_conflict:
                    raise ProtocolError("远端账号已存在，未覆盖其凭证", code="sub2_account_exists", retryable=False) from exc
                existing_id = self.find_existing_account_id(email=oauth_res.email, account_id=oauth_res.account_id)
                if existing_id:
                    self.apply_oauth_credentials(existing_id, oauth_res)
                    return {"id": existing_id, "updated": True, "message": f"已自动关联并更新 Sub2API #{existing_id}"}
            raise

    def generate_auth_url(self) -> dict[str, Any]:
        path = str(self.cfg.auth_url_path or "/api/v1/admin/openai/generate-auth-url").strip()
        payload = self._request_json("POST", path, {})
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        auth_url = _first_non_empty(
            payload.get("url"),
            payload.get("auth_url"),
            payload.get("authUrl"),
            data.get("url"),
            data.get("auth_url"),
            data.get("authUrl"),
        )
        session_id = _first_non_empty(
            payload.get("session_id"),
            payload.get("sessionId"),
            data.get("session_id"),
            data.get("sessionId"),
        )
        state = _first_non_empty(
            payload.get("state"),
            data.get("state"),
            _extract_state_from_auth_url(auth_url),
        )
        redirect_uri = _first_non_empty(
            payload.get("redirect_uri"),
            payload.get("redirectUri"),
            data.get("redirect_uri"),
            data.get("redirectUri"),
            _extract_redirect_uri_from_auth_url(auth_url),
        )
        if not auth_url:
            raise ProtocolError("Sub2API 未返回 auth_url", code="sub2_auth_url_missing", retryable=True)
        return {
            "auth_url": auth_url,
            "session_id": session_id,
            "state": state,
            "redirect_uri": redirect_uri,
        }

    def submit_oauth_callback(
        self,
        *,
        callback_url: str,
        session_id: str = "",
        state: str = "",
        redirect_uri: str = "",
        name: str = "",
        log: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        emit = log or (lambda _m: None)
        code, cb_state = extract_callback_params(callback_url, expected_state=state)
        final_state = _first_non_empty(cb_state, state)
        mode = str(self.cfg.payload_mode or "create_from_oauth").strip().lower()
        path = str(self.cfg.callback_path or "/api/v1/admin/openai/create-from-oauth").strip()

        body: dict[str, Any] = {"code": code, "state": final_state}
        if session_id:
            body["session_id"] = session_id
        if redirect_uri:
            body["redirect_uri"] = redirect_uri
        if mode in {"create_from_oauth", "create-from-oauth", "create_oauth_account"}:
            if name:
                body["name"] = name
            body["concurrency"] = max(1, int(self.cfg.concurrency or 3))
            body["priority"] = max(0, int(self.cfg.priority if self.cfg.priority is not None else 50))
            if self.cfg.group_ids:
                body["group_ids"] = [int(g) for g in self.cfg.group_ids if int(g) > 0]
            if str(self.cfg.proxy_key or "").strip():
                body["proxy_key"] = str(self.cfg.proxy_key).strip()

        max_attempts = max(1, int(self.cfg.retries or 4))
        base_delay = max(0.5, float(self.cfg.retry_delay or 3.0))
        last_exc: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                emit(f"上传 OAuth 回调到 Sub2API（第 {attempt}/{max_attempts} 次）")
                payload = self._request_json("POST", path, body)
                data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
                sub2_id = _first_non_empty(data.get("id"), data.get("account_id"), payload.get("id"))
                return {
                    "id": sub2_id,
                    "message": f"已入池 Sub2API #{sub2_id}" if sub2_id else "Sub2API 创建成功",
                    "raw": payload,
                }
            except ProtocolError as exc:
                last_exc = exc
                if attempt >= max_attempts or not exc.retryable or exc.status == 429:
                    raise
                time.sleep(base_delay * attempt)
        raise last_exc or ProtocolError("Sub2API 回调上传失败", code="sub2_failed")


def build_sub2api_export_payload(
    accounts: list[dict[str, Any]],
    *,
    concurrency: int = 3,
    priority: int = 50,
    proxy_key: str = "",
    group_ids: tuple[int, ...] | list[int] = (),
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for acc in accounts:
        if not (acc.get("access_token") and acc.get("refresh_token")):
            continue
        creds: dict[str, Any] = {
            "client_id": CODEX_CLIENT_ID,
            "access_token": acc.get("access_token") or "",
            "refresh_token": acc.get("refresh_token") or "",
        }
        if acc.get("id_token"):
            creds["id_token"] = acc["id_token"]
        wid = acc.get("chatgpt_account_id") or acc.get("team_account_id") or acc.get("workspace_id") or ""
        if wid:
            creds["account_id"] = wid
        if acc.get("expires_at"):
            creds["expires_at"] = acc["expires_at"]
        disp_name = f"{acc.get('email') or ''} ({wid[:8]})" if (acc.get("workspace_id") and wid) else (acc.get("email") or "")
        entry: dict[str, Any] = {
            "email": acc.get("email") or "",
            "name": disp_name,
            "platform": "openai",
            "type": "oauth",
            "concurrency": max(1, int(concurrency or 3)),
            "priority": max(0, int(priority if priority is not None else 50)),
            "credentials": creds,
        }
        if group_ids:
            entry["group_ids"] = [int(g) for g in group_ids if int(g) > 0]
        if str(proxy_key or "").strip():
            entry["proxy_key"] = str(proxy_key).strip()
        items.append(entry)
    return {"type": "sub2api-data", "accounts": items}


def build_codex_auth_bundle(accounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for acc in accounts:
        if not acc.get("access_token"):
            continue
        out.append(
            {
                "type": "codex",
                "email": acc.get("email") or "",
                "account_id": acc.get("chatgpt_account_id") or acc.get("team_account_id") or acc.get("workspace_id") or "",
                "plan_type": acc.get("plan_type") or "",
                "access_token": acc.get("access_token") or "",
                "refresh_token": acc.get("refresh_token") or "",
                "id_token": acc.get("id_token") or "",
                "expired": acc.get("expires_at") or "",
                "last_refresh": acc.get("last_refresh") or "",
            }
        )
    return out
