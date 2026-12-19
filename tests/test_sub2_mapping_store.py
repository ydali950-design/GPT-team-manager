"""Mapping repairs and guarded rollback must commit with their durable audit."""
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.db import AccountDB, account_id_for_email

SOURCE = "https://sub2.example.test"
EMAIL = "mapping@example.test"
WORKSPACE = "space-A"
OLD_ID = "101"
NEW_ID = "202"
RUN_ID = "mapping-run-1"


@pytest.fixture
def stored(tmp_path):
    db = AccountDB(tmp_path / "state.db")
    db.import_lines(f"{EMAIL}----test-password----JBSWY3DPEHPK3PXP")
    aid = account_id_for_email(EMAIL)
    db.update_fields(
        aid, team_account_id=WORKSPACE, discovered_workspaces=json.dumps([WORKSPACE]),
        sub2_account_id=OLD_ID, access_token="account-access", refresh_token="account-refresh",
        id_token="account-id-token", web_access_token="account-web-token", status="failed",
        sub2_status="error", sub2_error="account-sub2-error", error_code="account-error",
        message="account-message", note="keep-note", is_protected=1,
    )
    cid = db.upsert_seat_credential(
        EMAIL, WORKSPACE, seat_status="active", sub2_account_id=OLD_ID,
        access_token="seat-access", refresh_token="seat-refresh", id_token="seat-id-token",
        sub2_status="error", sub2_error="seat-sub2-error", last_error="seat-error",
        quota_5h_pct=42, export_count=3,
    )
    db.save_sub2_heal_record(
        SOURCE, NEW_ID, email=EMAIL, workspace_id=WORKSPACE, cred_id=cid,
        state="needs_relogin", message="keep-diagnostic", next_attempt_at=12345.0,
    )
    yield db, aid, cid
    db.close()


def snapshot(stored):
    db, aid, cid = stored
    return db.get_seat_credential(cid), db.get_account(aid, include_logs=False)


def rows(stored):
    db, aid, cid = stored
    seat = db._conn().execute("SELECT * FROM seat_credentials WHERE id=?", (cid,)).fetchone()
    account = db._conn().execute("SELECT * FROM child_accounts WHERE id=?", (aid,)).fetchone()
    return (dict(seat) if seat is not None else None,
            dict(account) if account is not None else None)


def repair(stored, *, source=SOURCE, remote_id=NEW_ID, run_id=RUN_ID):
    return stored[0].repair_sub2_mapping(source, *snapshot(stored), remote_id, run_id=run_id)


def assert_only_mapping_changed(before, after, mapping):
    assert after["sub2_account_id"] == mapping
    assert after["updated_at"]
    ignored = {"sub2_account_id", "updated_at"}
    assert {k: v for k, v in after.items() if k not in ignored} == {
        k: v for k, v in before.items() if k not in ignored
    }


@pytest.mark.parametrize("account_old", ["", OLD_ID])
def test_repair_and_rollback_are_durable_and_only_change_mappings(stored, account_old):
    db, aid, cid = stored
    db.update_fields(aid, sub2_account_id=account_old)
    before = rows(stored)
    diagnostic = db.list_sub2_heal_records(SOURCE)
    version = db.version()
    audit_id = repair(stored)
    assert audit_id > 0
    assert db.version() == version + 1
    for old, new in zip(before, rows(stored)):
        assert_only_mapping_changed(old, new, NEW_ID)
    assert db.list_sub2_heal_records(SOURCE) == diagnostic
    audit = db.list_sub2_mapping_audit(SOURCE, RUN_ID)[0]
    assert audit == dict(
        id=audit_id, run_id=RUN_ID, source=SOURCE, cred_id=cid, account_id=aid,
        email=EMAIL, workspace_id=WORKSPACE, account_workspace_id=WORKSPACE,
        old_remote_id=OLD_ID, new_remote_id=NEW_ID, account_old_remote_id=account_old,
        account_changed=1, created_at=audit["created_at"], rolled_back_at="",
    )
    assert audit["created_at"] == rows(stored)[0]["updated_at"]
    db.close()
    reopened = AccountDB(db.db_path)
    try:
        assert reopened.list_sub2_mapping_audit(SOURCE, RUN_ID) == [audit]
        assert reopened.rollback_sub2_mapping(audit_id, SOURCE)
        restored = rows((reopened, aid, cid))
        assert_only_mapping_changed(before[0], restored[0], OLD_ID)
        assert_only_mapping_changed(before[1], restored[1], account_old)
        assert reopened.list_sub2_heal_records(SOURCE) == diagnostic
        rollback_audit = reopened.list_sub2_mapping_audit(SOURCE)[0]
        assert rollback_audit["rolled_back_at"]
        assert {**rollback_audit, "rolled_back_at": ""} == audit
        reopened.close()
        assert reopened.list_sub2_mapping_audit(SOURCE) == [rollback_audit]
        assert not reopened.rollback_sub2_mapping(audit_id, SOURCE)
        assert rows((reopened, aid, cid)) == restored
    finally:
        reopened.close()


