"""Plus storage must isolate Team data and reject stale or mismatched healing writes."""
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.db import AccountDB, account_id_for_email, parse_account_line_full
from src.plus_pool import PlusPoolStore
from teamctl.vendor.oauth_protocol import CodexOAuthResult


EMAIL = "plus@example.test"
WORKSPACE = "personal-A"
SOURCE = "https://sub2.example.test"
REMOTE_ID = "101"
TOTP = "JBSWY3DPEHPK3PXP"
PASSWORD = "test-password"
SECRETS = ("password", "totp_secret", "access_token", "refresh_token", "id_token")


def import_line(email=EMAIL, password=PASSWORD, totp=TOTP):
    return f"{email}----{password}----{totp}"


def oauth(**changes):
    values = dict(email=EMAIL, account_id=WORKSPACE, plan_type="plus", access_token="new-access-token",
                  refresh_token="new-refresh-token", id_token="new-id-token",
                  expires_at="2099-01-01T00:00:00Z", last_refresh="2026-12-20T10:00:00Z")
    return CodexOAuthResult(**{**values, **changes})


@pytest.fixture
def db(tmp_path):
    store = AccountDB(tmp_path / "plus.sqlite")
    yield store
    store.close()


@pytest.fixture
def pool(db):
    return PlusPoolStore(db)


@pytest.fixture
def imported(pool):
    assert pool.import_lines(import_line()) == {"added": 1, "updated": 0, "invalid_lines": []}
    return pool.get_by_email(EMAIL, include_secrets=True)


@pytest.fixture
def stored(db, pool, imported):
    row = pool.update(imported["id"], imported["revision"], workspace_id=WORKSPACE, plan_type="plus",
                      access_token="old-access-token", refresh_token="old-refresh-token", id_token="old-id-token",
                      expires_at="2020-01-01T00:00:00Z", last_refresh="2020-01-01T00:00:00Z",
                      quota_json='{"used":42}', status="needs_relogin", note="keep-note")
    db.save_sub2_heal_record(SOURCE, REMOTE_ID, email=EMAIL, workspace_id=WORKSPACE, cred_id=row["id"],
                             state="needs_relogin", message="expired", next_attempt_at=12345.0)
    return row


def snapshot(db, pool):
    return (pool.list_accounts(include_secrets=True, include_deleted=True),
            [dict(row) for row in db._conn().execute("SELECT * FROM sub2_heal_records ORDER BY source,remote_id")],
            db.version())


def assert_refused(db, pool, operation):
    before = snapshot(db, pool)
    assert not operation()
    assert snapshot(db, pool) == before
    assert not db._conn().in_transaction


def test_manual_recovery_transition_rolls_back_credential_on_failure(db, pool, stored):
    before = snapshot(db, pool)
    db._conn().execute("CREATE TRIGGER fail_manual_transition BEFORE UPDATE ON sub2_heal_records "
                       "BEGIN SELECT RAISE(ABORT, 'transition failed'); END")
    with pytest.raises(sqlite3.IntegrityError):
        pool.update(stored['id'], stored['revision'], heal_source=SOURCE, heal_state='pending_apply',
                    access_token='manual-token')
    assert snapshot(db, pool) == before


@pytest.mark.parametrize('change', ['source', 'email', 'workspace_id', 'cred_id', 'remote_id', 'deleted'])
def test_manual_transition_does_not_reset_different_identity(db, pool, stored, change):
    row = pool.update(stored['id'], stored['revision'], sub2_source=SOURCE, sub2_account_id=REMOTE_ID)
    if change == 'deleted':
        db.save_sub2_heal_record(SOURCE, REMOTE_ID, state='locally_deleted')
    elif change == 'remote_id':
        db._conn().execute('UPDATE sub2_heal_records SET remote_id=?', ('202',))
    elif change == 'source':
        db._conn().execute('UPDATE sub2_heal_records SET source=?', ('https://other.example.test',))
    else:
        db._conn().execute(f'UPDATE sub2_heal_records SET {change}=?', ('other',))
    db._conn().commit()
    before = [dict(r) for r in db._conn().execute('SELECT * FROM sub2_heal_records')]
    assert pool.update(row['id'], row['revision'], heal_source=SOURCE, heal_state='pending_apply',
                       access_token='manual-token')
    assert [dict(r) for r in db._conn().execute('SELECT * FROM sub2_heal_records')] == before


