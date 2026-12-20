"""Quota measurements commit only to the exact surviving credential and recovery stage."""
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.db import AccountDB, account_id_for_email, heal_credential_hash
from teamctl.vendor.oauth_protocol import CodexOAuthResult

SOURCE = "https://sub2.example.test"
EMAIL = "quota@example.test"
WORKSPACE = "space-A"
REMOTE_ID = "101"
CREDENTIALS = dict(access_token="test-access", refresh_token="test-refresh", id_token="test-id",
                   plan_type="team", expires_at="2099-01-01T00:00:00Z", last_refresh="before-refresh")
QUOTA = dict(ok=True, plan_type="business", allowed=True, limit_reached=False,
             primary=dict(remaining_percent=42, reset_at=1900000000),
             secondary=dict(remaining_percent=73, reset_at=1900500000), checked_at="measured-at")
QUOTA_FIELDS = {"plan_type", "quota_5h_pct", "quota_5h_reset", "quota_7d_pct", "quota_7d_reset",
                "quota_allowed", "quota_checked_at", "quota_ok", "updated_at"}


@pytest.fixture
def stored(tmp_path):
    db = AccountDB(tmp_path / "state.db")
    db.import_lines(f"{EMAIL}----test-password----JBSWY3DPEHPK3PXP")
    aid = account_id_for_email(EMAIL)
    db.update_fields(aid, **CREDENTIALS, team_account_id=WORKSPACE, chatgpt_account_id=WORKSPACE,
                     sub2_account_id=REMOTE_ID, sub2_status="error", sub2_error="keep-primary-error",
                     is_protected=1, note="keep-note", export_count=3)
    cid = db.upsert_seat_credential(EMAIL, WORKSPACE, **CREDENTIALS, sub2_account_id=REMOTE_ID,
                                   sub2_status="error", sub2_error="keep-seat-error", last_error="keep-error",
                                   quota_5h_pct=9, quota_7d_pct=8, export_count=4)
    db.save_sub2_heal_record(SOURCE, REMOTE_ID, email=EMAIL, workspace_id=WORKSPACE, cred_id=cid,
                             state="pending_apply", message="keep-message", schedulable=0,
                             next_attempt_at=12345.0, last_healed_at="before-heal")
    yield db, aid, cid
    db.close()


def seat_snapshot(stored):
    return stored[0].get_seat_credential(stored[2], include_secrets=True)


def rows(stored):
    conn = stored[0]._conn()
    return {table: [dict(row) for row in conn.execute(f"SELECT * FROM {table}").fetchall()]
            for table in ("seat_credentials", "child_accounts", "sub2_heal_records", "local_deletions")}


def assert_only_quota_changed(before, after):
    assert {key: value for key, value in before.items() if key not in QUOTA_FIELDS} == {
        key: value for key, value in after.items() if key not in QUOTA_FIELDS}
    assert {key: after[key] for key in QUOTA_FIELDS - {"updated_at"}} == dict(
        plan_type="business", quota_5h_pct=42, quota_5h_reset=1900000000,
        quota_7d_pct=73, quota_7d_reset=1900500000, quota_allowed=1,
        quota_checked_at="measured-at", quota_ok=1)
    assert after["updated_at"] != before["updated_at"]


@pytest.mark.parametrize("healing", [False, True])
def test_persists_exact_returned_plan_and_quota_without_changing_other_state(stored, healing):
    db, aid, cid = stored
    expected, before, version = seat_snapshot(stored), rows(stored), db.version()
    kwargs = dict(source=SOURCE, remote_id=REMOTE_ID) if healing else {}
    result = db.save_seat_push_quota(expected, QUOTA, **kwargs)
    assert result == seat_snapshot(stored)
    assert result["access_token"] == CREDENTIALS["access_token"]
    assert expected["plan_type"] == "team"
    assert db.version() == version + 1
    after = rows(stored)
    for table in ("seat_credentials", "child_accounts"):
        assert_only_quota_changed(before[table][0], after[table][0])
    assert after["sub2_heal_records"] == before["sub2_heal_records"]
    db.close()
    assert seat_snapshot(stored) == result
    assert rows(stored) == after


