"""Durable healing phases must survive restarts without reviving local deletions."""
import sqlite3

import pytest

from src.db import AccountDB, account_id_for_email
from teamctl.vendor.oauth_protocol import CodexOAuthResult

SOURCE = "https://sub2.example.test"
EMAIL = "healing@example.test"


@pytest.fixture
def stored(tmp_path):
    db = AccountDB(tmp_path / "state.db")
    db.import_lines(f"{EMAIL}----test-password----JBSWY3DPEHPK3PXP")
    aid = account_id_for_email(EMAIL)
    db.update_fields(aid, team_account_id="space-a", access_token="old", refresh_token="old-rt")
    cid = db.upsert_seat_credential(EMAIL, "space-a", seat_status="active", access_token="old", refresh_token="old-rt")
    db.save_sub2_heal_record(SOURCE, "101", email=EMAIL, workspace_id="space-a", cred_id=cid, state="needs_relogin")
    yield db, aid, cid
    db.close()


def oauth(**changes):
    values = dict(email=EMAIL, account_id="space-a", access_token="new", refresh_token="new-rt",
                  id_token="new-id", plan_type="team", expires_at="2099-01-01T00:00:00Z", last_refresh="now")
    return CodexOAuthResult(**{**values, **changes})


def test_rotated_tokens_and_retry_phase_survive_restart(stored):
    db, aid, cid = stored
    assert db.save_sub2_heal_credentials(SOURCE, "101", cid, oauth())
    db.close()
    reopened = AccountDB(db.db_path)
    try:
        assert reopened.get_seat_credential(cid, include_secrets=True)["refresh_token"] == "new-rt"
        assert reopened.get_account(aid, include_secrets=True)["refresh_token"] == "new-rt"
        assert reopened.list_sub2_heal_records(SOURCE)[0]["state"] == "pending_apply"
        assert reopened.mark_sub2_heal_applied(SOURCE, "101", cid)
        assert reopened.get_account(aid)["sub2_account_id"] == "101"
        assert reopened.list_sub2_heal_records(SOURCE)[0]["state"] == "pending_verification"
    finally:
        reopened.close()


@pytest.mark.parametrize("change", ["delete_account", "delete_seat", "kick", "wrong_email", "wrong_space", "other_mapping"])
def test_invalid_or_deleted_target_never_receives_new_tokens(stored, change):
    db, aid, cid = stored
    value = oauth()
    if change == "delete_account":
        db.delete_accounts([aid])
    elif change == "delete_seat":
        db.delete_seat_credentials([cid])
    elif change == "kick":
        db.upsert_seat_credential(EMAIL, "space-a", seat_status="kicked")
    elif change == "wrong_email":
        value = oauth(email="other@example.test")
    elif change == "wrong_space":
        value = oauth(account_id="space-b")
    else:
        db.upsert_seat_credential(EMAIL, "space-a", sub2_account_id="999")
    assert not db.save_sub2_heal_credentials(SOURCE, "101", cid, value)
    seat = db.get_seat_credential(cid, include_secrets=True)
    assert seat is None or seat["refresh_token"] == "old-rt"
    assert db.list_sub2_heal_records(SOURCE)[0]["state"] == "needs_relogin"


def test_phase_write_failure_rolls_back_token_rotation(stored):
    db, aid, cid = stored
    db._conn().execute("CREATE TRIGGER block_heal BEFORE UPDATE ON sub2_heal_records BEGIN SELECT RAISE(ABORT,'blocked'); END")
    db._conn().commit()
    with pytest.raises(sqlite3.IntegrityError):
        db.save_sub2_heal_credentials(SOURCE, "101", cid, oauth())
    assert db.get_seat_credential(cid, include_secrets=True)["refresh_token"] == "old-rt"
    assert db.get_account(aid, include_secrets=True)["refresh_token"] == "old-rt"


def test_cooldown_is_persistent_and_records_are_service_scoped(stored):
    db, _, _ = stored
    db.save_sub2_heal_record(SOURCE, "101", next_attempt_at=12345.0)
    db.close()
    assert db.list_sub2_heal_records(SOURCE)[0]["next_attempt_at"] == 12345.0
    assert db.list_sub2_heal_records("https://other.example.test") == []
    with pytest.raises(ValueError):
        db.save_sub2_heal_record(SOURCE, "101", access_token="must-not-store")


def test_revocation_intent_and_attempts_survive_credential_phases_and_restart(stored):
    db, _, cid = stored
    db.save_sub2_heal_record(SOURCE, "101", recovery_code="token_revoked", recovery_attempts=1)
    assert db.save_sub2_heal_credentials(SOURCE, "101", cid, oauth())
    assert db.mark_sub2_heal_applied(SOURCE, "101", cid)
    db.close()
    reopened = AccountDB(db.db_path)
    try:
        row = reopened.list_sub2_heal_records(SOURCE)[0]
        assert row["recovery_code"] == "token_revoked" and row["recovery_attempts"] == 1
        assert row["state"] == "pending_verification"
        assert len(row["recovery_credential_hash"]) == 64
    finally:
        reopened.close()


@pytest.mark.parametrize("fields", [dict(recovery_code="invalid_grant"), dict(recovery_attempts=-1),
                                   dict(recovery_attempts=True), dict(recovery_attempts=3),
                                   dict(recovery_credential_hash='token'), dict(recovery_credential_hash=None)])
def test_invalid_recovery_metadata_is_rejected(stored, fields):
    db, _, _ = stored
    with pytest.raises(ValueError):
        db.save_sub2_heal_record(SOURCE, "101", **fields)


def test_old_diagnostic_schema_is_migrated_without_changing_existing_record(tmp_path):
    path = tmp_path / 'old.db'
    with sqlite3.connect(path) as conn:
        conn.execute('''CREATE TABLE sub2_heal_records (
            source TEXT NOT NULL, remote_id TEXT NOT NULL, email TEXT NOT NULL DEFAULT '',
            workspace_id TEXT NOT NULL DEFAULT '', cred_id TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'error', message TEXT NOT NULL DEFAULT '',
            schedulable INTEGER NOT NULL DEFAULT 1, next_attempt_at REAL NOT NULL DEFAULT 0,
            last_healed_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
            PRIMARY KEY(source,remote_id))''')
        conn.execute("INSERT INTO sub2_heal_records (source,remote_id,state,message,updated_at) VALUES (?,?,?,?,?)",
                     (SOURCE, '101', 'pending_verification', 'keep', 'before'))
    db = AccountDB(path)
    try:
        row = db.list_sub2_heal_records(SOURCE)[0]
        assert row['state'] == 'pending_verification' and row['message'] == 'keep' and row['updated_at'] == 'before'
        assert row['recovery_code'] == '' and row['recovery_attempts'] == 0
        assert row['recovery_credential_hash'] == ''
    finally:
        db.close()