@pytest.mark.parametrize("line", [
    import_line("PLUS@EXAMPLE.TEST"),
    f"{EMAIL}===={PASSWORD}===={TOTP}",
    f"{EMAIL}|{PASSWORD}|{TOTP}",
    f"{EMAIL}----{PASSWORD}----extra@example.test----{TOTP}----https://help.example.test",
    f"{EMAIL}----{PASSWORD}----{TOTP}----unused",
])
def test_import_uses_existing_parser_and_new_rows_have_no_verified_identity(pool, line):
    parsed = parse_account_line_full(line)
    assert parsed is not None
    assert pool.import_lines(line) == {"added": 1, "updated": 0, "invalid_lines": []}
    row = pool.get_by_email(" PLUS@EXAMPLE.TEST ", include_secrets=True)
    assert row["id"] == "plus-" + account_id_for_email(EMAIL)
    assert (row["email"], row["password"], row["totp_secret"]) == (parsed[0].casefold(), parsed[1], parsed[2])
    assert row["plan_type"] == row["workspace_id"] == row["sub2_source"] == row["sub2_account_id"] == ""
    assert row["status"] == "pending" and row["deleted"] == 0
    assert row["created_at"] == row["updated_at"]


def test_import_ignore_rules_errors_and_duplicate_emails(db, pool):
    lines = ["", "# note", "=== accounts ===", "--- accounts ---", "登录教程：help", "使用说明：help",
             "卡密内容：help", "注意事项：help", "发货内容：help", import_line(),
             "invalid-password-and-token", import_line("PLUS@EXAMPLE.TEST", "last-password"),
             f"broken----secret-value----{TOTP}"]
    version = db.version()
    assert pool.import_lines("\n".join(lines)) == {"added": 1, "updated": 0, "invalid_lines": [11, 13]}
    assert len(pool.list_accounts()) == 1
    assert pool.get_by_email(EMAIL, include_secrets=True)["password"] == "last-password"
    assert db.version() == version + 1
    before = snapshot(db, pool)
    report = pool.import_lines("\n".join(["invalid-secret-value"] * 25))
    assert report == {"added": 0, "updated": 0, "invalid_lines": list(range(1, 26))}
    assert "secret-value" not in json.dumps(report)
    assert pool.import_lines("\n# only comments\n") == {"added": 0, "updated": 0, "invalid_lines": []}
    assert snapshot(db, pool) == before


def test_default_reads_strip_all_secrets_and_expose_boolean_flags(pool, stored):
    for row in (pool.get(stored["id"]), pool.get_by_email(EMAIL), pool.list_accounts()[0]):
        assert all(key not in row for key in SECRETS)
        assert row["has_password"] is True and row["has_totp"] is True and row["has_oauth"] is True
        assert all(stored[key] not in json.dumps(row) for key in SECRETS)
    assert all(pool.get(stored["id"], include_secrets=True)[key] == stored[key] for key in SECRETS)
    assert pool.get("missing") is None and pool.get_by_email("missing@example.test") is None