@pytest.mark.parametrize("primary_workspace", ["", "space-B", "space-a"])
def test_unrelated_primary_is_never_written_even_after_later_mapping_change(stored, primary_workspace):
    db, aid, _ = stored
    db.update_fields(aid, team_account_id=primary_workspace, sub2_account_id="999")
    before = rows(stored)
    audit_id = repair(stored)
    assert audit_id > 0
    assert_only_mapping_changed(before[0], rows(stored)[0], NEW_ID)
    assert rows(stored)[1] == before[1]
    audit = db.list_sub2_mapping_audit(SOURCE)[0]
    assert audit["account_changed"] == 0
    assert audit["account_old_remote_id"] == "999"
    assert audit["account_workspace_id"] == primary_workspace
    db.update_fields(aid, sub2_account_id="888")
    unrelated = rows(stored)[1]
    assert db.rollback_sub2_mapping(audit_id, SOURCE)
    assert_only_mapping_changed(before[0], rows(stored)[0], OLD_ID)
    assert rows(stored)[1] == unrelated


def test_existing_target_primary_is_preserved_while_stale_seat_is_repaired(stored):
    db, aid, cid = stored
    db.update_fields(aid, sub2_account_id=NEW_ID)
    before_account = rows(stored)[1]
    audit_id = repair(stored)
    assert audit_id > 0
    assert rows(stored)[0]["sub2_account_id"] == NEW_ID
    assert rows(stored)[1] == before_account
    audit = db.list_sub2_mapping_audit(SOURCE, RUN_ID)[0]
    assert audit["account_old_remote_id"] == NEW_ID and audit["account_changed"] == 0
    assert db.rollback_sub2_mapping(audit_id, SOURCE)
    assert rows(stored)[0]["sub2_account_id"] == OLD_ID
    assert rows(stored)[1] == before_account


def test_audit_insert_failure_rolls_back_both_updates_without_notification(stored):
    db, _, _ = stored
    before = rows(stored)
    diagnostic = db.list_sub2_heal_records(SOURCE)
    version = db.version()
    db._conn().execute(
        "CREATE TRIGGER block_mapping_audit BEFORE INSERT ON sub2_mapping_audit "
        "BEGIN SELECT RAISE(ABORT,'audit unavailable'); END"
    )
    db._conn().commit()
    with pytest.raises(sqlite3.IntegrityError, match="audit unavailable"):
        repair(stored)
    assert rows(stored) == before
    assert db.list_sub2_mapping_audit(SOURCE) == []
    assert db.list_sub2_heal_records(SOURCE) == diagnostic
    assert db.version() == version
    assert not db._conn().in_transaction
    db.close()
    assert rows(stored) == before