def test_zero_remaining_quota_and_disallowed_usage_are_a_successful_measurement(stored):
    db, aid, _ = stored
    quota = {**QUOTA, "allowed": False, "limit_reached": True,
             "primary": dict(remaining_percent=0, reset_at=1900000000),
             "secondary": dict(remaining_percent=0, reset_at=1900500000)}
    before = rows(stored)
    result = db.save_seat_push_quota(seat_snapshot(stored), quota, source=SOURCE, remote_id=REMOTE_ID)
    assert result is not None
    for row in (result, db.get_account(aid)):
        assert row["quota_ok"] == 1 and row["quota_allowed"] == 0
        assert row["quota_5h_pct"] == 0 and row["quota_7d_pct"] == 0
        assert row["plan_type"] == "business"
        assert row["sub2_status"] == "error"
    assert rows(stored)["sub2_heal_records"] == before["sub2_heal_records"]


def test_absent_quota_windows_replace_previous_measurement_with_null(stored):
    result = stored[0].save_seat_push_quota(seat_snapshot(stored), {**QUOTA, "primary": None, "secondary": None})
    assert result["quota_ok"] == 1
    assert all(result[key] is None for key in ("quota_5h_pct", "quota_5h_reset", "quota_7d_pct", "quota_7d_reset"))


@pytest.mark.parametrize("field,value", [
    ("access_token", "rotated-access"), ("refresh_token", "rotated-refresh"), ("id_token", "rotated-id"),
    ("expires_at", "2100-01-01T00:00:00Z"), ("last_refresh", "new-refresh-time"), ("plan_type", "enterprise"),
    ("email", "Quota@example.test"), ("workspace_id", "space-a"), ("account_id", "other-account"),
    ("sub2_account_id", "0101"), ("seat_status", "kicked"), ("seat_status", "pending_oauth"),
    ("created_at", "recreated-seat"), ("updated_at", "newer-seat-version"),
])
def test_changed_credential_version_mapping_or_ownership_refuses_without_writes(stored, field, value):
    db, _, cid = stored
    expected = seat_snapshot(stored)
    with db._conn() as conn:
        conn.execute(f"UPDATE seat_credentials SET {field}=? WHERE id=?", (value, cid))
    before, version = rows(stored), db.version()
    assert db.save_seat_push_quota(expected, QUOTA) is None
    assert rows(stored) == before and db.version() == version
    assert not db._conn().in_transaction


@pytest.mark.parametrize("change", ["delete_account", "delete_seat", "kick", "missing_account",
                                   "account_email", "account_tombstone", "seat_tombstone", "recreated"])
def test_deleted_kicked_and_recreated_targets_cannot_be_written(stored, change):
    db, aid, cid = stored
    expected = seat_snapshot(stored)
    if change == "delete_account":
        db.delete_accounts([aid])
    elif change in ("delete_seat", "recreated"):
        db.delete_seat_credentials([cid])
        if change == "recreated":
            db.clear_local_deletions([EMAIL])
            assert db.upsert_seat_credential(EMAIL, WORKSPACE, **CREDENTIALS, sub2_account_id=REMOTE_ID) == cid
            assert heal_credential_hash(seat_snapshot(stored)) == heal_credential_hash(expected)
    elif change == "kick":
        db.upsert_seat_credential(EMAIL, WORKSPACE, seat_status="kicked")
    elif change == "account_email":
        db.update_fields(aid, email="other@example.test")
    else:
        with db._conn() as conn:
            if change == "missing_account":
                conn.execute("DELETE FROM child_accounts WHERE id=?", (aid,))
            else:
                conn.execute("INSERT INTO local_deletions VALUES (?,?,?)",
                             (EMAIL, "" if change == "account_tombstone" else cid, "deleted"))
    before, version = rows(stored), db.version()
    assert db.save_seat_push_quota(expected, QUOTA, source=SOURCE, remote_id=REMOTE_ID) is None
    assert rows(stored) == before and db.version() == version


def test_tombstone_checks_actual_stored_seat_id(stored):
    db, aid, cid = stored
    actual_id = "actual-seat-id"
    with db._conn() as conn:
        conn.execute("UPDATE seat_credentials SET id=? WHERE id=?", (actual_id, cid))
        conn.execute("INSERT INTO local_deletions VALUES (?,?,?)", (EMAIL, actual_id, "deleted"))
    expected = db.get_seat_credential(actual_id, include_secrets=True)
    before, version = rows(stored), db.version()
    assert db.save_seat_push_quota(expected, QUOTA) is None
    assert rows(stored) == before and db.version() == version