def test_reimport_is_idempotent_but_changed_material_resets_tokens_and_binding(db, pool, stored):
    row = pool.update(stored["id"], stored["revision"], sub2_source=SOURCE, sub2_account_id=REMOTE_ID)
    before = snapshot(db, pool)
    assert pool.import_lines(import_line("PLUS@EXAMPLE.TEST")) == {"added": 0, "updated": 0, "invalid_lines": []}
    assert snapshot(db, pool) == before
    assert pool.import_lines(import_line(password="changed-password")) == {"added": 0, "updated": 1, "invalid_lines": []}
    fresh = pool.get(row["id"], include_secrets=True)
    assert fresh["password"] == "changed-password" and fresh["totp_secret"] == TOTP
    for key in ("access_token", "refresh_token", "id_token", "expires_at", "last_refresh", "sub2_source", "sub2_account_id"):
        assert fresh[key] == ""
    assert fresh["quota_json"] == "{}" and fresh["status"] == "pending"
    assert fresh["workspace_id"] == WORKSPACE and fresh["plan_type"] == "plus" and fresh["note"] == "keep-note"
    assert fresh["created_at"] == row["created_at"] and fresh["revision"] == row["revision"] + 1
    assert_refused(db, pool, lambda: pool.save_heal_credentials(SOURCE, REMOTE_ID, row, oauth()))


def test_totp_only_change_also_invalidates_old_credentials(pool, stored):
    assert pool.import_lines(import_line(totp="GEZDGNBVGY3TQOJQ"))["updated"] == 1
    row = pool.get(stored["id"], include_secrets=True)
    assert row["password"] == PASSWORD and row["totp_secret"] == "GEZDGNBVGY3TQOJQ"
    assert row["access_token"] == row["refresh_token"] == ""
    assert row["revision"] == stored["revision"] + 1


@pytest.mark.parametrize("phase", ["pending_apply", "pending_verification", "locally_deleted"])
def test_reimport_restarts_old_healing_phases_for_only_this_credential(db, pool, stored, phase):
    if phase == "locally_deleted":
        assert pool.delete([stored["id"]]) == 1
    db.save_sub2_heal_record(SOURCE, REMOTE_ID, state=phase, next_attempt_at=12345.0)
    db.save_sub2_heal_record(SOURCE, "102", email=EMAIL, workspace_id=WORKSPACE, cred_id=stored["id"],
                             state="remote_deleted", message="keep-remote-deletion")
    db.save_sub2_heal_record(SOURCE, "103", email=EMAIL, workspace_id="team-A", cred_id="team-seat",
                             state="pending_apply", message="keep-team", next_attempt_at=67890.0)
    before = {row["remote_id"]: row for row in db.list_sub2_heal_records(SOURCE)}
    assert pool.import_lines(import_line(password="changed-password"))["updated"] == 1
    after = {row["remote_id"]: row for row in db.list_sub2_heal_records(SOURCE)}
    assert after[REMOTE_ID]["state"] == "needs_relogin" and after[REMOTE_ID]["next_attempt_at"] == 0
    assert after[REMOTE_ID]["cred_id"] == stored["id"]
    assert after["102"] == before["102"] and after["103"] == before["103"]
    fresh = pool.get(stored["id"], include_secrets=True)
    assert fresh["access_token"] == fresh["refresh_token"] == ""
    assert pool.save_heal_credentials(SOURCE, REMOTE_ID, fresh, oauth())


def test_material_edit_preserves_verified_credentials_but_invalidates_inflight_revision(db, pool, stored):
    before = db.list_sub2_heal_records(SOURCE)
    fresh = pool.update(stored["id"], stored["revision"], password="edited-password", totp_secret="GEZDGNBVGY3TQOJQ")
    assert fresh["revision"] == stored["revision"] + 1
    for key in ("workspace_id", "plan_type", "access_token", "refresh_token", "id_token"):
        assert fresh[key] == stored[key]
    assert db.list_sub2_heal_records(SOURCE) == before
    assert_refused(db, pool, lambda: pool.save_heal_credentials(SOURCE, REMOTE_ID, stored, oauth()))