@pytest.mark.parametrize("target,key,value", [
    ("seat_credentials", "id", "different-seat"),
    ("seat_credentials", "email", "other@example.test"),
    ("seat_credentials", "workspace_id", "space-a"),
    ("seat_credentials", "sub2_account_id", "303"),
    ("child_accounts", "id", "different-account"),
    ("child_accounts", "email", "other@example.test"),
    ("child_accounts", "team_account_id", "space-a"),
    ("child_accounts", "sub2_account_id", "303"),
])
def test_stale_snapshot_refuses_each_changed_identity_or_mapping_field(stored, target, key, value):
    db, aid, cid = stored
    expected = snapshot(stored)
    with sqlite3.connect(db.db_path) as writer:
        writer.execute(f"UPDATE {target} SET {key}=? WHERE id=?", (value, cid if target == "seat_credentials" else aid))
    before = rows(stored)
    assert db.repair_sub2_mapping(SOURCE, *expected, NEW_ID, run_id=RUN_ID) == 0
    assert rows(stored) == before
    assert db.list_sub2_mapping_audit(SOURCE) == []


def test_concurrent_writer_is_observed_after_immediate_transaction_lock(stored):
    db, aid, _ = stored
    expected = snapshot(stored)
    entered = threading.Event()

    def attempt():
        conn = db._conn()
        conn.set_trace_callback(lambda sql: entered.set() if sql == "BEGIN IMMEDIATE" else None)
        try:
            return db.repair_sub2_mapping(SOURCE, *expected, NEW_ID, run_id=RUN_ID)
        finally:
            conn.set_trace_callback(None)

    with sqlite3.connect(db.db_path) as writer, ThreadPoolExecutor(max_workers=1) as pool:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE child_accounts SET sub2_account_id='303' WHERE id=?", (aid,))
        future = pool.submit(attempt)
        try:
            assert entered.wait(5)
            assert not future.done()
        finally:
            writer.commit()
        assert future.result(timeout=5) == 0
    assert rows(stored)[0]["sub2_account_id"] == OLD_ID
    assert rows(stored)[1]["sub2_account_id"] == "303"
    assert db.list_sub2_mapping_audit(SOURCE) == []


@pytest.mark.parametrize("operation", ["repair", "rollback"])
@pytest.mark.parametrize("status", ["running", "queued", "retry_wait"])
def test_job_status_changed_during_transaction_wait_blocks_operation(stored, operation, status):
    db, aid, _ = stored
    audit_id = repair(stored) if operation == "rollback" else 0
    expected = snapshot(stored)
    before = rows(stored)
    audit = db.list_sub2_mapping_audit(SOURCE)
    version = db.version()
    entered = threading.Event()

    def attempt():
        conn = db._conn()
        conn.set_trace_callback(lambda sql: entered.set() if sql == "BEGIN IMMEDIATE" else None)
        try:
            if operation == "rollback":
                return db.rollback_sub2_mapping(audit_id, SOURCE)
            return db.repair_sub2_mapping(SOURCE, *expected, NEW_ID, run_id=RUN_ID)
        finally:
            conn.set_trace_callback(None)

    with sqlite3.connect(db.db_path) as writer, ThreadPoolExecutor(max_workers=1) as pool:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE child_accounts SET status=? WHERE id=?", (status, aid))
        future = pool.submit(attempt)
        try:
            assert entered.wait(5)
            assert not future.done()
        finally:
            writer.commit()
        assert not future.result(timeout=5)
    assert rows(stored) == (before[0], {**before[1], "status": status})
    assert db.list_sub2_mapping_audit(SOURCE) == audit
    assert db.version() == version


def test_two_independent_stores_commit_one_repair_for_the_same_snapshot(stored):
    db, _, _ = stored
    expected = snapshot(stored)
    other = AccountDB(db.db_path)
    other._conn()
    start = threading.Barrier(2)

    def attempt(store):
        start.wait(timeout=5)
        return store.repair_sub2_mapping(SOURCE, *expected, NEW_ID, run_id=RUN_ID)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(attempt, store) for store in (db, other)]
            results = sorted(future.result(timeout=10) for future in futures)
        assert results[0] == 0 < results[1]
        assert [entry["id"] for entry in db.list_sub2_mapping_audit(SOURCE)] == [results[1]]
        assert rows(stored)[0]["sub2_account_id"] == NEW_ID
        assert rows(stored)[1]["sub2_account_id"] == NEW_ID
    finally:
        other.close()