@pytest.mark.parametrize("field,value", [("access_token", "other-access"), ("refresh_token", "other-refresh"),
                                       ("id_token", "other-id"), ("team_account_id", "space-a"),
                                       ("chatgpt_account_id", "space-a"), ("sub2_account_id", "202")])
def test_mismatched_primary_identity_is_preserved_while_seat_quota_is_saved(stored, field, value):
    db, aid, _ = stored
    expected = seat_snapshot(stored)
    db.update_fields(aid, **{field: value})
    before = rows(stored)
    assert db.save_seat_push_quota(expected, QUOTA) is not None
    after = rows(stored)
    assert_only_quota_changed(before["seat_credentials"][0], after["seat_credentials"][0])
    assert before["child_accounts"] == after["child_accounts"]


def test_matching_primary_tokens_receive_returned_plan_even_if_primary_plan_changed(stored):
    db, aid, _ = stored
    expected = seat_snapshot(stored)
    db.update_fields(aid, plan_type="enterprise")
    assert db.save_seat_push_quota(expected, QUOTA) is not None
    assert db.get_account(aid)["plan_type"] == "business"


@pytest.mark.parametrize("fields", [dict(state="needs_relogin"), dict(state="pending_verification"),
                                   dict(cred_id="other-seat"), dict(email="Quota@example.test"),
                                   dict(workspace_id="space-a")])
def test_healer_requires_exact_pending_apply_identity(stored, fields):
    db, _, _ = stored
    db.save_sub2_heal_record(SOURCE, REMOTE_ID, **fields)
    before, version = rows(stored), db.version()
    assert db.save_seat_push_quota(seat_snapshot(stored), QUOTA, source=SOURCE, remote_id=REMOTE_ID) is None
    assert rows(stored) == before and db.version() == version


@pytest.mark.parametrize("source,remote_id", [(SOURCE + "/", REMOTE_ID), (SOURCE, "0101"),
                                            (SOURCE, ""), ("", REMOTE_ID)])
def test_healer_source_and_remote_id_must_be_supplied_together_and_match_exactly(stored, source, remote_id):
    db, _, _ = stored
    before, version = rows(stored), db.version()
    assert db.save_seat_push_quota(seat_snapshot(stored), QUOTA, source=source, remote_id=remote_id) is None
    assert rows(stored) == before and db.version() == version


def test_healer_refuses_fresh_snapshot_mapped_to_another_remote(stored):
    db, _, _ = stored
    db.upsert_seat_credential(EMAIL, WORKSPACE, sub2_account_id="202")
    before, version = rows(stored), db.version()
    assert db.save_seat_push_quota(seat_snapshot(stored), QUOTA, source=SOURCE, remote_id=REMOTE_ID) is None
    assert rows(stored) == before and db.version() == version


def test_healer_accepts_unmapped_seat_without_binding_it(stored):
    db, aid, _ = stored
    db.upsert_seat_credential(EMAIL, WORKSPACE, sub2_account_id="")
    db.update_fields(aid, sub2_account_id="")
    result = db.save_seat_push_quota(seat_snapshot(stored), QUOTA, source=SOURCE, remote_id=REMOTE_ID)
    assert result is not None and result["sub2_account_id"] == ""
    assert db.get_account(aid)["sub2_account_id"] == ""


def test_recovery_hash_and_returned_plan_advance_atomically_after_fresh_credentials(stored):
    db, aid, cid = stored
    db.save_sub2_heal_record(SOURCE, REMOTE_ID, state="needs_relogin", recovery_code="token_revoked",
                             recovery_attempts=1, recovery_credential_hash=heal_credential_hash(seat_snapshot(stored)))
    oauth = CodexOAuthResult(email=EMAIL, account_id=WORKSPACE,
                            **{**CREDENTIALS, "access_token": "fresh-access", "refresh_token": "fresh-refresh",
                               "plan_type": "business"})
    assert db.save_sub2_heal_credentials(SOURCE, REMOTE_ID, cid, oauth)
    expected = seat_snapshot(stored)
    assert expected["plan_type"] == "team"
    before = db.list_sub2_heal_records(SOURCE)[0]
    assert before["recovery_credential_hash"] == heal_credential_hash(expected)
    result = db.save_seat_push_quota(expected, QUOTA, source=SOURCE, remote_id=REMOTE_ID)
    assert result is not None and result["plan_type"] == "business"
    after = db.list_sub2_heal_records(SOURCE)[0]
    assert after == {**before, "recovery_credential_hash": heal_credential_hash(result)}
    assert after["recovery_credential_hash"] != before["recovery_credential_hash"]
    assert db.get_account(aid)["plan_type"] == "business"
    db.close()
    assert db.list_sub2_heal_records(SOURCE)[0] == after
    assert db.mark_sub2_heal_applied(SOURCE, REMOTE_ID, cid)


