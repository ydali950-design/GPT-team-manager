"""Independent Plus credentials, sharing AccountDB's connections and write lock."""
from __future__ import annotations

import sqlite3
from typing import Any

from teamctl.vendor.oauth_protocol import CodexOAuthResult

from .db import AccountDB, _is_ignorable_import_line, account_id_for_email, parse_account_line_full, utc_now, heal_credential_hash
from .sub2_bridge import safe_sub2_error


class PlusPoolStore:
    _SECRET_FIELDS = ("password", "totp_secret", "access_token", "refresh_token", "id_token")
    _UPDATE_FIELDS = frozenset({
        "password", "totp_secret", "workspace_id", "plan_type", "access_token", "refresh_token",
        "id_token", "expires_at", "last_refresh", "sub2_source", "sub2_account_id", "quota_json",
        "status", "message", "note",
    })
    _EXPECTED_FIELDS = ("id", "email", "workspace_id", "plan_type", "sub2_source", "sub2_account_id")
    _RESET_FIELDS = {
        "access_token": "", "refresh_token": "", "id_token": "", "expires_at": "", "last_refresh": "",
        "sub2_source": "", "sub2_account_id": "", "quota_json": "{}", "status": "pending", "message": "",
    }

    def __init__(self, db: AccountDB):
        self.db = db
        with db._write_lock, db._conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS plus_accounts (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    password TEXT NOT NULL DEFAULT '',
                    totp_secret TEXT NOT NULL DEFAULT '',
                    workspace_id TEXT NOT NULL DEFAULT '',
                    plan_type TEXT NOT NULL DEFAULT '' CHECK(plan_type IN ('', 'plus')),
                    access_token TEXT NOT NULL DEFAULT '',
                    refresh_token TEXT NOT NULL DEFAULT '',
                    id_token TEXT NOT NULL DEFAULT '',
                    expires_at TEXT NOT NULL DEFAULT '',
                    last_refresh TEXT NOT NULL DEFAULT '',
                    sub2_source TEXT NOT NULL DEFAULT '',
                    sub2_account_id TEXT NOT NULL DEFAULT '',
                    quota_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'pending',
                    message TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    deleted INTEGER NOT NULL DEFAULT 0 CHECK(deleted IN (0, 1)),
                    revision INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)

    @classmethod
    def _row(cls, row: sqlite3.Row, *, include_secrets: bool) -> dict[str, Any]:
        data = dict(row)
        data["has_password"] = bool(data["password"])
        data["has_totp"] = bool(data["totp_secret"])
        data["has_oauth"] = bool(data["access_token"] or data["refresh_token"])
        data["message"] = safe_sub2_error(data["message"], secrets=[data[key] for key in cls._SECRET_FIELDS])
        if not include_secrets:
            for key in cls._SECRET_FIELDS:
                data.pop(key)
        return data

    def list_accounts(self, *, include_secrets: bool = False, include_deleted: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM plus_accounts"
        if not include_deleted:
            sql += " WHERE deleted=0"
        rows = self.db._conn().execute(sql + " ORDER BY email,id").fetchall()
        return [self._row(row, include_secrets=include_secrets) for row in rows]

    def get(self, account_id: str, *, include_secrets: bool = False,
            include_deleted: bool = False) -> dict[str, Any] | None:
        sql = "SELECT * FROM plus_accounts WHERE id=?"
        if not include_deleted:
            sql += " AND deleted=0"
        row = self.db._conn().execute(sql, (account_id,)).fetchone()
        return self._row(row, include_secrets=include_secrets) if row is not None else None

    def get_by_email(self, email: str, *, include_secrets: bool = False,
                     include_deleted: bool = False) -> dict[str, Any] | None:
        return self.get("plus-" + account_id_for_email(email), include_secrets=include_secrets,
                        include_deleted=include_deleted)

    @staticmethod
    def _write(conn: sqlite3.Connection, row: sqlite3.Row, fields: dict[str, Any]) -> None:
        """Called only after checking the row inside BEGIN IMMEDIATE."""
        values = {**fields, "updated_at": utc_now()}
        conn.execute(
            "UPDATE plus_accounts SET " + ",".join(f"{key}=?" for key in values)
            + ",revision=revision+1 WHERE id=? AND revision=?",
            (*values.values(), row["id"], row["revision"]),
        )

    def import_lines(self, text: str) -> dict[str, Any]:
        parsed_by_email: dict[str, tuple[str, str]] = {}
        invalid_lines: list[int] = []
        for number, raw in enumerate(str(text or "").splitlines(), start=1):
            if _is_ignorable_import_line(raw):
                continue
            parsed = parse_account_line_full(raw)
            if parsed is None:
                invalid_lines.append(number)
                continue
            email, password, totp, _, _ = parsed
            parsed_by_email[email.casefold()] = (password, totp)
        added = updated = 0
        if parsed_by_email:
            with self.db._write_lock, self.db._conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                for email, (password, totp) in parsed_by_email.items():
                    row = conn.execute("SELECT * FROM plus_accounts WHERE email=?", (email,)).fetchone()
                    if row is None:
                        now = utc_now()
                        conn.execute(
                            "INSERT INTO plus_accounts (id,email,password,totp_secret,created_at,updated_at) "
                            "VALUES (?,?,?,?,?,?)",
                            ("plus-" + account_id_for_email(email), email, password, totp, now, now),
                        )
                        added += 1
                    elif row["deleted"] or row["password"] != password or row["totp_secret"] != totp:
                        # Keep verified identity and notes; discard old credentials and binding.
                        self._write(conn, row, {**self._RESET_FIELDS, "password": password,
                                               "totp_secret": totp, "deleted": 0})
                        conn.execute(
                            "UPDATE sub2_heal_records SET state='needs_relogin',"
                            "message='本地材料已更新，等待重新获取凭证',next_attempt_at=0,updated_at=? "
                            "WHERE cred_id=? AND state!='remote_deleted'",
                            (utc_now(), row["id"]),
                        )
                        updated += 1
            if added or updated:
                self.db.notify_change()
        return {"added": added, "updated": updated, "invalid_lines": invalid_lines}

    def update(self, account_id: str, expected_revision: int, *, heal_source: str = "", heal_state: str = "",
               **fields: Any) -> dict[str, Any] | None:
        if (bool(heal_source) != bool(heal_state) or not isinstance(heal_source, str)
                or heal_state not in ("", "pending_apply", "pending_verification")):
            raise ValueError("Invalid manual Plus healing transition")
        if set(fields) - self._UPDATE_FIELDS or any(not isinstance(value, str) for value in fields.values()):
            raise ValueError("Invalid Plus account fields")
        if type(expected_revision) is not int:
            return None
        with self.db._write_lock, self.db._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM plus_accounts WHERE id=?", (account_id,)).fetchone()
            if row is None or row["deleted"] or row["revision"] != expected_revision:
                return None
            for key in ("workspace_id", "plan_type"):
                if key in fields and row[key] and fields[key] != row[key]:
                    return None
            if fields.get("plan_type", row["plan_type"]) not in ("", "plus"):
                return None
            secrets = [value for key in self._SECRET_FIELDS for value in (row[key], fields.get(key, ""))]
            fields["message"] = safe_sub2_error(fields.get("message", row["message"]), secrets=secrets)
            self._write(conn, row, fields)
            result = conn.execute("SELECT * FROM plus_accounts WHERE id=?", (account_id,)).fetchone()
            if heal_source:
                # Only explicit manual OAuth/push actions end an old recovery.
                # Keep this in the same CAS transaction as the new credential/binding.
                conn.execute(
                    "UPDATE sub2_heal_records SET state=?,message=?,next_attempt_at=0,updated_at=?,"
                    "recovery_code='',recovery_attempts=0,recovery_credential_hash='' "
                    "WHERE source=? AND cred_id=? AND email=? AND workspace_id=? "
                    "AND (?='' OR remote_id=?) AND state NOT IN ('locally_deleted','remote_deleted')",
                    (heal_state, fields["message"], utc_now(), heal_source, result["id"], result["email"],
                     result["workspace_id"], result["sub2_account_id"], result["sub2_account_id"]),
                )
        self.db.notify_change()
        return self._row(result, include_secrets=True)

    def delete(self, account_ids: list[str]) -> int:
        deleted = 0
        if not account_ids:
            return deleted
        with self.db._write_lock, self.db._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for account_id in dict.fromkeys(account_ids):
                row = conn.execute("SELECT * FROM plus_accounts WHERE id=? AND deleted=0", (account_id,)).fetchone()
                if row is None:
                    continue
                # cred_id covers an unbound repair; exact identity covers a discovered remote row.
                conn.execute(
                    "UPDATE sub2_heal_records SET state='locally_deleted',message='Plus 账号已在本地删除',"
                    "next_attempt_at=0,updated_at=? WHERE cred_id=? "
                    "OR (email=? AND workspace_id=? AND workspace_id!='') "
                    "OR (source=? AND remote_id=? AND source!='' AND remote_id!='')",
                    (utc_now(), row["id"], row["email"], row["workspace_id"],
                     row["sub2_source"], row["sub2_account_id"]),
                )
                self._write(conn, row, {**self._RESET_FIELDS, "password": "", "totp_secret": "",
                                       "deleted": 1, "status": "locally_deleted"})
                deleted += 1
        if deleted:
            self.db.notify_change()
        return deleted

    def _heal_target(self, conn: sqlite3.Connection, source: str, remote_id: str,
                     expected: dict[str, Any]) -> tuple[sqlite3.Row, sqlite3.Row] | None:
        if (not isinstance(source, str) or not source.strip()
                or not isinstance(remote_id, str) or not remote_id.strip()
                or not isinstance(expected, dict) or type(expected.get("revision")) is not int
                or any(not isinstance(expected.get(key), str) for key in self._EXPECTED_FIELDS)
                or expected.get("deleted", 0)):
            return None
        row = conn.execute("SELECT * FROM plus_accounts WHERE id=?", (expected["id"],)).fetchone()
        if (row is None or row["deleted"] or row["revision"] != expected["revision"]
                or row["email"] != expected["email"].strip().casefold()
                or any(row[key] != expected[key] for key in self._EXPECTED_FIELDS if key != "email")
                or row["plan_type"] not in ("", "plus")
                or (row["sub2_source"], row["sub2_account_id"]) not in (("", ""), (source, remote_id))):
            return None
        record = conn.execute(
            "SELECT * FROM sub2_heal_records WHERE source=? AND remote_id=?", (source, remote_id),
        ).fetchone()
        if (record is None or record["state"] == "locally_deleted"
                or record["email"].strip().casefold() != row["email"] or not record["workspace_id"].strip()
                or row["workspace_id"] not in ("", record["workspace_id"])
                or record["cred_id"] not in ("", row["id"])
                or (record["recovery_code"] and record["recovery_credential_hash"] != heal_credential_hash(row))):
            return None
        return row, record

    def save_heal_credentials(self, source: str, remote_id: str, expected: dict[str, Any],
                              oauth: CodexOAuthResult) -> bool:
        with self.db._write_lock, self.db._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            target = self._heal_target(conn, source, remote_id, expected)
            if target is None:
                return False
            row, record = target
            if (oauth.plan_type != "plus" or not isinstance(oauth.email, str)
                    or oauth.email.strip().casefold() != row["email"]
                    or oauth.account_id != record["workspace_id"]
                    or any(not isinstance(token, str) or not token.strip()
                           for token in (oauth.access_token, oauth.refresh_token))):
                return False
            now = utc_now()
            self._write(conn, row, {
                "workspace_id": oauth.account_id, "plan_type": oauth.plan_type,
                "access_token": oauth.access_token, "refresh_token": oauth.refresh_token,
                "id_token": oauth.id_token, "expires_at": oauth.expires_at, "last_refresh": oauth.last_refresh or now,
                "status": "pending_apply", "message": "新凭证已保存，等待回写",
            })
            updated = conn.execute("SELECT * FROM plus_accounts WHERE id=?", (row["id"],)).fetchone()
            version = heal_credential_hash(updated) if record["recovery_code"] else ""
            conn.execute(
                "UPDATE sub2_heal_records SET cred_id=?,state='pending_apply',message='新凭证已保存，等待回写',"
                "next_attempt_at=0,updated_at=?,recovery_credential_hash=? WHERE source=? AND remote_id=?",
                (row["id"], now, version, source, remote_id),
            )
        self.db.notify_change()
        return True

    def mark_heal_applied(self, source: str, remote_id: str, expected: dict[str, Any]) -> bool:
        with self.db._write_lock, self.db._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            target = self._heal_target(conn, source, remote_id, expected)
            if target is None:
                return False
            row, record = target
            if (row["plan_type"] != "plus" or row["workspace_id"] != record["workspace_id"]
                    or not row["access_token"].strip() or not row["refresh_token"].strip()):
                return False
            now = utc_now()
            self._write(conn, row, {"sub2_source": source, "sub2_account_id": remote_id,
                                   "status": "pending_verification", "message": "凭证已回写，等待验证"})
            conn.execute(
                "UPDATE sub2_heal_records SET cred_id=?,state='pending_verification',message='凭证已回写，等待验证',"
                "next_attempt_at=0,updated_at=? WHERE source=? AND remote_id=?",
                (row["id"], now, source, remote_id),
            )
        self.db.notify_change()
        return True
