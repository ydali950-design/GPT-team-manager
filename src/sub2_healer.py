"""Conservative Sub2API credential repair; never changes membership or remote ownership.

Pool diagnosis and in-place repair workflow adapted from maile456/sub2api-pool-healer
(MIT, c41ae0aba5ef646f92170f1a22e664c45a0c40b9). See THIRD_PARTY_NOTICES.md.
"""
from __future__ import annotations

import re
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from collections import Counter

from teamctl.vendor.oauth_protocol import CodexOAuthResult, ProtocolError

from .db import utc_now, heal_credential_hash
from .sub2_bridge import Sub2ApiClient, classify_sub2_account, safe_sub2_error
from .team_bridge import read_workspace_members_for_mapping
from .plus_service import PlusService
from .sub2_quota import measure_oauth_for_push


REPAIR_STATES = {"needs_relogin", "pending_apply", "pending_verification"}
_UNSET = object()
_BLOCK_MESSAGES = {
    "multi_workspace": "同邮箱关联多个工作空间，按设置跳过自愈",
    "missing_local": "未找到本地有效席位与账号，未自动导入",
    "locally_deleted": "账号或席位已删除/踢出，禁止恢复",
    "identity_mismatch": "远端账号与本地邮箱、空间或映射不一致",
    "ambiguous": "远端同一身份存在重复记录且未明确绑定，需人工核对",
    "missing_material": "缺少刷新凭证及账密2FA，需补充材料",
    "remote_deleted": "远端账号已删除，不自动重建",
    "duplicate_remote": "远端同邮箱同空间存在重复记录，保留原绑定，跳过此记录",
}