@pytest.mark.parametrize("value", ["", "0" * 64])
def test_recovery_requires_original_hash_before_any_quota_write(stored, value):
    db, _, _ = stored
    db.save_sub2_heal_record(SOURCE, REMOTE_ID, recovery_code="token_revoked", recovery_credential_hash=value)
    before, version = rows(stored), db.version()
    assert db.save_seat_push_quota(seat_snapshot(stored), QUOTA, source=SOURCE, remote_id=REMOTE_ID) is None
    assert rows(stored) == before and db.version() == version


@pytest.mark.parametrize("table", ["child_accounts", "sub2_heal_records"])
def test_any_write_failure_rolls_back_seat_primary_and_recovery_hash(stored, table):
    db, _, _ = stored
    expected = seat_snapshot(stored)
    db.save_sub2_heal_record(SOURCE, REMOTE_ID, recovery_code="token_revoked",
                             recovery_credential_hash=heal_credential_hash(expected))
    with db._conn() as conn:
        conn.execute(f"CREATE TRIGGER block_quota BEFORE UPDATE ON {table} "
                     "BEGIN SELECT RAISE(ABORT,'quota write blocked'); END")
    before, version = rows(stored), db.version()
    with pytest.raises(sqlite3.IntegrityError, match="quota write blocked"):
        db.save_seat_push_quota(expected, QUOTA, source=SOURCE, remote_id=REMOTE_ID)
    assert rows(stored) == before and db.version() == version
    assert not db._conn().in_transaction


@pytest.mark.parametrize("key", ["id", "email", "workspace_id", "account_id", "seat_status", "sub2_account_id",
                                "created_at", "updated_at", *CREDENTIALS])
def test_incomplete_expected_snapshot_refuses_without_writes(stored, key):
    db, _, _ = stored
    expected = seat_snapshot(stored)
    del expected[key]
    before, version = rows(stored), db.version()
    assert db.save_seat_push_quota(expected, QUOTA) is None
    assert rows(stored) == before and db.version() == version


@pytest.mark.parametrize("change", ["credential", "phase", "tombstone"])
def test_guards_are_checked_after_waiting_for_another_writer(stored, change):
    db, _, cid = stored
    expected = seat_snapshot(stored)
    entered = threading.Event()

    def attempt():
        conn = db._conn()
        conn.set_trace_callback(lambda sql: entered.set() if sql == "BEGIN IMMEDIATE" else None)
        try:
            return db.save_seat_push_quota(expected, QUOTA, source=SOURCE, remote_id=REMOTE_ID)
        finally:
            conn.set_trace_callback(None)

    with sqlite3.connect(db.db_path) as writer, ThreadPoolExecutor(max_workers=1) as pool:
        writer.execute("BEGIN IMMEDIATE")
        if change == "credential":
            writer.execute("UPDATE seat_credentials SET access_token='concurrent-access' WHERE id=?", (cid,))
        elif change == "phase":
            writer.execute("UPDATE sub2_heal_records SET state='pending_verification'")
        else:
            writer.execute("INSERT INTO local_deletions VALUES (?,?,?)", (EMAIL, cid, "deleted"))
        future = pool.submit(attempt)
        try:
            assert entered.wait(5)
            assert not future.done()
            version = db.version()
        finally:
            writer.commit()
        assert future.result(timeout=5) is None
    assert db.version() == version
    assert seat_snapshot(stored)["quota_5h_pct"] == 9
    assert seat_snapshot(stored)["plan_type"] == "team"