@pytest.mark.parametrize("fields", [
    {"email": "elsewhere@example.test"}, {"id": "other-id"}, {"deleted": 0}, {"revision": 44},
    {"created_at": "changed"}, {"updated_at": "changed"}, {"team_account_id": "team"}, {"note": None},
    {"Password": "unsupported-secret"},
])
def test_update_rejects_unsupported_fields_without_reflecting_values(db, pool, imported, fields):
    before = snapshot(db, pool)
    with pytest.raises(ValueError, match="^Invalid Plus account fields$"):
        pool.update(imported["id"], imported["revision"], **fields)
    assert snapshot(db, pool) == before


@pytest.mark.parametrize("fields", [
    {"workspace_id": "personal-a"}, {"workspace_id": ""}, {"workspace_id": " personal-A"},
    {"plan_type": ""}, {"plan_type": "team"}, {"plan_type": "PLUS"},
])
def test_verified_identity_cannot_change_or_be_cleared(db, pool, stored, fields):
    assert_refused(db, pool, lambda: pool.update(stored["id"], stored["revision"], **fields))


@pytest.mark.parametrize("plan", ["free", "team", "pro", "PLUS", "plus "])
def test_update_cannot_initialize_an_unverified_plan(db, pool, imported, plan):
    assert_refused(db, pool, lambda: pool.update(imported["id"], imported["revision"], plan_type=plan))


def test_update_returns_full_row_increments_revision_and_rejects_stale_work(db, pool, stored):
    row = pool.update(stored["id"], stored["revision"], note="edited", workspace_id=WORKSPACE, plan_type="plus")
    assert row["note"] == "edited" and row["revision"] == stored["revision"] + 1
    assert row["password"] == PASSWORD and row["refresh_token"] == stored["refresh_token"]
    for revision in (stored["revision"], str(row["revision"]), True, None):
        assert_refused(db, pool, lambda: pool.update(row["id"], revision, note="stale"))
    assert_refused(db, pool, lambda: pool.save_heal_credentials(SOURCE, REMOTE_ID, stored, oauth()))
    assert_refused(db, pool, lambda: pool.mark_heal_applied(SOURCE, REMOTE_ID, stored))
    assert_refused(db, pool, lambda: pool.update("missing", 0, note="missing"))


def test_diagnostics_redact_old_and_new_secrets_before_rotation(db, pool, stored):
    new_password = 'new-"password\\value'
    message = " | ".join([*(stored[key] for key in SECRETS), new_password, json.dumps(new_password)[1:-1]])
    row = pool.update(stored["id"], stored["revision"], password=new_password, message=message)
    raw_message = db._conn().execute("SELECT message FROM plus_accounts WHERE id=?", (row["id"],)).fetchone()[0]
    assert all(value not in raw_message for value in [*(stored[key] for key in SECRETS), new_password])
    assert json.dumps(new_password)[1:-1] not in raw_message
    assert "[已隐藏]" in row["message"]
    assert pool.delete([row["id"]]) == 1
    assert all(value not in json.dumps(pool.list_accounts(include_deleted=True))
               for value in [*(stored[key] for key in SECRETS), new_password])