def test_repair_preserves_credentials_rotated_since_the_expected_snapshot(stored):
    db, aid, _ = stored
    expected = snapshot(stored)
    db.update_fields(aid, access_token="rotated-account", refresh_token="rotated-account-rt",
                     sub2_status="active", sub2_error="new-account-error")
    db.upsert_seat_credential(EMAIL, WORKSPACE, access_token="rotated-seat", refresh_token="rotated-seat-rt",
                              sub2_status="active", sub2_error="new-seat-error")
    before = rows(stored)
    assert db.repair_sub2_mapping(SOURCE, *expected, NEW_ID, run_id=RUN_ID) > 0
    for old, repaired in zip(before, rows(stored)):
        assert_only_mapping_changed(old, repaired, NEW_ID)


def test_existing_database_adds_audit_table_without_changing_account_data(stored):
    db, _, _ = stored
    before = rows(stored)
    with db._conn() as conn:
        conn.execute("DROP TABLE sub2_mapping_audit")
    db.close()
    reopened = AccountDB(db.db_path)
    try:
        assert reopened.list_sub2_mapping_audit(SOURCE) == []
        assert rows((reopened, stored[1], stored[2])) == before
        assert repair((reopened, stored[1], stored[2])) > 0
    finally:
        reopened.close()


@pytest.mark.parametrize("old_id,new_id", [
    ("", NEW_ID), ("abc", NEW_ID), (" 101", NEW_ID), ("101.0", NEW_ID),
    ("0", NEW_ID), ("00", NEW_ID), ("01", NEW_ID), ("0101", NEW_ID),
    ("+101", NEW_ID), ("101\n", NEW_ID), ("１０１", NEW_ID),
    (OLD_ID, ""), (OLD_ID, "abc"), (OLD_ID, "202 "), (OLD_ID, "202.0"),
    (OLD_ID, "-202"), (OLD_ID, "２０２"), (OLD_ID, 202), (OLD_ID, None),
    (OLD_ID, "0"), (OLD_ID, "00"), (OLD_ID, "01"), (OLD_ID, "0202"),
    (OLD_ID, "+202"), (OLD_ID, "202\n"),
    (OLD_ID, OLD_ID), (OLD_ID, "0101"),
])
def test_invalid_or_unchanged_remote_ids_are_refused(stored, old_id, new_id):
    db, aid, cid = stored
    db.update_fields(aid, sub2_account_id=old_id)
    db.upsert_seat_credential(EMAIL, WORKSPACE, sub2_account_id=old_id)
    if isinstance(new_id, str) and new_id:
        db.save_sub2_heal_record(SOURCE, new_id, email=EMAIL, workspace_id=WORKSPACE, cred_id=cid)
    before = rows(stored)
    assert repair(stored, remote_id=new_id) == 0
    assert rows(stored) == before
    assert db.list_sub2_mapping_audit(SOURCE) == []


@pytest.mark.parametrize("old_id,new_id", [("1", "9"), ("9", "10"), ("10", "1")])
def test_positive_decimal_remote_ids_without_leading_zero_can_be_repaired(stored, old_id, new_id):
    db, aid, cid = stored
    db.update_fields(aid, sub2_account_id=old_id)
    db.upsert_seat_credential(EMAIL, WORKSPACE, sub2_account_id=old_id)
    db.save_sub2_heal_record(SOURCE, new_id, email=EMAIL, workspace_id=WORKSPACE, cred_id=cid)
    audit_id = repair(stored, remote_id=new_id)
    assert audit_id > 0
    assert rows(stored)[0]["sub2_account_id"] == new_id
    assert rows(stored)[1]["sub2_account_id"] == new_id
    assert db.rollback_sub2_mapping(audit_id, SOURCE)
    assert rows(stored)[0]["sub2_account_id"] == old_id
    assert rows(stored)[1]["sub2_account_id"] == old_id


