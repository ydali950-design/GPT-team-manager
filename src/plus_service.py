"""Plus-only account operations. No Team discovery, seat or membership calls."""
from __future__ import annotations

import json
import re

from teamctl.vendor.oauth_protocol import CodexOAuthResult, ProtocolError
from teamctl.vendor.totp import normalize_totp_secret

from .plus_pool import PlusPoolStore
from .sub2_quota import measure_oauth_for_push


class PlusService:
    def __init__(self, healer):
        self.healer = healer
        self.store = PlusPoolStore(healer.db)

    def snapshot(self):
        records = self.healer.db.list_sub2_heal_records(self.healer._source())
        rows = self.store.list_accounts()
        for row in rows:
            matches = [r for r in records if r["cred_id"] == row["id"]]
            record = next((r for r in matches if r["remote_id"] == row["sub2_account_id"]), {})
            if not row["sub2_account_id"] and len(matches) == 1:
                record = matches[0]
            row["heal_state"] = record.get("state", "")
            row["heal_message"] = record.get("message", "")
        return {"ok": True, "accounts": rows, "healer": self.healer.status()}

    def select(self, ids):
        if (not isinstance(ids, list) or not ids
                or any(not isinstance(aid, str) or not aid for aid in ids)):
            raise ValueError("请选择 Plus 账号；空选择不会执行全部账号")
        ids = list(dict.fromkeys(ids))
        if any(self.store.get(aid) is None for aid in ids):
            raise ValueError("选择包含不存在或已删除的 Plus 账号，请刷新列表")
        return ids

    def edit(self, aid, body):
        if (not isinstance(body, dict) or type(body.get("revision")) is not int
                or not set(body) <= {"revision", "password", "totp_secret", "note"}
                or len(body) < 2):
            raise ValueError("请提供 revision 和需要修改的密码、2FA 或备注")
        fields = {key: val for key, val in body.items() if key != "revision"}
        if any(not isinstance(v, str) for v in fields.values()):
            raise ValueError("账号材料和备注必须是文本")
        if "password" in fields and not fields["password"]:
            raise ValueError("密码不能为空")
        if "totp_secret" in fields:
            try:
                fields["totp_secret"] = normalize_totp_secret(fields["totp_secret"])
            except ValueError:
                raise ValueError("2FA 格式无效") from None
            if len(fields["totp_secret"]) < 16:
                raise ValueError("2FA 格式无效")
        if not self.store.update(aid, body["revision"], **fields):
            raise RuntimeError("账号已变更或已删除，请刷新后重试")

    def resolve(self, row, multi, remote):
        account = self.store.get_by_email(row["email"], include_secrets=True, include_deleted=True)
        if account is None:
            return "missing_local", None, None
        account = {**account, "_plus_pool": True}
        if account["deleted"]:
            return "locally_deleted", account, account
        if row["email"] in multi:
            return "multi_workspace", account, account
        team = self.healer.db.get_account_by_email(row["email"], include_logs=False)
        if team:
            try:
                known = json.loads(team.get("discovered_workspaces") or "[]")
                if not isinstance(known, list) or any(not isinstance(wid, str) for wid in known):
                    raise ValueError()
            except (TypeError, ValueError):
                return "identity_mismatch", account, account
        wid, sid = row["workspace_id"], row["remote_id"]
        if (not wid or not row.get("plus_identity_valid") or row.get("plan_type") != "plus"
                or account["plan_type"] not in {"", "plus"}
                or account["workspace_id"] not in {"", wid}
                or account["sub2_source"] not in {"", self.healer._source()}):
            return "identity_mismatch", account, account
        same = [r for r in remote if r["email"] == row["email"]]
        if any(not r["workspace_id"] for r in same):
            return "identity_mismatch", account, account
        bound = account["sub2_account_id"]
        if bound and bound != sid:
            state = "duplicate_remote" if any(r["remote_id"] == bound for r in same) else "identity_mismatch"
            return state, account, account
        if not bound and len(same) != 1:
            return "ambiguous", account, account
        if not account["refresh_token"] and not (account["password"] and account["totp_secret"]):
            return "missing_material", account, account
        return "", account, account

    @staticmethod
    def validate_oauth(account, oauth, target=""):
        if (str(oauth.email).strip().casefold() != account["email"] or oauth.plan_type != "plus"
                or not isinstance(oauth.account_id, str) or not oauth.account_id
                or (target and oauth.account_id != target)
                or not oauth.access_token or not oauth.refresh_token):
            raise ProtocolError("凭证不是该邮箱的 Plus 个人账号，或个人账号 ID 不一致；未保存/推送", code="identity_mismatch")

    @staticmethod
    def oauth_from(account):
        return CodexOAuthResult(email=account["email"], account_id=account["workspace_id"],
            access_token=account["access_token"], refresh_token=account["refresh_token"],
            id_token=account["id_token"], plan_type=account["plan_type"],
            expires_at=account["expires_at"], last_refresh=account["last_refresh"])

    def _update(self, account, **fields):
        saved = self.store.update(account["id"], account["revision"], **fields)
        if saved is None:
            raise ProtocolError("本地 Plus 账号已变更或已删除，未覆盖新数据", code="locally_deleted")
        return saved

    def _oauth(self, account, cfg):
        h = self.healer
        target = account["workspace_id"]
        result = None
        proxy = h.scheduler._pick_proxy()
        if account["refresh_token"]:
            try:
                result = h._token_refresher(refresh_token=account["refresh_token"], fallback_email=account["email"],
                    proxy=proxy, cancel_event=h._stop_event)
            except ProtocolError as exc:
                if exc.status != 401 and exc.code not in {"invalid_grant", "invalid_token", "token_expired", "token_revoked", "refresh_token_invalid"}:
                    raise
        if result is None:
            if not account["password"] or not account["totp_secret"]:
                raise ValueError("缺少账密和2FA，请先补充材料")
            if h._cancelled(cfg):
                return "skipped"
            result = h._oauth_fetcher(email=account["email"], password=account["password"],
                totp_secret=account["totp_secret"], target_workspace_id=target, proxy=proxy, cancel_event=h._stop_event)
        self.validate_oauth(account, result, target)
        if h._cancelled(cfg):
            return "skipped"
        source = cfg.api_base.strip().rstrip("/")
        self._update(account, heal_source=source, heal_state="pending_apply" if source else "",
            workspace_id=result.account_id, plan_type=result.plan_type,
            access_token=result.access_token, refresh_token=result.refresh_token, id_token=result.id_token,
            expires_at=result.expires_at, last_refresh=result.last_refresh, status="ready", message="Plus 个人凭证已更新")
        return "succeeded"

    def _quota(self, account, cfg):
        oauth = self.oauth_from(account)
        self.validate_oauth(account, oauth, account["workspace_id"])
        result = self.healer.matrix._quota_fn(access_token=oauth.access_token,
            chatgpt_account_id=oauth.account_id, proxy=self.healer.scheduler._pick_proxy())
        if not isinstance(result, dict) or result.get("ok") is not True or result.get("plan_type") != "plus":
            raise ValueError("额度接口未确认 Plus 类型，请重新获取 Plus 凭证")
        if self.healer._cancelled(cfg):
            return "skipped"
        self._update(account, quota_json=json.dumps(result, ensure_ascii=False), status="ready", message="额度已更新")
        return "succeeded"

    def _push(self, account, cfg):
        h = self.healer
        oauth = self.oauth_from(account)
        self.validate_oauth(account, oauth, account["workspace_id"])
        source = cfg.api_base.strip().rstrip("/")
        if account["sub2_source"] not in {"", source}:
            raise ValueError("Plus 账号绑定了其他 Sub2 地址，请先核对映射")
        client = h._client_factory(cfg)
        client.cancel_event = h._stop_event

        def unchanged():
            current = self.store.get(account["id"], include_secrets=True)
            return not h._cancelled(cfg) and current is not None and current["revision"] == account["revision"]

        def target_id():
            remote = h._read_remote(client, cfg)
            _, multi = h._inventory(remote)
            if account["email"] in multi:
                raise ValueError("同邮箱关联多个空间，跳过推送")
            if any(not row["email"] for row in remote):
                raise ValueError("远端记录缺少邮箱，无法确认唯一性")
            same = [r for r in remote if r["email"] == account["email"]]
            if len(same) > 1:
                raise ValueError("远端同邮箱重复，请先清理重复记录")
            if not same:
                if account["sub2_account_id"] and any(r["remote_id"] == account["sub2_account_id"] for r in remote):
                    raise ValueError("原绑定 ID 已属于其他身份，未新建")
                return ""
            row = same[0]
            sid = row["remote_id"]
            # An absent old ID can be rebound only by this explicit manual push.
            if (not row.get("plus_identity_valid") or row["workspace_id"] != account["workspace_id"] or row.get("plan_type") != "plus"
                    or (account["sub2_account_id"] not in {"", sid}
                        and any(r["remote_id"] == account["sub2_account_id"] for r in remote))):
                raise ValueError("远端邮箱、个人账号 ID、Plus 类型或映射不一致，未覆盖")
            detail = h._classify(client.get_account(sid))
            if not detail["plus_identity_valid"] or any(detail[key] != row[key] for key in ("remote_id", "email", "workspace_id", "plan_type")):
                raise ValueError("远端身份已变化，未覆盖")
            return sid

        sid = target_id()
        if not unchanged():
            return "skipped"
        oauth, quota = measure_oauth_for_push(oauth, quota_fn=h.matrix._quota_fn,
            proxy=h.scheduler._pick_proxy(), expected_plan="plus", cancel_event=h._stop_event)
        if not unchanged():
            return "skipped"
        # Advance the caller's expected revision after our own CAS write.
        account.update(self._update(account, plan_type=oauth.plan_type,
            quota_json=json.dumps(quota, ensure_ascii=False)))
        if not unchanged():
            return "skipped"
        if target_id() != sid:
            raise ValueError("测额度期间远端目标已变化，未推送，请刷新后重试")
        if not unchanged():
            return "skipped"
        if sid:
            applied = client.apply_oauth_credentials(sid, oauth, sync_groups=False)
            data = applied.get("data", applied) if isinstance(applied, dict) else None
            if (not isinstance(data, dict) or str(data.get("id") or "") != sid
                    or ("code" in applied and (type(applied["code"]) is not int or applied["code"] != 0))):
                raise ValueError("远端未确认原账号更新，请同步核对")
        else:
            created = client.push_missing_oauth_result(oauth, name=account["email"], before_create=unchanged)
            sid = str(created.get("id") or "")
            if not re.fullmatch(r"[1-9][0-9]*", sid):
                raise ValueError("远端创建响应缺少有效 ID，请同步核对")
        if not unchanged():
            raise ValueError("远端已处理，但本地账号或目标配置已变化，请同步核对")
        detail = h._classify(client.get_account(sid))
        if (not detail["plus_identity_valid"] or detail["remote_id"] != sid or detail["email"] != account["email"]
                or detail["workspace_id"] != account["workspace_id"] or detail.get("plan_type") != "plus"):
            raise ValueError("推送后远端身份核验失败，请同步核对")
        if not unchanged():
            raise ValueError("推送期间账号或配置发生变化，请同步核对")
        self._update(account, heal_source=source, heal_state="pending_verification",
            sub2_source=source, sub2_account_id=sid, status="pushed", message="已推送 Sub2API")
        return "succeeded"

    def process(self, mode, aid, cfg):
        h = self.healer
        account = self.store.get(aid, include_secrets=True)
        if account is None or h._cancelled(cfg):
            return "skipped"
        try:
            with h.db.try_lock_account(aid) as acquired:
                if not acquired:
                    return "skipped"
                return {"plus_oauth": self._oauth, "plus_quota": self._quota, "plus_push": self._push}[mode](account, cfg)
        except Exception as exc:
            # Never expose raw credential/provider responses through this pool.
            message = h._safe(exc, cfg, account)
            self.store.update(aid, account["revision"], status="error", message=message)
            if not h._check_admin_error(exc):
                h._set(last_error=message)
            return "skipped" if h._cancelled(cfg) else "failed"