def test_delete_is_durable_idempotent_and_only_invalidates_matching_records(db, pool, stored):
    row = pool.update(stored["id"], stored["revision"], sub2_source=SOURCE, sub2_account_id=REMOTE_ID)
    db.save_sub2_heal_record(SOURCE, "102", email=EMAIL, workspace_id=WORKSPACE, state="needs_relogin")
    db.save_sub2_heal_record(SOURCE, "103", email=EMAIL, workspace_id="team-A", cred_id="team-seat",
                             state="healthy", message="keep-team")
    db.save_sub2_heal_record(SOURCE, "104", email="other@example.test", workspace_id="other-personal", state="healthy")
    version = db.version()
    assert pool.delete([row["id"], "missing", row["id"]]) == 1
    assert db.version() == version + 1
    assert pool.get(row["id"]) is None and pool.get_by_email(EMAIL) is None and pool.list_accounts() == []
    removed = pool.get_by_email(EMAIL, include_deleted=True, include_secrets=True)
    assert removed["deleted"] == 1 and removed["revision"] == row["revision"] + 1
    assert all(removed[key] == "" for key in (*SECRETS, "sub2_source", "sub2_account_id"))
    safe = pool.list_accounts(include_deleted=True)[0]
    assert safe["has_password"] is False and safe["has_totp"] is False and safe["has_oauth"] is False
    records = {record["remote_id"]: record for record in db.list_sub2_heal_records(SOURCE)}
    assert all(records[sid]["state"] == "locally_deleted" and records[sid]["next_attempt_at"] == 0 for sid in ("101", "102"))
    assert records["103"]["state"] == records["104"]["state"] == "healthy"
    assert records["103"]["message"] == "keep-team"
    before = snapshot(db, pool)
    assert pool.delete([row["id"]]) == 0 and pool.delete([]) == 0
    assert snapshot(db, pool) == before
    for expected in (row, removed):
        assert_refused(db, pool, lambda: pool.update(expected["id"], expected["revision"], note="late"))
        assert_refused(db, pool, lambda: pool.save_heal_credentials(SOURCE, REMOTE_ID, expected, oauth()))
        assert_refused(db, pool, lambda: pool.mark_heal_applied(SOURCE, REMOTE_ID, expected))
    db.close()
    assert PlusPoolStore(db).get(row["id"]) is None
    assert PlusPoolStore(db).get(row["id"], include_deleted=True)["deleted"] == 1


def test_reimport_is_the_only_restore_and_never_reuses_predelete_revision(db, pool, stored):
    assert pool.delete([stored["id"]]) == 1
    removed = pool.get(stored["id"], include_deleted=True)
    assert pool.import_lines("invalid-secret")["invalid_lines"] == [1]
    assert pool.get(stored["id"]) is None
    assert pool.import_lines(import_line()) == {"added": 0, "updated": 1, "invalid_lines": []}
    restored = pool.get(stored["id"], include_secrets=True)
    assert restored["revision"] == removed["revision"] + 1 and restored["deleted"] == 0
    assert restored["password"] == PASSWORD and restored["status"] == "pending"
    assert restored["access_token"] == restored["refresh_token"] == restored["sub2_account_id"] == ""
    assert_refused(db, pool, lambda: pool.save_heal_credentials(SOURCE, REMOTE_ID, stored, oauth()))
    assert_refused(db, pool, lambda: pool.mark_heal_applied(SOURCE, REMOTE_ID, stored))


def test_save_initializes_unknown_identity_from_exact_shared_record(db, pool, imported):
    db.save_sub2_heal_record(SOURCE, REMOTE_ID, email=EMAIL, workspace_id=WORKSPACE, state="needs_relogin")
    expected = {**pool.get(imported["id"]), "_plus_pool": True}
    assert pool.save_heal_credentials(SOURCE, REMOTE_ID, expected, oauth(email=" PLUS@EXAMPLE.TEST ", last_refresh=""))
    row = pool.get(imported["id"], include_secrets=True)
    assert row["workspace_id"] == WORKSPACE and row["plan_type"] == "plus" and row["last_refresh"]
    assert row["revision"] == imported["revision"] + 1
    assert row["sub2_source"] == row["sub2_account_id"] == ""
    record = db.list_sub2_heal_records(SOURCE)[0]
    assert record["state"] == "pending_apply" and record["cred_id"] == imported["id"]
    assert_refused(db, pool, lambda: pool.mark_heal_applied(SOURCE, REMOTE_ID, expected))
    assert pool.mark_heal_applied(SOURCE, REMOTE_ID, {**row, "_plus_pool": True})