class Sub2Healer:
    def __init__(self, settings, db, scheduler, matrix, auto_manager, *, client_factory=None,
                 token_refresher=None, oauth_fetcher=None, membership_reader=None, workspace_probe=None, clock=time.time):
        self.settings, self.db, self.scheduler = settings, db, scheduler
        self.matrix, self.auto_manager = matrix, auto_manager
        self._client_factory = client_factory or Sub2ApiClient
        self._token_refresher = token_refresher or matrix._token_refresher
        self._oauth_fetcher = oauth_fetcher or matrix._oauth_fetcher
        self._membership_reader = membership_reader or read_workspace_members_for_mapping
        self._workspace_probe = workspace_probe
        self._clock = clock
        self._lock = threading.RLock()
        self._job_lock = threading.Lock()
        self.mutation_lock = threading.Lock()
        self._mutations = 0
        self._stop_event = threading.Event()
        self._shutdown = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._patrol_thread = None
        self._remote_inventory = None
        self._inventory_config = None
        self._state = dict(active=False, phase="idle", total=0, processed=0, succeeded=0,
                           failed=0, skipped=0, last_error="", last_run_at="",
                           mapping_run_id="", mapping_results=[])
        self.plus = PlusService(self)

    def _config(self):
        return self.scheduler.sub2_config()

    def _source(self):
        return self._config().api_base.strip().rstrip("/")

    def begin_mutation(self):
        if not self.mutation_lock.acquire(blocking=False):
            return False
        try:
            with self._lock:
                self._mutations += 1
            return True
        finally:
            self.mutation_lock.release()

    def end_mutation(self):
        with self._lock:
            self._mutations -= 1

    def _classify(self, detail):
        row = classify_sub2_account(detail, now=self._clock(), extra_secrets=[self._config().api_key])
        # Same email normalization as AccountDB; workspace IDs remain exact.
        row["email"] = row["email"].casefold()
        credentials = detail.get("credentials")
        row["plan_type"] = credentials.get("plan_type", "") if isinstance(credentials, dict) else ""
        ids = [credentials[key] for key in ("chatgpt_account_id", "account_id")
               if isinstance(credentials, dict) and key in credentials]
        row["plus_identity_valid"] = bool(ids) and all(type(wid) is str and wid == row["workspace_id"] for wid in ids)
        return row

    def status(self):
        with self._lock:
            return {**self._state,
                    "enabled": self.settings.get_bool("SUB2_AUTO_PATROL", False),
                    "enable_scheduling": self.settings.get_bool("SUB2_HEAL_ENABLE_SCHEDULING", False),
                    "interval_seconds": self.settings.get_int("SUB2_PATROL_INTERVAL", 300, minimum=60, maximum=3600),
                    "concurrency": self.settings.get_int("SUB2_HEAL_CONCURRENCY", 3, minimum=1, maximum=8)}

    def _set(self, **fields):
        with self._lock:
            self._state.update(fields)
        self.db.notify_change()

    def snapshot(self):
        records = self.db.list_sub2_heal_records(self._source()) if self._source() else []
        now = self._clock()
        rows = [{k: v for k, v in row.items() if k not in {"source", "recovery_credential_hash"}} for row in records]
        for row in rows:
            row["can_heal"] = row["state"] in REPAIR_STATES and row["next_attempt_at"] <= now
            row["schedulable"] = bool(row["schedulable"])
        cfg = self._config()
        with self._lock:
            remote = self._remote_inventory if self._inventory_config == (cfg.api_base, cfg.api_key) else None
        missing, missing_error = [], ""
        if remote is not None:
            try:
                missing = self._missing_rows(remote)
            except ValueError as exc:
                missing_error = str(exc)
        seats, multi = self._inventory(remote) if remote is not None else ([], set())
        current = {r["remote_id"]: r for r in remote or []}
        for row in rows:
            reason, seat, _ = self._mapping_target(current[row["remote_id"]], remote, seats, multi) if row["remote_id"] in current else ("请先同步诊断", None, None)
            row["can_repair_mapping"] = not reason
            row["mapping_message"] = reason or "旧 ID 已不在远端列表；提交后核验当前空间成员，再修复映射"
            row["bound_remote_id"] = str(seat.get("sub2_account_id") or "") if seat else ""
        return {"ok": True, "healer": self.status(), "records": rows,
                "counts": dict(Counter(row["state"] for row in rows)),
                "missing_records": missing, "missing_ready": remote is not None and not missing_error,
                "missing_error": missing_error or ("请先同步诊断，确认远端完整列表" if remote is None else ""),
                "mapping_ready": remote is not None}

    def configure(self, *, enabled, interval_seconds, concurrency, enable_scheduling=_UNSET):
        if type(enabled) is not bool or type(interval_seconds) is not int or not 60 <= interval_seconds <= 3600:
            raise ValueError("巡检开关须为布尔值，间隔须为60–3600秒整数")
        if type(concurrency) is not int or not 1 <= concurrency <= 8:
            raise ValueError("自愈并发须为1–8整数")
        if enable_scheduling is not _UNSET and type(enable_scheduling) is not bool:
            raise ValueError("自愈成功后启用调度须为布尔值")
        updates = {"SUB2_AUTO_PATROL": "1" if enabled else "0",
                   "SUB2_PATROL_INTERVAL": str(interval_seconds),
                   "SUB2_HEAL_CONCURRENCY": str(concurrency)}
        if enable_scheduling is not _UNSET:
            updates["SUB2_HEAL_ENABLE_SCHEDULING"] = "1" if enable_scheduling else "0"
        self.settings.update_env(updates)
        self._wake.set()
        self.db.notify_change()
        return self.status()

    def start_loop(self):
        if self._patrol_thread and self._patrol_thread.is_alive():
            return
        self._shutdown.clear()
        self._patrol_thread = threading.Thread(target=self._loop, daemon=True, name="Sub2HealPatrol")
        self._patrol_thread.start()

    def _loop(self):
        while not self._shutdown.is_set():
            self._wake.clear()
            if self.status()["enabled"] and not self.status()["active"]:
                try:
                    self.start("patrol")
                except ValueError as exc:
                    self._set(last_error=self._safe(exc, self._config()))
                except RuntimeError:
                    pass  # Another business task owns the maintenance locks.
            self._wake.wait(self.status()["interval_seconds"])

    def close(self, timeout=65):
        self._shutdown.set()
        self._stop_event.set()
        self._wake.set()
        deadline = time.monotonic() + timeout
        for thread in (self._patrol_thread, self._thread):
            if thread and thread is not threading.current_thread():
                thread.join(max(0, deadline - time.monotonic()))
        return not self.status()["active"]

    def stop(self):
        self._stop_event.set()
        if self.status()["active"]:
            self._set(phase="stopping")
        return self.status()

    def start(self, mode, remote_ids=None, *, credential_ids=None, background=True):
        plus_modes = {"plus_oauth", "plus_quota", "plus_push", "plus_heal"}
        if not isinstance(mode, str) or mode not in {"sync", "heal", "patrol", "push_missing", "repair_mappings"} | plus_modes:
            raise ValueError("未知自愈任务")
        if mode in plus_modes:
            if remote_ids is not None:
                raise ValueError("Plus 任务只接受本地账号 ID")
            remote_ids = self.plus.select(credential_ids)
        if mode in {"heal", "repair_mappings"} and (not isinstance(remote_ids, list) or not remote_ids
                or any(not isinstance(x, str) or not re.fullmatch(r"[1-9][0-9]*", x) for x in remote_ids)):
            raise ValueError("请选择有效远端账号，空选择不会执行全量操作")
        if mode == "repair_mappings" and credential_ids is not None:
            raise ValueError("映射修复只接受远端账号 ID")
        if mode == "push_missing":
            if (not isinstance(credential_ids, list) or not credential_ids or remote_ids is not None
                    or any(not isinstance(x, str) or not x or x != x.strip() for x in credential_ids)):
                raise ValueError("请选择有效本地凭证，空选择不会执行全量推送")
            remote_ids = list(dict.fromkeys(credential_ids))
        cfg = self._config()
        if mode not in {"plus_oauth", "plus_quota"} and (not cfg.api_base.strip() or not cfg.api_key.strip()):
            raise ValueError("请先配置 Sub2API 地址与密钥")
        locks = []
        try:
            for lock in (self._job_lock, self.mutation_lock, self.matrix._run_lock, self.auto_manager._cycle_lock):
                if not lock.acquire(blocking=False):
                    raise RuntimeError("有其他业务任务运行，请稍后再试")
                locks.append(lock)
                if lock is self.mutation_lock:
                    with self._lock:
                        if self._mutations:
                            raise RuntimeError("有其他业务请求运行，请稍后再试")
            with self.scheduler._lock:
                if self.scheduler.batch_state().get("active") or self.matrix.status().get("active"):
                    raise RuntimeError("有其他业务任务运行，请稍后再试")
                self._stop_event.clear()
                self._set(active=True, phase="syncing", total=0, processed=0, succeeded=0,
                          failed=0, skipped=0, last_error="", last_run_at=utc_now(),
                          mapping_run_id="", mapping_results=[])
            if background:
                self._thread = threading.Thread(target=self._run, args=(mode, remote_ids, cfg, locks),
                                                daemon=True, name="Sub2Healing")
                self._thread.start()
            else:
                self._run(mode, remote_ids, cfg, locks)
            return self.status()
        except Exception:
            for lock in reversed(locks):
                lock.release()
            if locks and locks[0] is self._job_lock:
                self._set(active=False, phase="idle")
            raise

    def _unchanged(self, cfg):
        current = self._config()
        return (current.api_base, current.api_key) == (cfg.api_base, cfg.api_key)

    def _cancelled(self, cfg):
        return self._stop_event.is_set() or self._shutdown.is_set() or not self._unchanged(cfg)

    def _check_admin_error(self, exc):
        if getattr(exc, "code", "") in {"sub2_http_401", "sub2_http_403"}:
            self._set(last_error="Sub2API 管理接口鉴权失败，本轮已停止；请检查地址、密钥和权限")
            self._stop_event.set()
            return True
        return False

    @staticmethod
    def _secrets(*objects):
        secrets = []
        for obj in objects:
            if not isinstance(obj, dict):
                obj = vars(obj) if hasattr(obj, "__dict__") else {}
            secrets.extend(str(obj.get(key) or "") for key in
                           ("password", "totp_secret", "access_token", "refresh_token", "id_token"))
            if isinstance(obj.get("credentials"), dict):
                secrets.extend(str(obj["credentials"].get(key) or "") for key in
                               ("access_token", "refresh_token", "id_token"))
        return secrets

    @staticmethod
    def _safe(message, cfg, *objects):
        return safe_sub2_error(message, secrets=[cfg.api_key, *Sub2Healer._secrets(*objects)])

    def _inventory(self, remote):
        spaces = {}
        for row in remote:
            if row["email"] and row["workspace_id"]:
                spaces.setdefault(row["email"], set()).add(row["workspace_id"])
        seats = self.db.list_seat_credentials(limit=None, include_secrets=True)
        for seat in seats:
            if seat["seat_status"] in {"active", "pending_oauth"}:
                spaces.setdefault(seat["email"], set()).add(seat["workspace_id"])
        for plus in self.plus.store.list_accounts():
            if plus["workspace_id"]:
                spaces.setdefault(plus["email"], set()).add(plus["workspace_id"])
            # Do not use the paginated account listing for identity safety checks.
            account = self.db.get_account_by_email(plus["email"], include_logs=False)
            if not account:
                continue
            spaces.setdefault(account["email"], set())
            if account.get("team_account_id"):
                spaces[account["email"]].add(account["team_account_id"])
            try:
                discovered = json.loads(account.get("discovered_workspaces") or "[]")
                if isinstance(discovered, list):
                    spaces[account["email"]].update(w for w in discovered if isinstance(w, str) and w)
            except (TypeError, ValueError):
                pass  # Existing resolver rejects malformed Team identity data.
        return seats, {email for email, ids in spaces.items() if len(ids) > 1}

    def _missing_rows(self, remote):
        if any(not row["email"] for row in remote):
            raise ValueError("远端账号缺少邮箱，无法确认缺失，请先核对远端记录")
        remote_emails = {row["email"] for row in remote}
        seats, multi = self._inventory(remote)
        rows = []
        for seat in seats:
            email, wid = seat["email"], seat["workspace_id"]
            if (email in remote_emails or seat["seat_status"] != "active"
                    or str(seat.get("plan_type") or "").strip().lower() == "free"
                    or self.db.is_locally_deleted(email, wid)):
                continue
            account = self.db.get_account_by_email(email, include_logs=False)
            if not account:
                continue
            reason = ""
            try:
                discovered = json.loads(account.get("discovered_workspaces") or "[]")
                if not isinstance(discovered, list) or any(not isinstance(w, str) for w in discovered):
                    raise ValueError()
                known = {w for w in discovered if w}
                if account.get("team_account_id"):
                    known.add(account["team_account_id"])
                if email in multi or known - {wid}:
                    reason = "同邮箱多空间，跳过补推"
            except (TypeError, ValueError):
                reason = "本地空间信息无效，请先核对"
            if not reason and (not email or not wid or not seat.get("access_token") or not seat.get("refresh_token")):
                reason = "缺少完整 OAuth 凭证，请先获取凭证"
            if not reason and account.get("status") in {"queued", "running", "retry_wait"}:
                reason = "本地账号有任务运行，请稍后重试"
            rows.append({"cred_id": seat["id"], "email": email, "workspace_id": wid,
                         "can_push": not reason, "message": reason or "远端无此邮箱，可手动推送"})
        return rows

    def _resolve(self, row, seats, multi, remote):
        plus = self.plus.store.get_by_email(row["email"], include_deleted=True)
        if row.get("plan_type") == "plus" or (plus and plus["plan_type"] == "plus"
                and plus["workspace_id"] and plus["workspace_id"] == row["workspace_id"]):
            return self.plus.resolve(row, multi, remote)
        email, wid, sid = row["email"], row["workspace_id"], row["remote_id"]
        if email in multi:
            return "multi_workspace", None, None
        if not email or not wid:
            return "identity_mismatch", None, None
        if self.db.is_locally_deleted(email, wid):
            return "locally_deleted", None, None
        account = self.db.get_account_by_email(email, include_secrets=True, include_logs=False)
        if account:
            try:
                discovered = json.loads(account.get("discovered_workspaces") or "[]")
            except (ValueError, TypeError):
                return "identity_mismatch", None, account
            if not isinstance(discovered, list) or any(not isinstance(w, str) for w in discovered):
                return "identity_mismatch", None, account
            known_spaces = {w for w in discovered if w}
            if account.get("team_account_id"):
                known_spaces.add(account["team_account_id"])
            if known_spaces - {wid}:
                return "multi_workspace", None, account
        matches = [seat for seat in seats if seat["email"] == email and seat["workspace_id"] == wid]
        if not account or len(matches) != 1:
            return "missing_local", None, account
        seat = matches[0]
        if seat["seat_status"] != "active":
            return "locally_deleted", seat, account
        if str(seat.get("sub2_account_id") or "") not in ("", sid):
            if any(r["remote_id"] == str(seat["sub2_account_id"]) and r["email"] == email
                   and r["workspace_id"] == wid for r in remote):
                return "duplicate_remote", seat, account
            return "identity_mismatch", seat, account
        same = [r for r in remote if r["email"] == email and r["workspace_id"] == wid]
        if not seat.get("sub2_account_id") and len(same) != 1:
            return "ambiguous", seat, account
        if not seat.get("refresh_token") and not (account.get("password") and account.get("totp_secret")):
            return "missing_material", seat, account
        return "", seat, account

    def _mapping_target(self, row, remote, seats, multi):
        """Eligibility is only a preview; execution rereads remote and local identities."""
        blocked, seat, account = self._resolve(row, seats, multi, remote)
        if account and account.get("_plus_pool"):
            return "Plus 账号不执行 Team 空间成员核验", seat, account
        if blocked != "identity_mismatch" or not seat or not account:
            return _BLOCK_MESSAGES.get(blocked, "映射无需修复"), seat, account
        old_id = str(seat.get("sub2_account_id") or "")
        if not re.fullmatch(r"[1-9][0-9]*", old_id):
            return "旧绑定 ID 无效，需人工核对", seat, account
        if any(r["remote_id"] == old_id for r in remote):
            return "旧绑定 ID 仍存在，需人工核对", seat, account
        same_email = [r for r in remote if r["email"] == row["email"]]
        if any(not r["workspace_id"] for r in same_email):
            return "同邮箱远端记录缺少 Workspace ID，需人工核对", seat, account
        same = [r for r in same_email if r["workspace_id"] == row["workspace_id"]]
        if len(same) != 1:
            return _BLOCK_MESSAGES["ambiguous"], seat, account
        if account.get("status") in {"queued", "running", "retry_wait"}:
            return "本地账号有任务运行，请稍后重试", seat, account
        primary_id = str(account.get("sub2_account_id") or "")
        if (account.get("team_account_id") == seat["workspace_id"]
                and primary_id not in ("", old_id, row["remote_id"])):
            return "本地账号主映射与席位映射不同，需人工核对", seat, account
        return "", seat, account

    def _backup_mapping_run(self, run_id, source, selected):
        folder = self.settings.log_dir / "sub2-mapping-repair" / run_id
        folder.mkdir(parents=True, mode=0o700, exist_ok=False)
        target = folder / "before.json"
        target.touch(mode=0o600, exist_ok=False)
        rows = []
        by_remote = {row["remote_id"]: row for row in self.db.list_sub2_heal_records(source)}
        for sid in selected:
            record = by_remote.get(sid)
            if not record:
                continue
            seat = self.db.get_seat_credential(record.get("cred_id"), include_secrets=False) if record.get("cred_id") else None
            account = self.db.get_account_by_email(record.get("email"), include_secrets=False, include_logs=False)
            rows.append({"remote_id": sid, "seat": {key: seat.get(key) for key in
                ("id", "email", "workspace_id", "seat_status", "sub2_account_id", "updated_at")} if seat else None,
                "account": {key: account.get(key) for key in
                ("id", "email", "team_account_id", "sub2_account_id", "updated_at")} if account else None})
        target.write_text(json.dumps({"run_id": run_id, "source": source, "rows": rows}, ensure_ascii=False, indent=2), encoding="utf-8")
        return folder

    def _mapping_detail(self, client, sid, seat):
        detail = client.get_account(sid)
        row = self._classify(detail)
        credentials = detail.get("credentials")
        workspace_ids = [credentials[key] for key in ("chatgpt_account_id", "account_id")
                         if isinstance(credentials, dict) and key in credentials]
        if (detail.get("platform") != "openai" or detail.get("type") != "oauth"
                or row["remote_id"] != sid or row["email"] != seat["email"] or not workspace_ids
                or any(type(wid) is not str or wid != seat["workspace_id"] for wid in workspace_ids)):
            raise ProtocolError("远端详情的邮箱或空间不一致，未修复映射", code="identity_mismatch")
        try:
            client.get_account(str(seat["sub2_account_id"]))
        except ProtocolError as exc:
            if exc.code == "sub2_account_not_found":
                return
            raise
        raise ProtocolError("旧绑定 ID 仍存在，未修复映射", code="identity_mismatch")

    def _repair_mapping_one(self, client, cfg, sid, run_id):
        outcome = {"remote_id": sid, "outcome": "skipped", "message": "账号状态已变化，未修复映射"}
        seat, account = None, None
        try:
            remote = self._read_remote(client, cfg)
            row = next((r for r in remote if r["remote_id"] == sid), None)
            if row is None or self._cancelled(cfg):
                return outcome
            seats, multi = self._inventory(remote)
            reason, seat, account = self._mapping_target(row, remote, seats, multi)
            if reason:
                outcome["message"] = reason
                return outcome
            outcome.update(email=seat["email"], workspace_id=seat["workspace_id"], old_remote_id=seat["sub2_account_id"])
            with self.db.try_lock_account(account["id"]) as acquired:
                if not acquired or self._cancelled(cfg):
                    return outcome
                self._mapping_detail(client, sid, seat)
                membership = self._membership_reader(self.settings, self.db, seat["workspace_id"], cancel_event=self._stop_event)
                members = membership.get("members") if isinstance(membership, dict) else None
                matches = [m for m in members if isinstance(m, dict) and m.get("email") == seat["email"]] if isinstance(members, list) else []
                if (not isinstance(membership, dict) or membership.get("workspace_id") != seat["workspace_id"]
                        or len(matches) != 1 or matches[0].get("status") != "active"):
                    outcome["message"] = "未确认该账号是对应空间的当前有效成员，未修复映射"
                    return outcome
                # Membership reads may take time. Recheck both inventories and the exact old binding.
                remote = self._fresh_identity(client, cfg, sid, row)
                seats, multi = self._inventory(remote)
                reason, current_seat, current_account = self._mapping_target(row, remote, seats, multi)
                if (reason or not current_seat or not current_account
                        or any(current_seat[k] != seat[k] for k in ("id", "email", "workspace_id", "sub2_account_id"))
                        or any(current_account[k] != account[k] for k in ("id", "email", "team_account_id", "sub2_account_id"))):
                    outcome["message"] = reason or "校验期间本地绑定已变化，未覆盖新数据"
                    return outcome
                self._mapping_detail(client, sid, seat)
                if self._cancelled(cfg):
                    return outcome
                audit_id = self.db.repair_sub2_mapping(cfg.api_base.strip().rstrip("/"), seat, account, sid, run_id=run_id)
                if audit_id:
                    outcome.update(outcome="succeeded", audit_id=audit_id, message="已核验当前空间成员并修复本地映射")
                return outcome
        except Exception as exc:
            self._check_admin_error(exc)
            # Membership exceptions must not expose profile secrets or upstream response bodies.
            message = ("当前空间成员核验失败，未修复映射" if getattr(exc, "code", "") == "workspace_membership_unverified"
                       else self._safe(exc, cfg, seat, account))
            outcome.update(outcome="skipped" if self._cancelled(cfg) else "failed", message=message)
            return outcome

    def _repair_mappings(self, client, cfg, remote_ids):
        run_id = uuid.uuid4().hex
        selected = list(dict.fromkeys(remote_ids))
        source = cfg.api_base.strip().rstrip("/")
        folder = self._backup_mapping_run(run_id, source, selected)
        self._set(phase="repairing_mappings", total=len(selected), mapping_run_id=run_id)
        results = []
        try:
            for sid in selected:
                if self._cancelled(cfg):
                    break
                result = self._repair_mapping_one(client, cfg, sid, run_id)
                results.append(result)
                with self._lock:
                    self._state["processed"] += 1
                    self._state[result["outcome"]] += 1
                    self._state["mapping_results"] = list(results)
                self.db.notify_change()
        finally:
            report = folder / "results.json"
            report.touch(mode=0o600, exist_ok=False)
            report.write_text(json.dumps({"run_id": run_id, "results": results}, ensure_ascii=False, indent=2), encoding="utf-8")
        if not self._cancelled(cfg):
            try:
                self._scan(client, cfg)
            except Exception as exc:
                self._set(last_error="映射修复已完成，但刷新诊断失败：" + self._safe(exc, cfg))

    def _read_remote(self, client, cfg):
        raw = client.list_accounts()
        remote = []
        for item in raw:
            if item.get("platform") != "openai" or item.get("type") != "oauth":
                continue
            row = self._classify(item)
            if not re.fullmatch(r"[1-9][0-9]*", row["remote_id"]):
                raise ValueError("远端列表含无效账号 ID，本轮未同步")
            row["error"] = self._safe(row["error"], cfg, item)
            remote.append(row)
        if len({row["remote_id"] for row in remote}) != len(remote):
            raise ValueError("远端分页返回重复 ID，本轮未同步")
        return remote

    def _fresh_identity(self, client, cfg, sid, record):
        remote = self._read_remote(client, cfg)
        row = next((r for r in remote if r["remote_id"] == sid), None)
        if row is None:
            raise ProtocolError("远端账号已从完整列表移除", code="sub2_account_not_found")
        if row["email"] != record["email"] or row["workspace_id"] != record["workspace_id"]:
            raise ProtocolError("远端身份已变化，停止自愈", code="identity_mismatch")
        return remote

    def _scan(self, client, cfg):
        source = cfg.api_base.strip().rstrip("/")
        with self._lock:
            self._remote_inventory = None
        remote = self._read_remote(client, cfg)
        seats, multi = self._inventory(remote)
        previous = {r["remote_id"]: r for r in self.db.list_sub2_heal_records(source)}
        for row in remote:
            if self._cancelled(cfg):
                return remote
            blocked, seat, account = self._resolve(row, seats, multi, remote)
            old = previous.get(row["remote_id"], {})
            state = blocked or row["health"]
            same = old.get("email") == row["email"] and old.get("workspace_id") == row["workspace_id"]
            recovery_code = old.get("recovery_code", "") if same else ""
            attempts = old.get("recovery_attempts", 0) if same else 0
            version = old.get("recovery_credential_hash", "") if same else ""
            cred_id = old.get("cred_id", "") if recovery_code else (seat["id"] if seat else "")
            new_revocation = False
            if account and not account.get("_plus_pool") and row.get("auth_error_code") == "token_revoked":
                new_revocation = not recovery_code
                if new_revocation and seat:
                    version = heal_credential_hash(seat)
                recovery_code = "token_revoked"
            if not blocked and recovery_code and (seat["id"] != cred_id or version != heal_credential_hash(seat)):
                blocked = "identity_mismatch"
                state = blocked
            if not blocked and recovery_code and row["health"] not in {"rate_limited", "deactivated"}:
                state = "needs_relogin" if attempts < 2 else "pending_verification"
            if (not blocked and same and old.get("state") in {"pending_apply", "pending_verification"}
                    and not (new_revocation and old["state"] == "pending_verification")):
                state = old["state"]
            message = _BLOCK_MESSAGES.get(blocked, row["error"])
            if state in {"pending_apply", "pending_verification"}:
                message = old.get("message", "")
            elif not blocked and recovery_code and state == "needs_relogin":
                message = ("Plus 凭证明确撤销，等待独立重新登录" if account.get("_plus_pool") else
                           "凭证明确撤销，等待重新登录并只读校验空间")
            self.db.save_sub2_heal_record(source, row["remote_id"], email=row["email"], workspace_id=row["workspace_id"],
                cred_id=cred_id, state=state, message=message, schedulable=int(row["schedulable"]),
                next_attempt_at=old.get("next_attempt_at", 0) if same else 0,
                last_healed_at=old.get("last_healed_at", "") if same else "",
                recovery_code=recovery_code, recovery_attempts=attempts, recovery_credential_hash=version)
        seen = {r["remote_id"] for r in remote}
        for sid in previous.keys() - seen:
            self.db.save_sub2_heal_record(source, sid, state="remote_deleted", message=_BLOCK_MESSAGES["remote_deleted"])
        if not self._cancelled(cfg):
            with self._lock:
                self._remote_inventory = remote
                self._inventory_config = (cfg.api_base, cfg.api_key)
        return remote

    def _run(self, mode, remote_ids, cfg, locks):
        try:
            if mode in {"plus_oauth", "plus_quota", "plus_push"}:
                self._set(total=len(remote_ids), phase=mode)
                for aid in remote_ids:
                    if self._cancelled(cfg):
                        break
                    outcome = self.plus.process(mode, aid, cfg)
                    with self._lock:
                        self._state["processed"] += 1
                        self._state[outcome] += 1
                    self.db.notify_change()
                with self._lock:
                    self._remote_inventory = None
                return
            client = self._client_factory(cfg)
            client.cancel_event = self._stop_event
            self._scan(client, cfg)
            if mode == "sync" or self._cancelled(cfg):
                return
            if mode == "repair_mappings":
                self._repair_mappings(client, cfg, remote_ids)
                return
            if mode == "push_missing":
                self._set(total=len(remote_ids), phase="pushing")
                for cred_id in remote_ids:
                    if self._cancelled(cfg):
                        break
                    outcome = self._push_missing_one(client, cfg, cred_id)
                    with self._lock:
                        self._state["processed"] += 1
                        self._state[outcome] += 1
                    self.db.notify_change()
                with self._lock:
                    self._remote_inventory = None
                if not self._cancelled(cfg):
                    self._scan(client, cfg)
                return
            records = {r["remote_id"]: r for r in self.db.list_sub2_heal_records(cfg.api_base.strip().rstrip("/"))}
            if mode == "plus_heal":
                selected_ids = set(remote_ids)
                selected = [sid for sid, row in records.items() if row["cred_id"] in selected_ids]
                matched = {row["cred_id"] for row in records.values() if row["cred_id"] in selected_ids}
                for aid in selected_ids - matched:
                    account = self.plus.store.get(aid, include_secrets=True)
                    if account:
                        self.plus.store.update(aid, account["revision"], status="error", message="远端未找到对应 Plus 账号；自愈不会自动新建，请先获取凭证并推送")
                self._set(skipped=len(selected_ids - matched), processed=len(selected_ids - matched))
            else:
                selected = (list(dict.fromkeys(remote_ids)) if mode == "heal" else
                        [sid for sid, row in records.items() if row["state"] in REPAIR_STATES
                         and row["next_attempt_at"] <= self._clock()])
            self._set(total=len(selected) + self.status()["processed"], phase="healing")
            with ThreadPoolExecutor(max_workers=self.status()["concurrency"]) as pool:
                results = pool.map(lambda sid: self._process(sid, records.get(sid), cfg), selected)
                for result in results:
                    with self._lock:
                        self._state["processed"] += 1
                        self._state[result] += 1
                    self.db.notify_change()
        except Exception as exc:
            if not self._check_admin_error(exc):
                self._set(last_error=self._safe(exc, cfg))
        finally:
            self._set(active=False, phase="stopped" if self._cancelled(cfg) else "idle")
            for lock in reversed(locks):
                lock.release()

    def _push_missing_one(self, client, cfg, cred_id):
        seat = self.db.get_seat_credential(cred_id, include_secrets=True)
        if not seat:
            return "skipped"
        account = self.db.get_account_by_email(seat["email"], include_secrets=True, include_logs=False)
        if not account:
            return "skipped"
        try:
            with self.db.try_lock_account(account["id"]) as acquired:
                if not acquired or self._cancelled(cfg):
                    return "skipped"
                remote = self._read_remote(client, cfg)
                def eligible():
                    current = self.db.get_seat_credential(cred_id, include_secrets=True)
                    return (not self._cancelled(cfg) and current is not None
                            and all(current[k] == seat[k] for k in
                                    ("id", "account_id", "email", "workspace_id", "seat_status",
                                     "sub2_account_id", "created_at", "updated_at"))
                            and heal_credential_hash(current) == heal_credential_hash(seat)
                            and any(row["cred_id"] == cred_id and row["can_push"] for row in self._missing_rows(remote)))
                if not eligible():
                    return "skipped"
                oauth = CodexOAuthResult(email=seat["email"], account_id=seat["workspace_id"],
                    access_token=seat["access_token"], refresh_token=seat["refresh_token"],
                    id_token=seat.get("id_token") or "", plan_type=seat.get("plan_type") or "team",
                    expires_at=seat.get("expires_at") or "", last_refresh=seat.get("last_refresh") or "")
                oauth, quota = measure_oauth_for_push(oauth, quota_fn=self.matrix._quota_fn,
                    proxy=self.scheduler._pick_proxy(), cancel_event=self._stop_event)
                if not eligible():
                    return "skipped"
                seat = self.db.save_seat_push_quota(seat, quota)
                if seat is None:
                    return "skipped"
                remote = self._read_remote(client, cfg)
                if not eligible():
                    return "skipped"
                result = client.push_missing_oauth_result(oauth, name=f"{seat['email']} ({seat['workspace_id'][:8]})",
                                                         before_create=eligible)
                sid = str(result.get("id") or "")
                if not re.fullmatch(r"[1-9][0-9]*", sid):
                    raise ValueError("远端创建响应缺少有效 ID，请同步核对，未写入本地映射")
                if not self._unchanged(cfg):
                    raise ValueError("推送期间目标配置已变化，未绑定旧目标 ID，请同步核对")
                detail = client.get_account(sid)
                created = self._classify(detail)
                credentials = detail.get("credentials") or {}
                workspace_ids = [credentials[key] for key in ("chatgpt_account_id", "account_id") if key in credentials]
                if (created["remote_id"] != sid or created["email"] != seat["email"]
                        or not workspace_ids or any(type(wid) is not str or wid != seat["workspace_id"]
                                                   for wid in workspace_ids)):
                    raise ValueError("远端创建后的身份核对失败，未写入本地映射，请同步核对")
                if not self._unchanged(cfg):
                    raise ValueError("推送期间目标配置已变化，未绑定旧目标 ID，请同步核对")
                if not eligible() or not self.db.bind_sub2_missing_account(seat, sid):
                    raise ValueError("远端已创建，但本地账号已变化，未覆盖新数据，请同步核对")
                return "succeeded"
        except Exception as exc:
            if getattr(exc, "code", "") in {"sub2_account_exists", "sub2_push_cancelled", "sub2_cancelled"}:
                return "skipped"
            if not self._check_admin_error(exc):
                self._set(last_error=self._safe(exc, cfg, seat, account))
            return "failed"

    def _process(self, sid, record, cfg):
        source = cfg.api_base.strip().rstrip("/")
        if not record or record["state"] not in REPAIR_STATES or record["next_attempt_at"] > self._clock() or self._cancelled(cfg):
            return "skipped"
        account = self.plus.store.get(record["cred_id"], include_secrets=True)
        if account is None:
            account = self.db.get_account_by_email(record["email"], include_secrets=True, include_logs=False)
        if not account:
            self.db.save_sub2_heal_record(source, sid, state="missing_local", message=_BLOCK_MESSAGES["missing_local"])
            return "skipped"
        with self.db.try_lock_account(account["id"]) as acquired:
            if not acquired or account.get("status") in {"queued", "running", "retry_wait"}:
                return "skipped"
            result = self._repair(sid, record, account, cfg)
            plus = self.plus.store.get(record["cred_id"], include_secrets=True)
            if plus:
                saved = next((r for r in self.db.list_sub2_heal_records(source) if r["remote_id"] == sid), None)
                if saved:
                    self.plus.store.update(plus["id"], plus["revision"], status=saved["state"], message=saved["message"])
            return result

    def _recover_revoked_team(self, client, cfg, sid, record, account, details):
        """Fresh login/optional phone verification, read-only proof, then fresh scoped OAuth."""
        source = cfg.api_base.strip().rstrip("/")
        def ensure_active():
            if self._cancelled(cfg):
                raise ProtocolError("撤销凭证修复已停止", code="sub2_cancelled", retryable=False)

        def checkpoint():
            ensure_active()
            current = self._fresh_identity(client, cfg, sid, record)
            ensure_active()
            row = next(r for r in current if r["remote_id"] == sid)
            seats, multi = self._inventory(current)
            blocked, seat, local = self._resolve(row, seats, multi, current)
            if blocked:
                raise ProtocolError(_BLOCK_MESSAGES[blocked], code=blocked, retryable=False)
            if (local.get("_plus_pool") or not row["plus_identity_valid"]
                    or seat["id"] != record["cred_id"]
                    or (record.get("recovery_credential_hash") and record["recovery_credential_hash"] != heal_credential_hash(seat))):
                raise ProtocolError("撤销修复的账号或空间身份已改变", code="identity_mismatch", retryable=False)
            if row["health"] in {"rate_limited", "deactivated"}:
                raise ProtocolError("账号限流或停用，暂停撤销修复", code="healing_paused", retryable=False)
            if not local.get("password") or not local.get("totp_secret"):
                raise ProtocolError("撤销修复需要账密2FA", code="missing_material", retryable=False)
            record["recovery_credential_hash"] = heal_credential_hash(seat)
            details.append(local)
            ensure_active()
            return local

        account = checkpoint()
        if record.get("recovery_attempts", 0) >= 2:
            raise ProtocolError("撤销修复已达两次重登上限，请人工检查", code="recovery_exhausted", retryable=False)
        record["recovery_attempts"] = record.get("recovery_attempts", 0) + 1
        self.db.save_sub2_heal_record(source, sid, state="needs_relogin", recovery_code="token_revoked",
            recovery_attempts=record["recovery_attempts"], recovery_credential_hash=record["recovery_credential_hash"],
            message="凭证明确撤销，正在重新登录")
        proxy = self.scheduler._pick_proxy()

        def login(local):
            ensure_active()
            result = self._oauth_fetcher(email=local["email"], password=local["password"],
                totp_secret=local["totp_secret"], target_workspace_id=record["workspace_id"],
                proxy=proxy, cancel_event=self._stop_event)
            details.append(result)
            if (str(result.email).strip().casefold() != record["email"]
                    or result.account_id != record["workspace_id"]
                    or result.plan_type not in {"team", "business", "enterprise", "edu"}
                    or not result.access_token or not result.refresh_token):
                raise ProtocolError("重登凭证与目标 Team 空间不一致", code="identity_mismatch", retryable=False)
            return result

        try:
            login(account)
        except ProtocolError as exc:
            if exc.code != "phone_required":
                raise
            account = checkpoint()
            if self.settings.get("SMS_MODE", "auto_on_phone").strip().lower() == "protocol_only":
                raise
            sms = self.scheduler._sms_client_factory(self.scheduler.sms_config())
            try:
                ensure_active()
                if self.settings.get("SMS_MODE", "auto_on_phone").strip().lower() == "protocol_only":
                    raise exc
                outcome = sms.verify_account_and_fetch_oauth(email=account["email"], password=account["password"],
                    totp_secret=account["totp_secret"], force=True, cancel_event=self._stop_event)
                details.append(outcome.oauth)
                if (str(outcome.oauth.email).strip().casefold() != record["email"]
                        or not outcome.oauth.access_token or not outcome.oauth.refresh_token):
                    raise ProtocolError("接码回传账号不一致，停止修复", code="identity_mismatch", retryable=False)
            finally:
                sms.close()
        account = checkpoint()
        if self._workspace_probe is None:
            from .heal_workspace import read_team_heal_workspace
            probe = read_team_heal_workspace
        else:
            probe = self._workspace_probe
        proof = probe(email=account["email"], password=account["password"], totp_secret=account["totp_secret"],
            workspace_id=record["workspace_id"], proxy=proxy, cancel_event=self._stop_event)
        if (not isinstance(proof, dict) or proof.get("email") != record["email"]
                or proof.get("workspace_id") != record["workspace_id"]):
            raise ProtocolError("只读空间校验未确认目标身份", code="identity_mismatch", retryable=False)
        # Multi-space identities are rejected by the probe. Only this verified paid space is harvested.
        return login(checkpoint())

    def _enable_healed_scheduling(self, client, cfg, sid, record, seat, details):
        """Called only after explicit liveness success; enable the same verified identity."""
        def read_detail():
            detail = client.get_account(sid)
            details.append(detail)
            row = self._classify(detail)
            if (detail.get("platform") != "openai" or detail.get("type") != "oauth"
                    or row["remote_id"] != sid or row["email"] != record["email"]
                    or row["workspace_id"] != record["workspace_id"] or not row["plus_identity_valid"]):
                raise ProtocolError("启用调度时远端身份已改变", code="identity_mismatch", retryable=False)
            if row["health"] != "healthy" or type(detail.get("schedulable")) is not bool:
                raise ProtocolError("验活后远端健康状态或调度状态未确认，未启用调度", code="sub2_schedule_unverified")
            return row

        row = read_detail()
        remote = None

        def eligible(*, refresh_remote=True):
            nonlocal row, remote
            if self._cancelled(cfg) or not self.settings.get_bool("SUB2_HEAL_ENABLE_SCHEDULING", False):
                return False
            # A request slot / 429 wait may outlive this account's identity or health.
            if refresh_remote:
                remote = self._fresh_identity(client, cfg, sid, record)
                row = read_detail()
            seats, multi = self._inventory(remote)
            blocked, current, _ = self._resolve(row, seats, multi, remote)
            if blocked:
                raise ProtocolError(_BLOCK_MESSAGES[blocked], code=blocked, retryable=False)
            if (current["id"] != seat["id"] or current["sub2_account_id"] != sid
                    or heal_credential_hash(current) != heal_credential_hash(seat)):
                raise ProtocolError("启用调度前本地凭证或映射已改变", code="identity_mismatch", retryable=False)
            return not self._cancelled(cfg) and self.settings.get_bool("SUB2_HEAL_ENABLE_SCHEDULING", False)

        if not row["schedulable"]:
            client.set_schedulable(sid, True, before_request=eligible,
                                   before_send=lambda: eligible(refresh_remote=False))
        if not eligible():
            raise ProtocolError("任务已停止或配置已改变，请重新核对调度状态", code="sub2_schedule_cancelled")
        if not row["schedulable"]:
            raise ProtocolError("远端未确认调度已启用，等待重试", code="sub2_schedule_unverified")
        return True

    def _repair(self, sid, record, account, cfg):
        source = cfg.api_base.strip().rstrip("/")
        phase = record["state"]
        seat, oauth = None, None
        details = []
        client = self._client_factory(cfg)
        client.cancel_event = self._stop_event
        try:
            detail = client.get_account(sid)
            details.append(detail)
            row = self._classify(detail)
            if row["email"] != record["email"] or row["workspace_id"] != record["workspace_id"]:
                raise ProtocolError("远端身份已改变，未写入", code="identity_mismatch")
            current_remote = self._fresh_identity(client, cfg, sid, record)
            seats, multi = self._inventory(current_remote)
            blocked, seat, account = self._resolve(row, seats, multi, current_remote)
            if blocked:
                self.db.save_sub2_heal_record(source, sid, state=blocked, message=_BLOCK_MESSAGES[blocked])
                return "skipped"
            if row["health"] in {"rate_limited", "deactivated"}:
                retained = phase if phase in {"pending_apply", "pending_verification"} else row["health"]
                self.db.save_sub2_heal_record(source, sid, state=retained, next_attempt_at=self._clock() + 900,
                                             message=self._safe(row["error"], cfg, detail, account, seat))
                return "skipped"
            revoked_recovery = record.get("recovery_code") == "token_revoked" and not account.get("_plus_pool")
            plus_revoked = record.get("recovery_code") == "token_revoked" and account.get("_plus_pool")
            if (revoked_recovery or plus_revoked) and (not row["plus_identity_valid"] or seat["id"] != record["cred_id"]
                    or record.get("recovery_credential_hash") != heal_credential_hash(seat)):
                raise ProtocolError("撤销修复的账号或空间身份已改变", code="identity_mismatch", retryable=False)
            if phase == "needs_relogin" and row["health"] != "needs_relogin" and not (revoked_recovery or plus_revoked):
                self.db.save_sub2_heal_record(source, sid, state=row["health"], message="远端状态已变化，已跳过重登")
                return "skipped"
            if self._cancelled(cfg):
                return "skipped"
            if revoked_recovery and phase == "needs_relogin":
                oauth = self._recover_revoked_team(client, cfg, sid, record, account, details)
            elif (not revoked_recovery and not (plus_revoked and record.get("recovery_attempts", 0) >= 2)
                    and (phase == "needs_relogin" or (phase == "pending_verification" and row["health"] == "needs_relogin"))):
                proxy = self.scheduler._pick_proxy()
                if plus_revoked:
                    record["recovery_attempts"] = record.get("recovery_attempts", 0) + 1
                    self.db.save_sub2_heal_record(source, sid, recovery_attempts=record["recovery_attempts"])
                if seat.get("refresh_token") and not plus_revoked:
                    try:
                        oauth = self._token_refresher(refresh_token=seat["refresh_token"], fallback_email=account["email"],
                                                      proxy=proxy, cancel_event=self._stop_event)
                    except ProtocolError as exc:
                        if exc.status != 401 and exc.code not in {"invalid_grant", "invalid_token", "token_expired", "token_revoked", "refresh_token_invalid"}:
                            raise
                        if exc.code == "token_revoked" and not account.get("_plus_pool"):
                            record["recovery_code"] = "token_revoked"
                            oauth = self._recover_revoked_team(client, cfg, sid, record, account, details)
                if oauth is None:
                    if not account.get("password") or not account.get("totp_secret"):
                        raise ProtocolError("刷新凭证失效且缺少账密2FA", code="missing_material")
                    current_remote = self._fresh_identity(client, cfg, sid, record)
                    current_row = next(r for r in current_remote if r["remote_id"] == sid)
                    seats, multi = self._inventory(current_remote)
                    blocked, seat, account = self._resolve(current_row, seats, multi, current_remote)
                    if blocked:
                        self.db.save_sub2_heal_record(source, sid, state=blocked, message=_BLOCK_MESSAGES[blocked])
                        return "skipped"
                    if current_row["health"] in {"rate_limited", "deactivated"}:
                        self.db.save_sub2_heal_record(source, sid, state=phase, next_attempt_at=self._clock() + 900,
                                                     message=current_row["error"])
                        return "skipped"
                    if self._cancelled(cfg):
                        return "skipped"
                    oauth = self._oauth_fetcher(email=account["email"], password=account["password"],
                        totp_secret=account["totp_secret"], target_workspace_id=record["workspace_id"],
                        proxy=proxy, cancel_event=self._stop_event)
            if oauth is not None:
                if (str(oauth.email).strip().casefold() != record["email"] or oauth.account_id != record["workspace_id"]
                        or not oauth.access_token or not oauth.refresh_token):
                    raise ProtocolError("新凭证身份不匹配或内容不完整，未写入", code="identity_mismatch")
                if account.get("_plus_pool"):
                    self.plus.validate_oauth(account, oauth, record["workspace_id"])
                    saved = self.plus.store.save_heal_credentials(source, sid, seat, oauth)
                else:
                    saved = self.db.save_sub2_heal_credentials(source, sid, seat["id"], oauth)
                if not saved:
                    raise ProtocolError("本地账号或席位已改变，停止回写", code="locally_deleted")
                phase = "pending_apply"
                seat = (self.plus.store.get(seat["id"], include_secrets=True) if account.get("_plus_pool")
                        else self.db.get_seat_credential(seat["id"], include_secrets=True))
                if record.get("recovery_code"):
                    record["recovery_credential_hash"] = next(r["recovery_credential_hash"] for r in
                        self.db.list_sub2_heal_records(source) if r["remote_id"] == sid)
            if self._cancelled(cfg):
                return "skipped"
            if phase == "pending_apply":
                # Save fresh tokens first, so a quota outage can resume without another login.
                oauth = CodexOAuthResult(email=seat["email"], account_id=seat["workspace_id"],
                    access_token=seat["access_token"], refresh_token=seat["refresh_token"], id_token=seat["id_token"],
                    plan_type=seat["plan_type"], expires_at=seat["expires_at"], last_refresh=seat["last_refresh"])
                oauth, quota = measure_oauth_for_push(oauth, quota_fn=self.matrix._quota_fn,
                    proxy=self.scheduler._pick_proxy(), expected_plan="plus" if account.get("_plus_pool") else "team",
                    cancel_event=self._stop_event)
                if self._cancelled(cfg):
                    return "skipped"
                if account.get("_plus_pool"):
                    seat = self.plus.store.update(seat["id"], seat["revision"], quota_json=json.dumps(quota, ensure_ascii=False))
                else:
                    seat = self.db.save_seat_push_quota(seat, quota, source=source, remote_id=sid)
                if seat is None:
                    raise ProtocolError("测额度期间本地凭证已改变，停止回写", code="identity_mismatch", retryable=False)
                measured_seat = seat
                if record.get("recovery_code"):
                    record["recovery_credential_hash"] = heal_credential_hash(seat)
                # Revalidate identity immediately before the only remote credential mutation.
                current_remote = self._fresh_identity(client, cfg, sid, record)
                detail = client.get_account(sid)
                details.append(detail)
                confirmed = self._classify(detail)
                if confirmed["email"] != record["email"] or confirmed["workspace_id"] != record["workspace_id"]:
                    raise ProtocolError("回写前远端身份已改变", code="identity_mismatch")
                seats, multi = self._inventory(current_remote)
                blocked, seat, account = self._resolve(confirmed, seats, multi, current_remote)
                if blocked:
                    self.db.save_sub2_heal_record(source, sid, state=blocked, message=_BLOCK_MESSAGES[blocked])
                    return "skipped"
                if (heal_credential_hash(seat) != heal_credential_hash(measured_seat)
                        or seat["sub2_account_id"] != measured_seat["sub2_account_id"]
                        or (account.get("_plus_pool") and any(seat[key] != measured_seat[key]
                            for key in ("id", "revision")))
                        or (not account.get("_plus_pool") and any(seat[key] != measured_seat[key]
                            for key in ("id", "account_id", "email", "workspace_id", "seat_status", "created_at", "updated_at")))):
                    raise ProtocolError("测额度后凭证或映射已改变，停止回写", code="identity_mismatch", retryable=False)
                if record.get("recovery_code") == "token_revoked" and not account.get("_plus_pool"):
                    current_row = next(r for r in current_remote if r["remote_id"] == sid)
                    if (not confirmed["plus_identity_valid"] or not current_row["plus_identity_valid"]
                            or seat["id"] != record["cred_id"]
                            or record.get("recovery_credential_hash") != heal_credential_hash(seat)):
                        raise ProtocolError("回写前撤销修复身份已改变", code="identity_mismatch", retryable=False)
                if confirmed["health"] in {"rate_limited", "deactivated"}:
                    self.db.save_sub2_heal_record(source, sid, state="pending_apply", next_attempt_at=self._clock() + 900,
                        message="回写暂停：" + self._safe(confirmed["error"], cfg, *details, account, seat))
                    return "skipped"
                if self._cancelled(cfg):
                    return "skipped"
                if account.get("_plus_pool"):
                    self.plus.validate_oauth(account, oauth, record["workspace_id"])
                applied = client.apply_oauth_credentials(sid, oauth, sync_groups=False)
                data = applied.get("data", applied) if isinstance(applied, dict) else None
                if (not isinstance(data, dict) or str(data.get("id") or "") != sid
                        or ("code" in applied and (type(applied["code"]) is not int or applied["code"] != 0))):
                    raise ProtocolError("Sub2API 回写未返回原账号的有效确认，等待重试", code="sub2_invalid_apply")
                marked = (self.plus.store.mark_heal_applied(source, sid, seat) if account.get("_plus_pool")
                          else self.db.mark_sub2_heal_applied(source, sid, seat["id"]))
                if not marked:
                    raise ProtocolError("回写后本地账号已删除，未恢复本地数据", code="locally_deleted")
                phase = "pending_verification"
            if self._cancelled(cfg):
                return "skipped"
            try:
                result = client.test_account(sid, extra_secrets=self._secrets(account, seat, oauth, *details))
            except Exception as exc:
                self._check_admin_error(exc)
                self.db.save_sub2_heal_record(source, sid, state="pending_verification", next_attempt_at=self._clock() + 900,
                    message="凭证已更新，验活未完成：" + self._safe(exc, cfg, account, seat, oauth, *details))
                return "failed"
            if result["ok"] is True:
                schedulable = row["schedulable"]
                message = "凭证已更新，验证通过"
                if self.settings.get_bool("SUB2_HEAL_ENABLE_SCHEDULING", False):
                    try:
                        schedulable = self._enable_healed_scheduling(client, cfg, sid, record, seat, details)
                    except Exception as exc:
                        if getattr(exc, "code", "") in _BLOCK_MESSAGES or getattr(exc, "code", "") == "sub2_account_not_found":
                            raise
                        self._check_admin_error(exc)
                        self.db.save_sub2_heal_record(source, sid, state="pending_verification",
                            next_attempt_at=self._clock() + 900,
                            message="凭证验证通过，启用调度未完成：" + self._safe(exc, cfg, account, seat, oauth, *details))
                        return "skipped" if self._cancelled(cfg) else "failed"
                    message += "，调度已启用"
                elif not schedulable:
                    message += "（保持停用）"
                self.db.save_sub2_heal_record(source, sid, state="healthy", next_attempt_at=0, last_healed_at=utc_now(),
                    message=message, schedulable=int(schedulable),
                    recovery_code="", recovery_attempts=0, recovery_credential_hash="")
                return "succeeded"
            if (not account.get("_plus_pool") and result.get("auth_error_code") == "token_revoked"
                    and result.get("health") == "needs_relogin"):
                attempts = record.get("recovery_attempts", 0)
                phase = "needs_relogin" if attempts < 2 else "pending_verification"
                message = ("验活确认凭证撤销，等待重新登录" if attempts < 2 else
                           "凭证仍被撤销，已达两次重登上限；仅重试验活，请人工检查")
                self.db.save_sub2_heal_record(source, sid, state=phase, recovery_code="token_revoked",
                    recovery_attempts=attempts, next_attempt_at=0 if attempts == 0 else self._clock() + 900,
                    recovery_credential_hash=heal_credential_hash(seat), message=message)
                if attempts == 0 and not self._cancelled(cfg):
                    record = {**record, "state": phase, "recovery_code": "token_revoked",
                              "recovery_credential_hash": heal_credential_hash(seat)}
                    return self._repair(sid, record, account, cfg)
                return "failed"
            # Verification failures never immediately replay credential work.
            state = "pending_verification"
            self.db.save_sub2_heal_record(source, sid, state=state, next_attempt_at=self._clock() + 900,
                message=self._safe(result.get("message", "等待验证"), cfg, account, seat, oauth, *details))
            return "failed"
        except Exception as exc:
            self._check_admin_error(exc)
            code = getattr(exc, "code", "")
            if code == "token_revoked" and phase == "pending_apply" and not self._cancelled(cfg):
                attempts = record.get("recovery_attempts", 0)
                state = "needs_relogin" if attempts < 2 else "pending_apply"
                self.db.save_sub2_heal_record(source, sid, state=state, recovery_code="token_revoked",
                    recovery_attempts=attempts, recovery_credential_hash=heal_credential_hash(seat),
                    next_attempt_at=self._clock() + 900, message="推送前测额度确认凭证撤销：" + self._safe(exc, cfg, seat, oauth))
                return "failed"
            if code == "sub2_account_not_found":
                state = "remote_deleted"
            elif code in _BLOCK_MESSAGES:
                state = code
            elif code in {"phone_required", "email_otp_required", "account_deactivated", "invalid_password"}:
                state = "error"
            else:
                state = phase
            self.db.save_sub2_heal_record(source, sid, state=state, next_attempt_at=self._clock() + 900,
                message=self._safe(exc, cfg, account, seat, oauth, *details))
            return "skipped" if self._cancelled(cfg) else "failed"