@pytest.mark.parametrize("scope", ["source", "remote_id", "email", "workspace_id", "missing"])
def test_diagnostic_requires_exact_source_remote_email_and_workspace(stored, scope):
    db, _, _ = stored
    if scope == "missing":
        with db._conn() as conn:
            conn.execute("DELETE FROM sub2_heal_records")
    elif scope in ("email", "workspace_id"):
        db.save_sub2_heal_record(SOURCE, NEW_ID, **{
            scope: "Mapping@example.test" if scope == "email" else "space-a"
        })
    before = rows(stored)
    assert repair(stored, source=SOURCE + "/" if scope == "source" else SOURCE,
                  remote_id="0202" if scope == "remote_id" else NEW_ID) == 0
    assert rows(stored) == before
    assert db.list_sub2_mapping_audit(SOURCE) == []


@pytest.mark.parametrize("discovered", [
    "", "not-json", "null", "{}", '"space-A"', "42", "true", "[null]", "[42]",
    '[{"id":"space-A"}]', '["space-B"]', '["space-A","space-B"]', '["space-a"]', '[""]',
])
def test_malformed_or_multispace_discovery_is_refused(stored, discovered):
    db, aid, _ = stored
    db.update_fields(aid, discovered_workspaces=discovered)
    before = rows(stored)
    assert repair(stored) == 0
    assert rows(stored) == before
    assert db.list_sub2_mapping_audit(SOURCE) == []


@pytest.mark.parametrize("discovered", ["[]", '["space-A"]', '["space-A","space-A"]'])
def test_valid_discovery_lists_allow_only_the_exact_workspace(stored, discovered):
    db, aid, _ = stored
    db.update_fields(aid, discovered_workspaces=discovered)
    assert repair(stored) > 0


@pytest.mark.parametrize("status,allowed", [("active", False), ("pending_oauth", False), ("kicked", True)])
def test_other_workspace_membership_blocks_active_and_pending_oauth(stored, status, allowed):
    db, _, _ = stored
    db.upsert_seat_credential(EMAIL, "space-B", seat_status=status)
    before = rows(stored)
    assert bool(repair(stored)) is allowed
    if not allowed:
        assert rows(stored) == before
        assert db.list_sub2_mapping_audit(SOURCE) == []


@pytest.mark.parametrize("status", ["active", "pending_oauth", "kicked"])
def test_any_other_seat_owning_new_id_blocks_repair(stored, status):
    db, _, _ = stored
    db.upsert_seat_credential("other@example.test", "space-B", sub2_account_id=NEW_ID, seat_status=status)
    before = rows(stored)
    assert repair(stored) == 0
    assert rows(stored) == before
    assert db.list_sub2_mapping_audit(SOURCE) == []


@pytest.mark.parametrize("change", [
    "delete_account", "delete_seat", "account_tombstone", "seat_tombstone",
    "kicked", "pending_oauth", "running", "queued", "retry_wait", "third_mapping",
])
def test_repair_refuses_deleted_inactive_running_or_conflicting_rows(stored, change):
    db, aid, cid = stored
    expected = snapshot(stored)
    if change == "delete_account":
        db.delete_accounts([aid])
    elif change == "delete_seat":
        db.delete_seat_credentials([cid])
    elif change in ("account_tombstone", "seat_tombstone"):
        with db._conn() as conn:
            conn.execute("INSERT INTO local_deletions VALUES (?,?,?)",
                         (EMAIL, "" if change == "account_tombstone" else cid, "deleted"))
    elif change in ("kicked", "pending_oauth"):
        db.upsert_seat_credential(EMAIL, WORKSPACE, seat_status=change)
    elif change in ("running", "queued", "retry_wait"):
        db.update_fields(aid, status=change)
    else:
        db.update_fields(aid, sub2_account_id="303" if change == "third_mapping" else NEW_ID)
        expected = snapshot(stored)
    before = rows(stored)
    assert db.repair_sub2_mapping(SOURCE, *expected, NEW_ID, run_id=RUN_ID) == 0
    assert rows(stored) == before
    assert db.list_sub2_mapping_audit(SOURCE) == []