def test_healing_phases_and_tokens_survive_restart_and_mark_requires_fresh_revision(db, pool, stored):
    assert pool.save_heal_credentials(SOURCE, REMOTE_ID, stored, oauth())
    assert_refused(db, pool, lambda: pool.mark_heal_applied(SOURCE, REMOTE_ID, stored))
    db.close()
    other_db = AccountDB(db.db_path)
    try:
        reopened = PlusPoolStore(other_db)
        fresh = reopened.get(stored["id"], include_secrets=True)
        assert fresh["refresh_token"] == "new-refresh-token" and fresh["status"] == "pending_apply"
        assert other_db.list_sub2_heal_records(SOURCE)[0]["state"] == "pending_apply"
        assert reopened.mark_heal_applied(SOURCE, REMOTE_ID, reopened.get(stored["id"]))
        bound = reopened.get(stored["id"])
        assert bound["sub2_source"] == SOURCE and bound["sub2_account_id"] == REMOTE_ID
        assert bound["revision"] == fresh["revision"] + 1 and bound["status"] == "pending_verification"
        record = other_db.list_sub2_heal_records(SOURCE)[0]
        assert record["state"] == "pending_verification" and record["next_attempt_at"] == 0
        assert_refused(other_db, reopened, lambda: reopened.mark_heal_applied(SOURCE, REMOTE_ID, fresh))
    finally:
        other_db.close()


@pytest.mark.parametrize("changes", [
    {"plan_type": "team"}, {"plan_type": "free"}, {"plan_type": "pro"}, {"plan_type": "PLUS"},
    {"plan_type": "plus "}, {"plan_type": ""}, {"email": "other@example.test"},
    {"account_id": "personal-a"}, {"account_id": " personal-A "}, {"account_id": ""},
    {"access_token": ""}, {"refresh_token": ""}, {"access_token": "  "}, {"refresh_token": None},
])
def test_wrong_oauth_identity_plan_or_missing_tokens_never_mutates(db, pool, stored, changes):
    assert_refused(db, pool, lambda: pool.save_heal_credentials(SOURCE, REMOTE_ID, stored, oauth(**changes)))


@pytest.mark.parametrize("changes", [
    {"id": "missing"}, {"email": "other@example.test"}, {"workspace_id": "personal-a"},
    {"plan_type": "team"}, {"sub2_source": SOURCE}, {"sub2_account_id": REMOTE_ID},
    {"revision": -1}, {"revision": True}, {"revision": "1"}, {"deleted": 1},
])
def test_expected_identity_and_revision_cannot_be_forged(db, pool, stored, changes):
    expected = {**stored, **changes}
    assert_refused(db, pool, lambda: pool.save_heal_credentials(SOURCE, REMOTE_ID, expected, oauth()))
    assert_refused(db, pool, lambda: pool.mark_heal_applied(SOURCE, REMOTE_ID, expected))


@pytest.mark.parametrize("changes", [
    {"email": "other@example.test"}, {"workspace_id": "personal-a"}, {"workspace_id": ""},
    {"cred_id": "team-seat"}, {"state": "locally_deleted"},
])
def test_shared_record_must_still_match_plus_identity(db, pool, stored, changes):
    db.save_sub2_heal_record(SOURCE, REMOTE_ID, **changes)
    assert_refused(db, pool, lambda: pool.save_heal_credentials(SOURCE, REMOTE_ID, stored, oauth()))
    assert_refused(db, pool, lambda: pool.mark_heal_applied(SOURCE, REMOTE_ID, stored))


@pytest.mark.parametrize("source,remote_id", [
    (SOURCE + "/", REMOTE_ID), (SOURCE.upper(), REMOTE_ID), (SOURCE, "0101"),
    (SOURCE, " 101"), (SOURCE, 101), ("", REMOTE_ID), (SOURCE, ""),
])
def test_service_and_remote_ids_are_exact_and_missing_record_is_not_created(db, pool, stored, source, remote_id):
    assert_refused(db, pool, lambda: pool.save_heal_credentials(source, remote_id, stored, oauth()))
    assert_refused(db, pool, lambda: pool.mark_heal_applied(source, remote_id, stored))


@pytest.mark.parametrize("source,remote_id", [
    (SOURCE + "/other", REMOTE_ID), (SOURCE, "999"), (SOURCE, ""), ("", REMOTE_ID),
])
def test_conflicting_or_partial_existing_mapping_is_never_overwritten(db, pool, stored, source, remote_id):
    row = pool.update(stored["id"], stored["revision"], sub2_source=source, sub2_account_id=remote_id)
    assert_refused(db, pool, lambda: pool.save_heal_credentials(SOURCE, REMOTE_ID, row, oauth()))
    assert_refused(db, pool, lambda: pool.mark_heal_applied(SOURCE, REMOTE_ID, row))


def test_existing_exact_binding_can_rotate_credentials(db, pool, stored):
    row = pool.update(stored["id"], stored["revision"], sub2_source=SOURCE, sub2_account_id=REMOTE_ID)
    assert pool.save_heal_credentials(SOURCE, REMOTE_ID, row, oauth())
    assert pool.mark_heal_applied(SOURCE, REMOTE_ID, pool.get(row["id"]))


@pytest.mark.parametrize("fields", [
    {}, {"workspace_id": WORKSPACE, "plan_type": "plus"},
    {"workspace_id": WORKSPACE, "plan_type": "plus", "access_token": "only-access"},
    {"workspace_id": WORKSPACE, "plan_type": "plus", "refresh_token": "only-refresh"},
])
def test_mark_applied_requires_verified_plus_identity_and_both_tokens(db, pool, imported, fields):
    row = pool.update(imported["id"], imported["revision"], **fields)
    db.save_sub2_heal_record(SOURCE, REMOTE_ID, email=EMAIL, workspace_id=WORKSPACE, cred_id=row["id"])
    assert_refused(db, pool, lambda: pool.mark_heal_applied(SOURCE, REMOTE_ID, row))


@pytest.mark.parametrize("operation", ["save", "mark", "delete", "import", "restore"])
def test_shared_record_failure_rolls_back_entire_transaction(db, pool, stored, operation):
    if operation == "restore":
        assert pool.delete([stored["id"]]) == 1
    db._conn().execute("CREATE TRIGGER block_heal BEFORE UPDATE ON sub2_heal_records "
                       "BEGIN SELECT RAISE(ABORT,'blocked'); END")
    db._conn().commit()
    before = snapshot(db, pool)
    with pytest.raises(sqlite3.IntegrityError, match="blocked"):
        if operation == "save":
            pool.save_heal_credentials(SOURCE, REMOTE_ID, stored, oauth())
        elif operation == "mark":
            pool.mark_heal_applied(SOURCE, REMOTE_ID, stored)
        elif operation in ("import", "restore"):
            pool.import_lines(import_line(password="changed-password"))
        else:
            pool.delete([stored["id"]])
    assert snapshot(db, pool) == before
    assert not db._conn().in_transaction


def test_pool_write_failure_rolls_back_deletion_record_and_batch_import(db, pool, stored):
    db._conn().execute("CREATE TRIGGER block_plus BEFORE UPDATE ON plus_accounts "
                       "BEGIN SELECT RAISE(ABORT,'blocked'); END")
    db._conn().commit()
    before = snapshot(db, pool)
    with pytest.raises(sqlite3.IntegrityError, match="blocked"):
        pool.delete([stored["id"]])
    assert snapshot(db, pool) == before
    with pytest.raises(sqlite3.IntegrityError, match="blocked"):
        pool.import_lines(import_line("another@example.test") + "\n" + import_line(password="changed"))
    assert snapshot(db, pool) == before
    with pytest.raises(sqlite3.IntegrityError, match="blocked"):
        pool.update(stored["id"], stored["revision"], password="changed-password", note="changed-note")
    assert snapshot(db, pool) == before
    assert not db._conn().in_transaction