@pytest.mark.parametrize("target,key", [
    (0, "id"), (0, "email"), (0, "workspace_id"), (0, "sub2_account_id"),
    (1, "id"), (1, "email"), (1, "team_account_id"), (1, "sub2_account_id"),
])
def test_incomplete_expected_snapshots_refuse_without_writes(stored, target, key):
    db, _, _ = stored
    expected = snapshot(stored)
    del expected[target][key]
    before = rows(stored)
    assert db.repair_sub2_mapping(SOURCE, *expected, NEW_ID, run_id=RUN_ID) == 0
    assert rows(stored) == before
    assert db.list_sub2_mapping_audit(SOURCE) == []


@pytest.mark.parametrize("source,run_id", [("", RUN_ID), (" ", RUN_ID), (SOURCE, ""), (SOURCE, " ")])
def test_audit_requires_source_and_run(stored, source, run_id):
    before = rows(stored)
    assert repair(stored, source=source, run_id=run_id) == 0
    assert rows(stored) == before
    assert stored[0].list_sub2_mapping_audit(SOURCE) == []


@pytest.mark.parametrize("operation", ["repair", "rollback"])
def test_tombstone_uses_the_actual_stored_seat_id(stored, operation):
    db, aid, cid = stored
    actual_id = "stored-seat-id"
    with db._conn() as conn:
        conn.execute("UPDATE seat_credentials SET id=? WHERE id=?", (actual_id, cid))
    stored = db, aid, actual_id
    audit_id = repair(stored) if operation == "rollback" else 0
    with db._conn() as conn:
        conn.execute("INSERT INTO local_deletions VALUES (?,?,?)", (EMAIL, actual_id, "deleted"))
    before = rows(stored)
    audit = db.list_sub2_mapping_audit(SOURCE)
    if operation == "repair":
        assert repair(stored) == 0
    else:
        assert audit_id > 0
        assert not db.rollback_sub2_mapping(audit_id, SOURCE)
    assert rows(stored) == before
    assert db.list_sub2_mapping_audit(SOURCE) == audit


def test_expected_account_must_belong_to_the_seat_email(stored):
    db, _, _ = stored
    other_email = "other@example.test"
    db.import_lines(f"{other_email}----test-password----JBSWY3DPEHPK3PXP")
    other = db.get_account(account_id_for_email(other_email))
    before = rows(stored)
    assert db.repair_sub2_mapping(SOURCE, snapshot(stored)[0], other, NEW_ID, run_id=RUN_ID) == 0
    assert rows(stored) == before
    assert db.list_sub2_mapping_audit(SOURCE) == []


def test_audits_and_rollback_are_exactly_source_scoped_and_run_filterable(stored):
    db, _, cid = stored
    first = repair(stored)
    before = rows(stored)
    assert not db.rollback_sub2_mapping(first, SOURCE + "/")
    assert not db.rollback_sub2_mapping(first + 1, SOURCE)
    assert rows(stored) == before
    assert db.list_sub2_mapping_audit(SOURCE + "/") == []
    assert db.list_sub2_mapping_audit(SOURCE, RUN_ID.upper()) == []
    assert db.rollback_sub2_mapping(first, SOURCE)
    second = repair(stored, run_id="mapping-run-2")
    assert second > first
    assert db.rollback_sub2_mapping(second, SOURCE)
    other_source = "https://other.example.test"
    db.save_sub2_heal_record(other_source, NEW_ID, email=EMAIL, workspace_id=WORKSPACE, cred_id=cid)
    third = repair(stored, source=other_source)
    assert [row["id"] for row in db.list_sub2_mapping_audit(SOURCE)] == [first, second]
    assert [row["id"] for row in db.list_sub2_mapping_audit(SOURCE, RUN_ID)] == [first]
    assert [row["id"] for row in db.list_sub2_mapping_audit(other_source)] == [third]