def test_notifications_only_observe_committed_mutations(db, pool, stored, monkeypatch):
    events = []
    observer = sqlite3.connect(str(db.db_path))
    original = db.notify_change

    def notified():
        assert not db._conn().in_transaction
        state = observer.execute("SELECT state FROM sub2_heal_records WHERE source=? AND remote_id=?",
                                 (SOURCE, REMOTE_ID)).fetchone()[0]
        revision = observer.execute("SELECT revision FROM plus_accounts WHERE id=?", (stored["id"],)).fetchone()[0]
        events.append((state, revision))
        return original()

    monkeypatch.setattr(db, "notify_change", notified)
    try:
        assert pool.save_heal_credentials(SOURCE, REMOTE_ID, stored, oauth())
        fresh = pool.get(stored["id"])
        assert pool.mark_heal_applied(SOURCE, REMOTE_ID, fresh)
        assert pool.delete([stored["id"]]) == 1
        assert events == [("pending_apply", stored["revision"] + 1),
                          ("pending_verification", stored["revision"] + 2),
                          ("locally_deleted", stored["revision"] + 3)]
    finally:
        observer.close()


@pytest.mark.parametrize("operation", ["update", "save", "mark", "import"])
def test_two_independent_connections_serialize_cas_and_import(db, pool, stored, operation):
    other_db = AccountDB(db.db_path)
    other = PlusPoolStore(other_db)
    ready = threading.Barrier(2)

    def run(store):
        ready.wait(timeout=5)
        if operation == "update":
            return bool(store.update(stored["id"], stored["revision"], note="concurrent"))
        if operation == "save":
            return store.save_heal_credentials(SOURCE, REMOTE_ID, stored, oauth())
        if operation == "mark":
            return store.mark_heal_applied(SOURCE, REMOTE_ID, stored)
        return bool(store.import_lines(import_line(password="concurrent-password"))["updated"])

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(run, store) for store in (pool, other)]
            assert sorted(future.result(timeout=15) for future in futures) == [False, True]
        assert pool.get(stored["id"])["revision"] == stored["revision"] + 1
    finally:
        other_db.close()


def test_plus_lifecycle_never_changes_team_rows_or_team_tombstones(db, pool, stored):
    db.import_lines(import_line())
    team_id = account_id_for_email(EMAIL)
    db.update_fields(team_id, team_account_id="team-A", plan_type="team", access_token="team-access")
    db.upsert_seat_credential(EMAIL, "team-A", access_token="team-seat-access", seat_status="active")
    db.import_lines(import_line("deleted-team@example.test"))
    db.delete_accounts([account_id_for_email("deleted-team@example.test")])

    def team_rows():
        return [[dict(row) for row in db._conn().execute(f"SELECT * FROM {table} ORDER BY rowid")]
                for table in ("child_accounts", "seat_credentials", "local_deletions")]

    before = team_rows()
    version = db.version()
    assert PlusPoolStore(db).get(stored["id"]) == pool.get(stored["id"])
    assert db.version() == version
    assert pool.save_heal_credentials(SOURCE, REMOTE_ID, stored, oauth())
    assert pool.mark_heal_applied(SOURCE, REMOTE_ID, pool.get(stored["id"]))
    assert pool.delete([stored["id"]]) == 1
    assert pool.import_lines(import_line())["updated"] == 1
    assert pool.import_lines(import_line("deleted-team@example.test"))["added"] == 1
    assert team_rows() == before
    assert not db.is_locally_deleted(EMAIL)
    assert db.is_locally_deleted("deleted-team@example.test")


def test_team_deletion_does_not_delete_plus_account(db, pool, stored):
    db.import_lines(import_line())
    db.upsert_seat_credential(EMAIL, "team-A", seat_status="active")
    before = pool.get(stored["id"], include_secrets=True)
    assert db.delete_accounts([account_id_for_email(EMAIL)]) == 1
    assert pool.get(stored["id"], include_secrets=True) == before
    assert pool.save_heal_credentials(SOURCE, REMOTE_ID, before, oauth())