@pytest.mark.parametrize("change", [
    "delete_account", "delete_seat", "account_tombstone", "seat_tombstone", "kicked",
    "pending_oauth", "running", "queued", "retry_wait", "seat_email", "seat_workspace", "account_email",
    "account_workspace", "seat_mapping", "account_mapping", "old_id_reassigned",
])
def test_rollback_refuses_changed_or_deleted_targets_without_marking_audit(stored, change):
    db, aid, cid = stored
    audit_id = repair(stored)
    assert audit_id > 0
    if change == "delete_account":
        db.delete_accounts([aid])
    elif change == "delete_seat":
        db.delete_seat_credentials([cid])
    elif change in ("account_tombstone", "seat_tombstone"):
        with db._conn() as conn:
            conn.execute("INSERT INTO local_deletions VALUES (?,?,?)",
                         (EMAIL, "" if change == "account_tombstone" else cid, "deleted"))
    elif change in ("kicked", "pending_oauth"):
        db.upsert_seat_credential(EMAIL, WORKSPACE, seat_status=change)
    elif change in ("running", "queued", "retry_wait"):
        db.update_fields(aid, status=change)
    elif change == "seat_email":
        with db._conn() as conn:
            conn.execute("UPDATE seat_credentials SET email='other@example.test' WHERE id=?", (cid,))
    elif change == "seat_workspace":
        with db._conn() as conn:
            conn.execute("UPDATE seat_credentials SET workspace_id='space-a' WHERE id=?", (cid,))
    elif change == "account_email":
        db.update_fields(aid, email="other@example.test")
    elif change == "account_workspace":
        db.update_fields(aid, team_account_id="space-a")
    elif change == "seat_mapping":
        db.upsert_seat_credential(EMAIL, WORKSPACE, sub2_account_id="303")
    elif change == "account_mapping":
        db.update_fields(aid, sub2_account_id="303")
    else:
        db.upsert_seat_credential("other@example.test", "space-B", sub2_account_id=OLD_ID)
    before = rows(stored)
    audit = db.list_sub2_mapping_audit(SOURCE)
    version = db.version()
    assert not db.rollback_sub2_mapping(audit_id, SOURCE)
    assert rows(stored) == before
    assert db.list_sub2_mapping_audit(SOURCE) == audit
    assert db.version() == version


def test_rollback_preserves_credentials_and_errors_updated_after_repair(stored):
    db, aid, _ = stored
    audit_id = repair(stored)
    db.update_fields(aid, access_token="rotated-account", refresh_token="rotated-account-rt",
                     sub2_status="active", sub2_error="later-account-error", status="success")
    db.upsert_seat_credential(EMAIL, WORKSPACE, access_token="rotated-seat", refresh_token="rotated-seat-rt",
                              sub2_status="active", sub2_error="later-seat-error", last_error="later-error")
    before = rows(stored)
    assert db.rollback_sub2_mapping(audit_id, SOURCE)
    for old, restored in zip(before, rows(stored)):
        assert_only_mapping_changed(old, restored, OLD_ID)


def test_rollback_audit_update_failure_rolls_back_restoration(stored):
    db, _, _ = stored
    audit_id = repair(stored)
    before = rows(stored)
    audit = db.list_sub2_mapping_audit(SOURCE)
    version = db.version()
    db._conn().execute(
        "CREATE TRIGGER block_mapping_rollback BEFORE UPDATE ON sub2_mapping_audit "
        "BEGIN SELECT RAISE(ABORT,'rollback audit unavailable'); END"
    )
    db._conn().commit()
    with pytest.raises(sqlite3.IntegrityError, match="rollback audit unavailable"):
        db.rollback_sub2_mapping(audit_id, SOURCE)
    assert rows(stored) == before
    assert db.list_sub2_mapping_audit(SOURCE) == audit
    assert db.version() == version
    assert not db._conn().in_transaction


def test_two_independent_stores_rollback_the_audit_once(stored):
    db, _, _ = stored
    audit_id = repair(stored)
    other = AccountDB(db.db_path)
    other._conn()
    start = threading.Barrier(2)

    def undo(store):
        start.wait(timeout=5)
        return store.rollback_sub2_mapping(audit_id, SOURCE)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(undo, store) for store in (db, other)]
            results = sorted(future.result(timeout=10) for future in futures)
        assert results == [False, True]
        assert db.list_sub2_mapping_audit(SOURCE)[0]["rolled_back_at"]
        assert rows(stored)[0]["sub2_account_id"] == OLD_ID
        assert rows(stored)[1]["sub2_account_id"] == OLD_ID
    finally:
        other.close()
